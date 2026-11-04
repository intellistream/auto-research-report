"""Compatibility command for the canonical immutable-master filler."""

import argparse
from pathlib import Path

from sage_vllm_daily.daily_report.diagram import fill

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--master", type=Path, required=True)
    parser.add_argument("--numbers", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    fill(args.master, args.numbers, args.output)
