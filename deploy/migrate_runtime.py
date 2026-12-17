"""Copy an offline runtime directory and upgrade journals and receipts in the copy."""

import argparse
import json
import os
import shutil
import tempfile
from pathlib import Path

from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.sessions.transcript import Session


def version(record):
    if not isinstance(record, dict) or record.get("schema_version", 1) != 1:
        raise ValueError("Unsupported runtime record.")
    return {**record, "schema_version": 1}


def migrate(source: Path, destination: Path):
    source = source.resolve(strict=True)
    destination = destination.resolve()
    if destination.exists() or destination.is_relative_to(source):
        raise ValueError("Use a new destination outside the source directory.")
    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        copy = Path(staging) / "runtime"
        shutil.copytree(source, copy, symlinks=True)
        for path in copy.glob("sessions/*.jsonl"):
            if path.is_symlink() or not path.resolve().is_relative_to(copy):
                raise ValueError(f"Refusing to rewrite linked journal: {path.name}")
            session = Session(copy)
            records = []
            for line in path.read_bytes().splitlines(keepends=True):
                if not line.endswith(b"\n"):
                    # Keep the fragment for the repository's normal recovery path.
                    records.append(line)
                    break
                record = version(json.loads(line))
                JournalRepository.apply(session, record)
                records.append(json.dumps(record, ensure_ascii=False).encode() + b"\n")
            path.write_bytes(b"".join(records))
        for path in copy.glob("runs/*/receipt.json"):
            if path.is_symlink() or not path.resolve().is_relative_to(copy):
                raise ValueError("Refusing to rewrite linked receipt.")
            record = version(json.loads(path.read_bytes()))
            if not isinstance(record["attempt_id"], str) or not isinstance(record["result"], dict):
                raise ValueError("Invalid Worker receipt.")
            path.write_text(json.dumps(record, ensure_ascii=False) + "\n")
        os.rename(copy, destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    migrate(args.source, args.destination)
