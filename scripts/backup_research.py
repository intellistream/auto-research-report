"""Create a consistent backup of a running research SQLite database."""

import argparse
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    database = args.data_dir / "research.sqlite3"
    if not database.is_file():
        parser.error("research database does not exist")
    os.umask(0o077)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    output = args.output_dir / f"research-{stamp}.sqlite3"
    # Opening the source read-only prevents an accidentally empty new database.
    with (
        sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as source,
        sqlite3.connect(output) as destination,
    ):
        source.backup(destination)
        result = destination.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        raise RuntimeError("backup integrity check failed")
    print(output)


if __name__ == "__main__":
    main()
