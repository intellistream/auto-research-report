"""Archive exact sealed bytes, including incidental bytecode required by manifests."""
import base64
import gzip
import hashlib
import json
from pathlib import Path

root = Path(__file__).resolve().parent
repo = root.parents[1] / "auto-research-report"
target = repo / "docs/quality-cases/report-sections-20261104"
target.mkdir(parents=True, exist_ok=True)
index = {}
for name in ("paired", "production-r2", "preservation-r2"):
    source = root / name
    manifest = json.loads((source / "manifest.json").read_text("utf-8"))
    assert manifest["status"] == "completed"
    paths = ["manifest.json", *manifest["artifacts_sha256"]]
    blobs = {}
    for relative in paths:
        path = (source / relative).resolve()
        assert path.is_relative_to(source.resolve())
        raw = path.read_bytes()
        if relative != "manifest.json":
            assert hashlib.sha256(raw).hexdigest() == manifest["artifacts_sha256"][relative]
        blobs[relative] = base64.b64encode(raw).decode("ascii")
    payload = dict(format="file-bytes-base64-v1", files=blobs)
    output = target / (name + "-artifacts.json.gz")
    output.write_bytes(gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"), mtime=0))
    restored = json.loads(gzip.decompress(output.read_bytes()))["files"]
    assert all(base64.b64decode(restored[p]) == (source / p).read_bytes() for p in paths)
    index[output.name] = dict(sha256=hashlib.sha256(output.read_bytes()).hexdigest(), files=len(paths))

for name in ("paired-assessment.json", "production-assessment.json", "postrun-audit.json",
             "run_preservation_probes.py", "postrun_audit.py", "publish_artifacts.py",
             "production-launch-error.txt"):
    (target / name).write_bytes((root / name).read_bytes())
(target / "preservation-launch-failure.json").write_bytes((root / "preservation/manifest.json").read_bytes())
(target / "production-launch-failure.json").write_bytes((root / "production/manifest.json").read_bytes())
(target / "evaluator-labels.json").write_bytes((root.parent / "2026-11-03-section-evaluation/production/inputs/evaluator_labels.json").read_bytes())
(target / "adjudications.json").write_bytes((repo / "examples/eval/report-section-adjudications-20261104.json").read_bytes())
(target / "sha256.json").write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
print(json.dumps(index, indent=2))
