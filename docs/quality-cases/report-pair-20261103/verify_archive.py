"""Verify frozen bytes and the paired analysis comparison; zero model calls."""

import hashlib
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def main():
    entries = json.loads((ROOT / "archive-entries.json").read_text(encoding="utf-8"))
    with zipfile.ZipFile(ROOT / "a6000-frozen-runs.zip") as archive:
        assert set(archive.namelist()) == set(entries)
        for name, expected in entries.items():
            assert digest(archive.read(name)) == expected, name
        for name in entries:
            if not name.endswith("/manifest.json"):
                continue
            manifest = json.loads(archive.read(name))
            prefix = name.rsplit("/", 1)[0] + "/"
            for field in ("files", "artifacts_sha256"):
                for relative, expected in manifest.get(field, {}).items():
                    assert digest(archive.read(prefix + relative)) == expected
        manifest = json.loads(archive.read("a6000-loop/manifest.json"))
        available, unchanged, failed = 0, 0, 0
        for case in manifest["cases"]:
            result = json.loads(archive.read(f"a6000-loop/cases/{case['id']}/result.json"))
            if result["initial_card"] is None:
                failed += 1
                assert result["current_loop"] is None
                continue
            available += 1
            assert result["loop_input_sha256"] == result["initial_card_sha256"]
            unchanged += result["no_loop"]["analysis"] == result["current_loop"]["analysis"]
        assert (available, unchanged, failed) == (6, 6, 2)
    print(f"Verified {len(entries)} frozen files; 6/6 analyses unchanged; 2 initial failures")
    print("Byte preservation is not semantic approval or a human editing-time measurement.")


if __name__ == "__main__":
    main()
