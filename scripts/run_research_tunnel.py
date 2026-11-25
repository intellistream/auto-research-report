"""Run a Quick or fixed-domain Named Tunnel without exposing token contents.

Metadata validation is shared by bootstrap, rootfs and publisher. Only the
tunnel launcher reads token bytes, immediately before replacing itself.
"""

import argparse
import ipaddress
import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CONFIG = Path("/root/research-query-public/config/tunnel.json")
DEFAULT_BINARY = Path("/root/research-query-public/bin/cloudflared-2026.11.1")
DEFAULT_ORIGIN = "http://127.0.0.1:8766"
DEFAULT_METRICS = "127.0.0.1:20241"
CONFIG_KEYS = {"mode", "protocol", "publish_endpoint", "public_url", "token_file", "ha_connections"}


class TunnelConfigError(ValueError):
    """Only fixed diagnostic categories, never configuration values or secrets."""


@dataclass(frozen=True)
class TunnelConfig:
    mode: str = "quick"
    protocol: str = "http2"
    publish_endpoint: bool = True
    public_url: str | None = None
    token_file: Path | None = None
    ha_connections: int | None = None

    def summary(self):
        return {
            "mode": self.mode,
            "protocol": self.protocol,
            "publish_endpoint": self.publish_endpoint,
            "public_url": self.public_url,
            "token_file": str(self.token_file) if self.token_file else None,
            "ha_connections": self.ha_connections,
        }


def validate_public_url(value):
    if not isinstance(value, str) or not re.fullmatch(r"https://[A-Za-z0-9.-]+", value):
        raise TunnelConfigError("public_url_invalid")
    hostname = value.removeprefix("https://").lower()
    labels = hostname.split(".")
    if (
        len(hostname) > 253
        or len(labels) < 2
        or labels[-1].isdigit()
        or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
        or any(
            hostname == suffix or hostname.endswith("." + suffix)
            for suffix in ("localhost", "local", "internal", "arpa", "trycloudflare.com")
        )
    ):
        raise TunnelConfigError("public_url_invalid")
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return value
    raise TunnelConfigError("public_url_invalid")


def _regular_file(path, limit, *, private=False):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise TunnelConfigError("file_not_regular")
    if not 0 < info.st_size <= limit:
        raise TunnelConfigError("file_size_invalid")
    if os.name == "posix" and info.st_mode & (0o077 if private else 0o022):
        raise TunnelConfigError("file_permissions")
    return info


def _read_file(path, info, limit):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or (
            opened.st_dev,
            opened.st_ino,
            opened.st_mode,
            opened.st_uid,
            opened.st_size,
        ) != (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_size):
            raise TunnelConfigError("file_changed")
        value = stream.read(limit + 1)
    if not 0 < len(value) <= limit:
        raise TunnelConfigError("file_size_invalid")
    return value


