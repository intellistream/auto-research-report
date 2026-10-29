"""Add each gold card's full PR body, as captured at observed_at, as a full_text source.

Reads the raw captures in data/p0-source-capture/ (git-ignored) and checks that the
capture matches the card (repository, number, head SHA, capture time) and that every
existing body excerpt occurs verbatim in the full body. Existing spans are unchanged.
Updates both the v2 evidence seeds and their eval gold copies, keeping them identical.
"""

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS = (ROOT / "examples" / "evidence", ROOT / "examples" / "eval" / "gold")
CAPTURES = ROOT / "data" / "p0-source-capture"


def capture_for(card: dict) -> dict:
    origin = card["origin"]
    name = origin["repository"].split("/")[1] + f"-{origin['pr_number']}.json"
    capture = json.loads((CAPTURES / name).read_text(encoding="utf-8"))
    expected = (origin["repository"], origin["pr_number"], origin["head_sha"], card["observed_at"])
    actual = (capture["repository"], capture["number"], capture["head_sha"], capture["captured_at"])
    if expected != actual:
        raise ValueError(f"{card['card_id']}: capture does not match card: {actual} != {expected}")
    return capture


def main() -> int:
    for path in sorted(p for target in TARGETS for p in target.glob("*.json")):
        if path.name == "manifest.json":
            continue
        card = json.loads(path.read_text(encoding="utf-8"))
        if card["origin"]["kind"] != "github_pr":
            continue
        if any(source["source_id"] == "body_full" for source in card["sources"]):
            print(f"{card['card_id']}: already has body_full")
            continue
        body = capture_for(card)["body"]
        excerpt = next(s for s in card["sources"] if s["source_id"] == "body")
        quotes = [span["quote"] for span in card["evidence"] if span["source_id"] == "body"]
        missing = [quote for quote in quotes if quote not in body]
        if missing:
            raise ValueError(f"{card['card_id']}: excerpts not in full body: {missing}")
        card["sources"].append(
            {
                **{k: excerpt[k] for k in ("url", "kind", "version", "captured_at")},
                "source_id": "body_full",
                "scope": "full_text",
                "content": body,
                "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            }
        )
        path.write_text(json.dumps(card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(
            f"{card['card_id']}: added full body ({len(body)} chars, {len(quotes)} excerpts verified)"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
