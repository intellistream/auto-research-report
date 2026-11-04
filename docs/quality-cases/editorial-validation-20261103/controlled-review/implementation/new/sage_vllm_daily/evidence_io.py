"""Read a single v2 card or an explicitly enumerated offline seed bundle."""

import json
from pathlib import Path

from sage_vllm_daily.evidence import EvidenceCardV2


def read_evidence_cards(path: Path) -> list[EvidenceCardV2]:
    if path.is_file():
        return [EvidenceCardV2.model_validate_json(path.read_text(encoding="utf-8"))]
    root = path.resolve()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("purpose") != "development_seed_only" or not manifest.get("cases"):
        raise ValueError("Expected a nonempty development seed manifest")
    cards = []
    seen_files = set()
    seen_ids = set()
    for entry in manifest["cases"]:
        file = (root / entry["file"]).resolve()
        if not file.is_relative_to(root) or file.suffix != ".json" or file in seen_files:
            raise ValueError("Invalid or duplicate seed path")
        card = EvidenceCardV2.model_validate_json(file.read_text(encoding="utf-8"))
        if card.card_id != entry["card_id"] or card.card_id in seen_ids:
            raise ValueError("Mismatched or duplicate card identity")
        cards.append(card)
        seen_files.add(file)
        seen_ids.add(card.card_id)
    return cards