def _unique_keys(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise TunnelConfigError("configuration_duplicate_key")
        value[key] = item
    return value


def read_config(config_path=DEFAULT_CONFIG):
    """Validate the nonsecret schema; bootstrap may then repair token permissions."""
    path = Path(config_path).absolute()
    try:
        path.lstat()
    except FileNotFoundError:
        return TunnelConfig()
    try:
        if not stat.S_ISDIR(path.parent.lstat().st_mode):
            raise TunnelConfigError("configuration_parent_invalid")
        info = _regular_file(path, 4096)
        value = json.loads(_read_file(path, info, 4096), object_pairs_hook=_unique_keys)
        if not isinstance(value, dict) or set(value) - CONFIG_KEYS or "mode" not in value:
            raise TunnelConfigError("configuration_fields")
        mode = value["mode"]
        if mode not in ("quick", "named") or value.get("protocol", "http2") != "http2":
            raise TunnelConfigError("configuration_mode_or_protocol")
        publish = value.get("publish_endpoint", True)
        if type(publish) is not bool:
            raise TunnelConfigError("publish_endpoint_invalid")
        if mode == "quick":
            if not publish or any(
                value.get(key) is not None for key in ("public_url", "token_file")
            ):
                raise TunnelConfigError("quick_configuration_invalid")
            if "ha_connections" in value:
                raise TunnelConfigError("quick_ha_connections_forbidden")
            return TunnelConfig()
        public_url = validate_public_url(value.get("public_url"))
        token = value.get("token_file")
        if not isinstance(token, str) or not token or any(ord(c) < 32 for c in token):
            raise TunnelConfigError("token_path_invalid")
        token_file = Path(token)
        if (
            not token_file.is_absolute()
            or ".." in token_file.parts
            or token_file == path.parent
            or not token_file.is_relative_to(path.parent)
        ):
            raise TunnelConfigError("token_path_invalid")
        connections = value.get("ha_connections", 4)
        if type(connections) is not int or not 1 <= connections <= 8:
            raise TunnelConfigError("ha_connections_invalid")
        return TunnelConfig(mode, "http2", publish, public_url, token_file, connections)
    except TunnelConfigError:
        raise
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise TunnelConfigError("configuration_invalid") from exc


def validate_token_file(
    token_file, config_dir, *, private=True, expected_uid=None, read_token=False
):
    """Check containment and metadata without opening the secret unless requested.

    expected_uid is the tunnel UID, never the publisher or namespace-root UID.
    Bootstrap uses private=False only before assigning the final owner and 0600.
    """
    path, directory = Path(token_file), Path(config_dir).absolute()
    try:
        if not path.is_absolute() or ".." in path.parts or path == directory:
            raise TunnelConfigError("token_path_invalid")
        relative = path.relative_to(directory)
        parent = directory
        for part in (None, *relative.parts[:-1]):
            if part is not None:
                parent /= part
            if not stat.S_ISDIR(parent.lstat().st_mode):
                raise TunnelConfigError("token_parent_invalid")
        # Bootstrap accepts existing permissions only to tighten them, never to run.
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 8192:
            raise TunnelConfigError("token_file_invalid")
        if os.name == "posix":
            if private and info.st_mode & 0o077:
                raise TunnelConfigError("token_permissions")
            if expected_uid is not None and (
                info.st_uid != expected_uid or not info.st_mode & stat.S_IRUSR
            ):
                raise TunnelConfigError("token_owner_or_readability")
            if expected_uid == os.geteuid() and not os.access(path, os.R_OK):
                raise TunnelConfigError("token_owner_or_readability")
        if read_token:
            token = _read_file(path, info, 8192).strip()
            if not token or any(byte < 33 or byte > 126 for byte in token):
                raise TunnelConfigError("token_content_invalid")
        return info
    except TunnelConfigError:
        raise
    except (OSError, ValueError) as exc:
        raise TunnelConfigError("token_file_invalid") from exc


def load_config(config_path=DEFAULT_CONFIG, *, expected_uid=None, read_token=True):
    """Fully validate by default; metadata-only consumers explicitly opt out of reading."""
    config = read_config(config_path)
    if config.mode == "named":
        validate_token_file(
            config.token_file,
            Path(config_path).parent,
            expected_uid=expected_uid,
            read_token=read_token,
        )
    return config


def build_argv(config, binary=DEFAULT_BINARY, origin_url=DEFAULT_ORIGIN, metrics=DEFAULT_METRICS):
    argv = [
        str(binary),
        "--no-autoupdate",
        "tunnel",
        "--protocol",
        "http2",
        "--edge-ip-version",
        "4",
        "--metrics",
        metrics,
    ]
    if config.mode == "quick":
        return argv + ["--url", origin_url]
    return argv + [
        "--ha-connections",
        str(config.ha_connections),
        "run",
        "--token-file",
        str(config.token_file),
    ]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--binary", type=Path, default=DEFAULT_BINARY)
    parser.add_argument("--origin-url", default=DEFAULT_ORIGIN)
    parser.add_argument("--metrics", default=DEFAULT_METRICS)
    parser.add_argument("--validate", action="store_true")
    parser.add_argument("--print-mode", action="store_true")
    args = parser.parse_args(argv)
    try:
        uid = os.geteuid() if os.name == "posix" else None
        config = load_config(
            args.config,
            expected_uid=uid if uid else None,
            read_token=not (args.validate or args.print_mode),
        )
        if args.validate:
            print(json.dumps(config.summary(), sort_keys=True), flush=True)
        elif args.print_mode:
            print(config.mode, flush=True)
        else:
            os.execv(
                str(args.binary), build_argv(config, args.binary, args.origin_url, args.metrics)
            )
        return 0
    except (TunnelConfigError, OSError) as exc:
        category = str(exc) if isinstance(exc, TunnelConfigError) else "tunnel_execution_failed"
        print(f"research-tunnel error={category}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
