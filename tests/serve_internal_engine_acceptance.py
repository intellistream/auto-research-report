"""Explicit loopback-only controlled engine for cross-service acceptance; not production."""

import argparse
import hashlib
import json
import os
import stat
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sage_vllm_daily.internal_engine.app import create_app


def controlled_report(query, *, days, progress):
    progress("synthesizing")
    return {
        "query": query,
        "title": query,
        "version": "controlled-dual-service",
        "asOf": "2026-11-29",
        "synthesisStatus": "generated",
        "review": {"status": "needs_revision", "issues": ["Controlled evidence limitation"]},
        "coverage": {
            "startDate": "2026-10-30",
            "endDate": "2026-11-29",
            "searchTerms": [query],
            "sources": [
                {
                    "source": "arXiv",
                    "status": "complete",
                    "returned": 0,
                    "note": "Controlled fixture",
                }
            ],
        },
        "papers": [],
        "pullRequests": [],
        "references": [],
        "gaps": [],
        "limitations": [],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument("--port", type=int, default=18780)
    parser.add_argument("--resume-isolated", action="store_true")
    args = parser.parse_args()
    if not args.state_dir.is_absolute() or not 1024 <= args.port <= 65535:
        parser.error("new explicit isolated state directory and loopback port required")
    if (
        not args.token_file.is_absolute()
        or args.token_file.is_symlink()
        or not args.token_file.is_file()
    ):
        parser.error("private server token file required")
    if stat.S_IMODE(args.token_file.stat().st_mode) & 0o077:
        parser.error("token file must be mode 0600")
    token = args.token_file.read_text().strip()
    marker = args.state_dir / "controlled-engine.json"
    fingerprint = hashlib.sha256(token.encode()).hexdigest()
    if args.resume_isolated:
        if not marker.is_file() or json.loads(marker.read_text()) != {
            "testOnly": True,
            "tokenHash": fingerprint,
        }:
            parser.error("only a matching controlled engine may resume")
    else:
        if args.state_dir.exists():
            parser.error("use a new isolated state directory")
        args.state_dir.mkdir(mode=0o700, parents=True)
        marker.write_text(json.dumps({"testOnly": True, "tokenHash": fingerprint}))
        marker.chmod(0o600)

    def query(text, *, days, progress):
        progress("synthesizing")
        if text.startswith("HOLD"):
            deadline = time.monotonic() + 120
            while not (args.state_dir / "release-worker").exists():
                if time.monotonic() > deadline:
                    raise RuntimeError("controlled hold expired")
                time.sleep(0.1)
        time.sleep(0.2)
        if text.startswith("FAIL"):
            raise RuntimeError("controlled generation failure")
        return controlled_report(text, days=days, progress=progress)

    def pdf(report, path):
        path.write_bytes(b"%PDF-1.4\nControlled dual-service fixture\n%%EOF\n")

    os.umask(0o077)
    app = create_app(
        data_dir=args.state_dir, token=token, query=query, pdf_renderer=pdf, minimum_free_bytes=0
    )
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=args.port, proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
