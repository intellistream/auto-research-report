"""Private Agent-only reservations. No recovery path refunds an uncertain send."""

import json
import os
import re
import sqlite3
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal, InvalidOperation, localcontext
from pathlib import Path
from time import time
from uuid import uuid4

UNITS = 1_000_000_000  # integer nano-USD, never binary floating point
MAX_INTEGER = 2**60
BUDGET_KEYS = frozenset(
    {
        "AGENT_RESEARCH_JOB_BUDGET_USD",
        "AGENT_RESEARCH_DAILY_BUDGET_USD",
        "AGENT_RESEARCH_JOB_TOKEN_LIMIT",
        "AGENT_RESEARCH_PRICING_VERSION",
        "AGENT_RESEARCH_PRICING_JSON",
    }
)
SERVICE = "agent-research-wallet-v1"


class WalletError(RuntimeError):
    def __init__(self):
        super().__init__("Agent wallet unavailable or budget exhausted")


def _decimal(value, *, zero=False):
    if not isinstance(value, (str, Decimal)) or len(str(value)) > 64:
        raise ValueError("Invalid Agent budget configuration")
    try:
        number = Decimal(value)
        if not number.is_finite() or number < 0 or (not zero and number == 0):
            raise ValueError
        if number > Decimal(MAX_INTEGER) / UNITS or number.as_tuple().exponent < -9:
            raise ValueError
        return number
    except (InvalidOperation, ValueError):
        raise ValueError("Invalid Agent budget configuration") from None


def _money(value, *, zero=False):
    return int(_decimal(value, zero=zero) * UNITS)


def _integer(value):
    if type(value) is not int or not 0 <= value <= MAX_INTEGER:
        raise ValueError("Invalid Agent token accounting")
    return value


