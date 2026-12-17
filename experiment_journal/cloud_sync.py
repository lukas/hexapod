"""Publish the completed journal assets to its dedicated private GCP bucket.

Uses the computer's normal gcloud login. Never copies credentials or ingest-token.
"""
import argparse
import json
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .store import atomic_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path.home() / ".hexapod/journal")
    parser.add_argument("--gcloud", default="gcloud")
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--account", default="lukeab@gmail.com")
    args = parser.parse_args()
    if not args.bucket.startswith("gs://") or "/" in args.bucket[5:].strip("/"):
        parser.error("Use a dedicated bucket root, gs://bucket-name")
    prefix = [args.gcloud, "--account=" + args.account, "--project=l2k-infra-2026", "--quiet", "storage"]
    with tempfile.TemporaryDirectory(prefix="journal-cloud-index-") as directory:
        stage = Path(directory)
        for name in ("events.jsonl", "recordings.json", "imported-recordings.json", "status.json", "clip-status.json"):
            source = args.data_dir / name
            if source.exists():
                contents = source.read_bytes()
                if name.endswith("jsonl") and contents and not contents.endswith(b"\n"):
                    contents = contents[:contents.rfind(b"\n") + 1]
                (stage / name).write_bytes(contents)
        # Freeze indexes before uploading assets, so new clips produced during
        # an upload cannot enter the published index before their video arrives.
        # Retention mirrors only this application's dedicated bucket prefix.
        subprocess.run(prefix + ["rsync", str(args.data_dir / "assets"), args.bucket.rstrip("/") + "/assets", "--recursive", "--delete-unmatched-destination-objects", "--exclude=.*\\.(tmp|partial)$"], check=True)
        stamp = {"synced_at": datetime.now(timezone.utc).isoformat(), "bucket": args.bucket, "access": "private IAM; no camera or robot endpoints exposed"}
        atomic_json(stage / "cloud-sync.json", stamp)
        subprocess.run(prefix + ["rsync", str(stage), args.bucket, "--recursive"], check=True)
        atomic_json(args.data_dir / "cloud-sync.json", stamp)
    print(json.dumps(stamp))


if __name__ == "__main__":
    main()
