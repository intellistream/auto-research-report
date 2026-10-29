"""Verify any complete, partial or failed arXiv collection offline."""

import argparse
from pathlib import Path

from sage_vllm_daily.collectors.arxiv_replay import replay_arxiv_collection


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay a complete arXiv archive")
    parser.add_argument("--input", required=True, type=Path)
    args = parser.parse_args()
    result = replay_arxiv_collection(args.input)
    for key, value in result.items():
        print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
