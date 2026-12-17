"""Usage: uv run python -m experiment_journal.ingest event.json [--data-dir PATH]."""
import argparse
import json
from pathlib import Path
from .store import append_event


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("event", type=Path)
    parser.add_argument("--data-dir", type=Path, default=Path.home() / ".hexapod/journal")
    args = parser.parse_args()
    added = append_event(args.data_dir / "events.jsonl", json.loads(args.event.read_text()))
    print("appended" if added else "already recorded")


if __name__ == "__main__":
    main()
