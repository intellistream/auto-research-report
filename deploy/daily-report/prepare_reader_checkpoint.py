"""Prepare the original reader checkpoint for source-checked prose corrections.

This only seeds new drafts. Changed prose keeps no old body review; the original
reader must audit it again. Unchanged cards and reusable placement data survive.
An explicit matching retry_error_code retires that marker only in the new copy;
the original failure and the requested retry remain in the corrections audit.
A matching retry_placement_sha256 retires only that placement in the new copy;
it cannot be combined with a prose correction or a draft-error retry.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path


def _reader_contract(generator_src):
    selected = None
    modules = ("reader", "production")
    if generator_src is not None:
        selected = Path(generator_src)
        if not selected.is_absolute() or not selected.is_dir():
            raise ValueError("generator-src must be an existing absolute source directory")
        selected = selected.resolve()
        for name in modules:
            if not (selected / "sage_vllm_daily" / "daily_report" / f"{name}.py").is_file():
                raise ValueError(f"generator-src has no daily_report/{name}.py")
        for name, module in tuple(sys.modules.items()):
            if name == "sage_vllm_daily" or name.startswith("sage_vllm_daily."):
                filename = getattr(module, "__file__", None)
                paths = [filename] if filename else getattr(module, "__path__", ())
                if any(not Path(path).resolve().is_relative_to(selected) for path in paths):
                    raise ValueError("A different generator source is already imported")
        sys.path.insert(0, str(selected))
    reader = importlib.import_module("sage_vllm_daily.daily_report.reader")
    production = importlib.import_module("sage_vllm_daily.daily_report.production")
    provenance = {"generator_src": str(selected) if selected else None, "modules": {}}
    for name, module in zip(modules, (reader, production), strict=True):
        filename = Path(module.__file__).resolve()
        if selected and filename != selected / "sage_vllm_daily" / "daily_report" / f"{name}.py":
            raise ValueError("Loaded reader contract differs from generator-src")
        provenance["modules"][name] = {
            "path": str(filename),
            "sha256": hashlib.sha256(filename.read_bytes()).hexdigest(),
        }
    provenance["limits"] = dict(reader.LIMITS)
    return reader.LIMITS, production.SECTION_CHAPTER, provenance


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _read_object(path, *, raw=None):
    value = json.loads(
        Path(path).read_bytes() if raw is None else raw, object_pairs_hook=_unique_object
    )
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return value


def _validate_fields(fields, card_id, limits, *, complete):
    if not isinstance(fields, dict) or not fields:
        raise ValueError(f"{card_id}: fields must be a nonempty object")
    unknown = fields.keys() - limits.keys()
    if unknown or (complete and fields.keys() != limits.keys()):
        raise ValueError(f"{card_id}: unknown or missing reader fields: {sorted(unknown)}")
    for name, text in fields.items():
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"{card_id} {name}: text must be nonempty")
        if len(text) > limits[name]:
            raise ValueError(f"{card_id} {name}: {len(text)} exceeds {limits[name]}")


def _reusable_placement(placement, source_sha256, sections):
    # Successful native placement has these fields and no status. Do not invent
    # a "verified" status or retain unconfirmed/foreign-source placement data.
    fields = ("source_sha256", "section_id", "reason", "source_id", "quote")
    return (
        isinstance(placement, dict)
        and "status" not in placement
        and all(isinstance(placement.get(key), str) and placement[key].strip() for key in fields)
        and placement["source_sha256"] == source_sha256
        and sections.get(placement["section_id"]) not in {None, "papers"}
    )


def prepare_reader_checkpoint(source, output, corrections, *, generator_src=None):
    """Write a new checkpoint; never overwrite the source or an existing output.

    Like the original preparer, use an existing review's final prose as the
    corrected card's baseline, falling back to its draft. This does not validate
    the correction's source claims or issue a new body/placement review receipt.
    """
    source, output, corrections = map(Path, (source, output, corrections))
    if os.path.lexists(output):
        raise FileExistsError(f"Output already exists: {output}")
    if not source.is_dir():
        raise ValueError(f"Source checkpoint directory does not exist: {source}")
    if output.resolve().is_relative_to(source.resolve()):
        raise ValueError("Output must be separate from the source checkpoint")
    if not output.parent.is_dir():
        raise ValueError(f"Output parent directory does not exist: {output.parent}")
    limits, sections, provenance = _reader_contract(generator_src)

    drafts_raw = (source / "reader-entries.json").read_bytes()
    drafts = _read_object(source / "reader-entries.json", raw=drafts_raw)
    reviews = _read_object(source / "reader-delivery.json")
    changes = _read_object(corrections)
    if not changes:
        raise ValueError("Corrections must specify at least one card")

    for card_id, correction in changes.items():
        if not card_id.strip() or card_id not in drafts or not isinstance(drafts[card_id], dict):
            raise ValueError(f"Unknown or invalid draft card: {card_id}")
        if not isinstance(correction, dict):
            raise ValueError(f"{card_id}: correction must be an object")
        draft, review = drafts[card_id], reviews.get(card_id, {})
        if "retry_placement_sha256" in correction:
            if "fields" in correction or "retry_error_code" in correction:
                raise ValueError(f"{card_id}: placement retry must not change or retry prose")
            source_sha256 = draft.get("source_sha256")
            placement = review.get("placement") if isinstance(review, dict) else None
            expected = correction["retry_placement_sha256"]
            if (
                not isinstance(source_sha256, str)
                or not re.fullmatch(r"[0-9a-f]{64}", source_sha256)
                or not isinstance(expected, str)
                or not re.fullmatch(r"[0-9a-f]{64}", expected)
                or not _reusable_placement(placement, source_sha256, sections)
                or hashlib.sha256(
                    json.dumps(
                        placement, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                    ).encode("utf-8")
                ).hexdigest()
                != expected
            ):
                raise ValueError(
                    f"{card_id}: retry_placement_sha256 must match the original source-bound placement"
                )
            reviews[card_id] = {key: value for key, value in review.items() if key != "placement"}
            continue
        retrying = "retry_error_code" in correction
        if retrying:
            error_code = correction["retry_error_code"]
            if (
                not isinstance(error_code, str)
                or not error_code.strip()
                or draft.get("error_code") != error_code
            ):
                raise ValueError(
                    f"{card_id}: retry_error_code must match the original draft failure"
                )
        replacements = correction.get("fields", {} if retrying else None)
        if not (retrying and isinstance(replacements, dict) and not replacements):
            _validate_fields(replacements, card_id, limits, complete=False)
        if not isinstance(review, dict):
            raise ValueError(f"{card_id}: review must be an object")
        source_sha256 = draft.get("source_sha256")
        if not isinstance(source_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
            raise ValueError(f"{card_id}: draft has no valid source SHA256")
        baseline = review.get("final", draft.get("fields"))
        empty_retry = retrying and baseline == {} and draft.get("fields") == {}
        if empty_retry:
            _validate_fields(replacements, card_id, limits, complete=True)
        if (
            not isinstance(baseline, dict)
            or (not baseline and not empty_retry)
            or baseline.keys() - limits.keys()
        ):
            raise ValueError(f"{card_id}: baseline must contain only original reader fields")
        retained = {name: text for name, text in baseline.items() if name not in replacements}
        if retained:
            _validate_fields(retained, card_id, limits, complete=False)
        if not retrying and all(baseline.get(name) == text for name, text in replacements.items()):
            raise ValueError(f"{card_id}: correction makes no change")
        fields = baseline | replacements
        _validate_fields(fields, card_id, limits, complete=True)
        draft["fields"] = fields
        if retrying:
            draft.pop("error_code")
        placement = review.get("placement")
        if _reusable_placement(placement, source_sha256, sections):
            reviews[card_id] = {"placement": placement}
        else:
            reviews.pop(card_id, None)

    # Finish every input check and serialization before creating anything. Write
    # all three files in a sibling temporary directory before publishing it.
    payloads = {
        name: (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        for name, value in (
            ("reader-entries.json", drafts),
            ("reader-delivery.json", reviews),
            ("source-review-corrections.json", changes),
        )
    }
    if all("retry_placement_sha256" in correction for correction in changes.values()):
        payloads["reader-entries.json"] = drafts_raw
    with tempfile.TemporaryDirectory(prefix=f".{output.name}-", dir=output.parent) as temporary:
        staging = Path(temporary)
        for name, raw in payloads.items():
            (staging / name).write_bytes(raw)
        if os.path.lexists(output):
            raise FileExistsError(f"Output already exists: {output}")
        staging.rename(output)
    return {
        "output": str(output.resolve()),
        "corrected_card_ids": list(changes),
        "contract": provenance,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Existing native reader checkpoint directory")
    parser.add_argument("output", type=Path, help="New, separate checkpoint directory")
    parser.add_argument(
        "corrections",
        type=Path,
        help="Source-checked card_id -> fields or exact placement-retry JSON",
    )
    parser.add_argument("--generator-src", type=Path, help="Absolute current release generator/src")
    args = parser.parse_args(argv)
    try:
        result = prepare_reader_checkpoint(
            args.source, args.output, args.corrections, generator_src=args.generator_src
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
