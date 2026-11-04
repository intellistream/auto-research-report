"""Seal all experiments, including the rejected selection-only variant."""
import base64
import gzip
import hashlib
import json
from pathlib import Path

root = Path(__file__).resolve().parent
repo = root.parents[1] / "auto-research-report"
target = repo / "docs/quality-cases/section-primary-role-20261104"
target.mkdir(parents=True, exist_ok=True)
index = {}
for name, directory in (("selection", "paired"), ("approval", "approval"),
                        ("production", "production"), ("preservation", "preservation")):
    source = root / directory
    manifest = json.loads((source / "manifest.json").read_text("utf-8"))
    assert manifest["status"] == "completed"
    files = {}
    for relative in ["manifest.json", *manifest["artifacts_sha256"]]:
        path = (source / relative).resolve()
        assert path.is_relative_to(source.resolve())
        raw = path.read_bytes()
        if relative != "manifest.json":
            assert hashlib.sha256(raw).hexdigest() == manifest["artifacts_sha256"][relative]
        files[relative] = base64.b64encode(raw).decode("ascii")
    output = target / (name + "-artifacts.json.gz")
    output.write_bytes(gzip.compress(json.dumps(dict(format="file-bytes-base64-v1", files=files),
                                               ensure_ascii=False).encode("utf-8"), mtime=0))
    restored = json.loads(gzip.decompress(output.read_bytes()))["files"]
    assert all(base64.b64decode(restored[p]) == (source / p).read_bytes() for p in files)
    index[output.name] = dict(sha256=hashlib.sha256(output.read_bytes()).hexdigest(), files=len(files))
for name in ("selection-assessment.json", "approval-assessment.json", "production-assessment.json",
             "audit.json", "audit.py", "run_preservation_probes.py", "publish.py"):
    (target / name).write_bytes((root / name).read_bytes())
(target / "previous-assessment.json").write_bytes((root.parent / "2026-11-04-section-repair/paired-assessment.json").read_bytes())
(target / "evaluator-labels.json").write_bytes((root.parent / "2026-11-03-section-evaluation/production/inputs/evaluator_labels.json").read_bytes())
(target / "adjudications.json").write_bytes((repo / "examples/eval/report-section-adjudications-20261104.json").read_bytes())
(target / "sha256.json").write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
print(json.dumps(index, indent=2))