def _label(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", value):
        raise ValueError("Invalid Agent accounting identity")
    return value


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Invalid Agent budget configuration")
        result[key] = value
    return result


@dataclass(frozen=True)
class WalletSettings:
    job_cost: int
    daily_cost: int
    job_tokens: int
    pricing_version: str
    prices: dict

    @classmethod
    def from_env(cls, environ=None):
        env = os.environ if environ is None else environ
        try:
            job = _money(env["AGENT_RESEARCH_JOB_BUDGET_USD"])
            daily = _money(env["AGENT_RESEARCH_DAILY_BUDGET_USD"])
            raw = env["AGENT_RESEARCH_JOB_TOKEN_LIMIT"]
            if not isinstance(raw, str) or not re.fullmatch(r"[1-9][0-9]{0,15}", raw):
                raise ValueError
            tokens = _integer(int(raw))
            version = _label(env["AGENT_RESEARCH_PRICING_VERSION"])
            prices = json.loads(env["AGENT_RESEARCH_PRICING_JSON"], object_pairs_hook=_unique)
            if not isinstance(prices, dict) or not prices or len(prices) > 16:
                raise ValueError
            checked = {}
            for route, price in prices.items():
                _label(route)
                if not isinstance(price, dict) or set(price) != {
                    "input",
                    "output",
                    "context_window_tokens",
                }:
                    raise ValueError
                window = _integer(price["context_window_tokens"])
                if not 1024 <= window <= 2_000_000:
                    raise ValueError
                checked[route] = (
                    *(
                        _decimal(price[k], zero=not route.startswith("opencode-go/"))
                        for k in ("input", "output")
                    ),
                    window,
                )
            return cls(job, daily, tokens, version, checked)
        except (KeyError, TypeError, ValueError, RecursionError):
            raise ValueError("Invalid Agent budget configuration") from None

    def cost(self, provider, model, inputs, outputs):
        _integer(inputs)
        _integer(outputs)
        try:
            rates = self.prices[f"{provider}/{model}"]
        except KeyError:
            raise WalletError() from None
        with localcontext() as context:
            context.prec = 80
            cost = sum(rate * count for rate, count in zip(rates[:2], (inputs, outputs)))
            return int((cost * UNITS / 1_000_000).to_integral_value(rounding=ROUND_CEILING))

    def context_window(self, provider, model):
        try:
            return self.prices[f"{provider}/{model}"][2]
        except KeyError:
            raise WalletError() from None


def budget_enabled(environ=None):
    env = os.environ if environ is None else environ
    value = env.get("AGENT_RESEARCH_BUDGET_ENABLED", "0")
    if value not in {"0", "1"} or (value == "0" and any(k in env for k in BUDGET_KEYS)):
        raise ValueError("Invalid Agent budget configuration")
    return value == "1"


class AgentWallet:
    """Each row retains its original UTC reservation day across restart/midnight.

    Pending reservations continue to count against today's global cap as well
    as their original day: midnight must not make in-flight/unknown funds free.
    A separate database with an exclusive service marker prevents adoption of
    a personal/workbench wallet. There is deliberately no configurable DB path.
    """

    def __init__(self, data_dir, settings, *, clock=time):
        self.settings, self.clock = settings, clock
        root = Path(data_dir).expanduser()
        if not root.is_absolute() or "workbench" in str(root.resolve()).lower():
            raise ValueError("Agent wallet requires its own absolute data directory")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = root / "agent_wallet.sqlite3"
        fresh = False
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
            fresh = True
        except FileExistsError:
            pass
        actual = self.path.lstat()
        if not stat.S_ISREG(actual.st_mode) or (os.name == "posix" and actual.st_mode & 0o077):
            raise WalletError()
        with self._connection() as db:
            if fresh:
                db.execute("CREATE TABLE wallet_metadata(service TEXT PRIMARY KEY)")
                db.execute("INSERT INTO wallet_metadata VALUES (?)", (SERVICE,))
                db.execute(
                    """CREATE TABLE attempts (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, job TEXT NOT NULL,
                    provider TEXT NOT NULL, model TEXT NOT NULL, pricing_version TEXT NOT NULL,
                    day TEXT NOT NULL, state TEXT NOT NULL,
                    cost INTEGER NOT NULL CHECK(cost>=0), tokens INTEGER NOT NULL CHECK(tokens>=0),
                    input_limit INTEGER NOT NULL, output_limit INTEGER NOT NULL)"""
                )
                db.execute("CREATE INDEX job_attempts ON attempts(owner,job)")
            if db.execute("SELECT service FROM wallet_metadata").fetchall() != [(SERVICE,)]:
                raise WalletError()

    @contextmanager
    def _connection(self):
        # mode=rw means removal/corruption is an error, never a fresh free wallet.
        db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=5)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def ready(self):
        try:
            with self._connection() as db:
                db.execute("SELECT id,owner,job,state,cost,tokens FROM attempts LIMIT 1").fetchall()
                return db.execute("SELECT service FROM wallet_metadata").fetchall() == [(SERVICE,)]
        except (OSError, sqlite3.Error):
            return False

    def reserve(self, owner, job, provider, model, inputs, outputs):
        for value in (owner, job, provider, model):
            _label(value)
        cost = self.settings.cost(provider, model, inputs, outputs)
        tokens = _integer(inputs + outputs)
        day = datetime.fromtimestamp(self.clock(), timezone.utc).date().isoformat()
        attempt = uuid4().hex
        with self._connection() as db:
            if db.execute(
                "SELECT 1 FROM attempts WHERE owner=? AND job=? AND state IN ('sent','unknown')",
                (owner, job),
            ).fetchone():
                raise WalletError()
            used_cost, used_tokens = db.execute(
                "SELECT coalesce(sum(cost),0),coalesce(sum(tokens),0) FROM attempts WHERE owner=? AND job=?",
                (owner, job),
            ).fetchone()
            daily = db.execute(
                """SELECT coalesce(sum(cost),0) FROM attempts
                WHERE day=? OR state IN ('reserved','sent','unknown')""",
                (day,),
            ).fetchone()[0]
            if (
                used_cost + cost > self.settings.job_cost
                or daily + cost > self.settings.daily_cost
                or used_tokens + tokens > self.settings.job_tokens
            ):
                raise WalletError()
            db.execute(
                "INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    attempt,
                    owner,
                    job,
                    provider,
                    model,
                    self.settings.pricing_version,
                    day,
                    "reserved",
                    cost,
                    tokens,
                    inputs,
                    outputs,
                ),
            )
        return attempt

    def mark_sent(self, attempt):
        with self._connection() as db:
            if (
                db.execute(
                    "UPDATE attempts SET state='sent' WHERE id=? AND state='reserved'", (attempt,)
                ).rowcount
                != 1
            ):
                raise WalletError()

    def release_unsent(self, attempt):
        with self._connection() as db:
            if (
                db.execute(
                    "UPDATE attempts SET state='not_sent',cost=0,tokens=0 WHERE id=? AND state='reserved'",
                    (attempt,),
                ).rowcount
                != 1
            ):
                raise WalletError()

    def unknown(self, attempt):
        with self._connection() as db:
            db.execute(
                "UPDATE attempts SET state='unknown' WHERE id=? AND state='sent'", (attempt,)
            )

    def settle(self, attempt, inputs, outputs, *, billed_usd=None):
        _integer(inputs)
        _integer(outputs)
        with self._connection() as db:
            row = db.execute(
                "SELECT provider,model,cost,tokens,input_limit,output_limit,state FROM attempts WHERE id=?",
                (attempt,),
            ).fetchone()
            if row is None or row[-1] != "sent":
                raise WalletError()
            cost = self.settings.cost(row[0], row[1], inputs, outputs)
            if billed_usd is not None:
                cost = max(cost, _money(billed_usd, zero=True))
            overrun = inputs > row[4] or outputs > row[5] or cost > row[2]
            db.execute(
                "UPDATE attempts SET state=?,cost=?,tokens=? WHERE id=?",
                (
                    "unknown" if overrun else "settled",
                    max(row[2], cost) if overrun else cost,
                    max(row[3], inputs + outputs) if overrun else inputs + outputs,
                    attempt,
                ),
            )
        if overrun:
            raise WalletError()

    def attempts(self, owner, job):
        with self._connection() as db:
            db.row_factory = sqlite3.Row
            return [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM attempts WHERE owner=? AND job=? ORDER BY rowid", (owner, job)
                )
            ]
