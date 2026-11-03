"""Offline audit of saved claim opinions; never sends a network/model request."""

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT.parents[1]
PACKAGE = WORKSPACE / "auto-research-report" / "src"
sys.path.insert(0, str(PACKAGE))

from sage_vllm_daily.agents.editorial_claims import ClaimOpinion, validate_claim_opinion
from sage_vllm_daily.agents.harness import ISOLATION_PROMPT
from sage_vllm_daily.agents.tools import untrusted_source
from sage_vllm_daily.contracts.editorial_claims import BoundClaim


def read(relative):
    return json.loads((ROOT / relative).read_text(encoding="utf-8"))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    audit = {"network_calls": 0, "model_calls": 0, "human_editing_minutes": None,
             "interpretation": "Structural/excerpt validation only; semantic findings are in review.md.",
             "runs": {}, "restored_reviews": [], "input_sha256": {}}
    for run in ("a7-run1", "a7-run2", "transfer-run1", "transfer-run2"):
        packet, result = read(f"{run}/input.json"), read(f"{run}/result.json")
        items = {i["item_id"]: i for i in packet["evidence_items"]}
        catalog = {b["source_id"]: b for b in result["catalog"]["blocks"]}
        checks = []
        for record in result["claim_reviews"]:
            if "before" not in record:
                continue
            claim = BoundClaim.model_validate(record["before"])
            block = catalog[claim.source.source_id]
            item = items[block["item_id"]]
            original_line = item["text"].splitlines()[block["line_start"] - 1]
            assert claim.source.quote == block["text"] == original_line
            check = {"claim_id": claim.claim_id, "saved_status": record["status"],
                     "source_id": claim.source.source_id, "source_line": block["line_start"],
                     "source_locator": item["locator"], "proposed_text": claim.proposal.text,
                     "rendered_text": claim.rendered_text, "source_quote": original_line,
                     "source_exact_in_original_input": True}
            if record.get("review"):
                opinion = ClaimOpinion.model_validate(record["review"])
                validated = validate_claim_opinion(claim, opinion)
                check["offline_validate_claim_opinion"] = "passed"
                check["opinion"] = validated.model_dump(mode="json")
            else:
                check["offline_validate_claim_opinion"] = "no saved opinion"
            checks.append(check)
        audit["runs"][run] = {"claims": checks,
                               "kept_claim_ids": [c["claim_id"] for c in result["claims"]],
                               "issues": result["issues"]}
        for name in ("input.json", "result.json", "draft.md"):
            audit["input_sha256"][f"{run}/{name}"] = sha(ROOT / run / name)

    transfer = read("transfer-run1/result.json")
    captured = read("json-mode-restore/input.json")
    failed = [a for a in transfer["attempts"]
              if a["task"] == "claim_review" and a.get("error")]
    assert len(failed) == 1 and failed[0] == captured
    request = read("json-mode-restore/requests.json")[0]
    expected_messages = [
        {"role": "system", "content": captured["prompt"] + ISOLATION_PROMPT
         + "\nFinal JSON schema:\n" + json.dumps(captured["schema"], ensure_ascii=False)},
        {"role": "user", "content": untrusted_source(
            json.dumps(captured["input"], ensure_ascii=False), transfer["case_id"])},
    ]
    assert request["messages"] == expected_messages
    assert request["response_format"] == {"type": "json_object"}
    original_run = read("transfer-run1/run.json")
    assert request["temperature"] == original_run["review_temperature"] == 0
    assert request["top_p"] == original_run["top_p"]
    assert request["max_tokens"] == original_run["max_response_tokens"]
    assert request["model"] == original_run["model"]
    before = {r["claim_id"]: r["before"] for r in transfer["claim_reviews"] if "before" in r}
    restored = read("json-mode-restore/result.json")["reviews"]
    assert {o["claim_id"] for o in restored} == {c["claim_id"] for c in captured["input"]["claims"]}
    for raw in restored:
        claim = BoundClaim.model_validate(before[raw["claim_id"]])
        requested = next(c for c in captured["input"]["claims"] if c["claim_id"] == claim.claim_id)
        assert requested["proposed_text"] == claim.proposal.text
        assert requested["text"] == claim.rendered_text
        assert captured["source_map"][requested["source_id"]] == claim.source.source_id
        assert captured["input"]["sources"][requested["source_id"]] == claim.source.quote
        validated = validate_claim_opinion(claim, ClaimOpinion.model_validate(raw))
        audit["restored_reviews"].append({"claim_id": claim.claim_id,
            "matched_from": "transfer-run1/result.json claim_reviews.before",
            "claim_text_and_source_unchanged": True,
            "offline_validate_claim_opinion": "passed", "opinion": validated.model_dump(mode="json")})
    old_raw = read("transfer-run1/raw-responses.json")
    old_content = next(x["body"]["choices"][0]["message"]["content"] for x in old_raw
                       if '"claim_id": "headline.1"' in x["body"]["choices"][0]["message"]["content"])
    try:
        json.loads(old_content)
        raise AssertionError("Expected the saved batch response to be malformed")
    except json.JSONDecodeError as error:
        audit["old_json_error"] = {"message": error.msg, "line": error.lineno, "column": error.colno}
    new_content = read("json-mode-restore/raw-responses.json")[0]["body"]["choices"][0]["message"]["content"]
    assert json.loads(new_content) == {"reviews": restored}
    audit["json_restore"] = {
        "captured_attempt_identical": True, "prompt_schema_payload_identical": True,
        "model_sampling_and_limit_identical": True, "response_format": request["response_format"],
        "old_response_is_invalid_json": True, "new_response_is_valid_json": True,
        "response_bytes_identical": old_content == new_content,
        "meaning": "Same claims reviewed again with JSON mode; regenerated opinions, not byte-level repair or semantic rewriting of the claims."}
    for name in ("input.json", "result.json", "requests.json", "raw-responses.json", "run.json"):
        audit["input_sha256"][f"json-mode-restore/{name}"] = sha(ROOT / "json-mode-restore" / name)
    audit["validator_sha256"] = sha(PACKAGE / "sage_vllm_daily/agents/editorial_claims.py")
    out = Path(__file__).with_name("offline-audit.json")
    out.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Saved {out}; 4 restored reviews validated; zero model/network calls.")


if __name__ == "__main__":
    main()
