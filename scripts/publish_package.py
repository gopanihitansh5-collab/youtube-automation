#!/usr/bin/env python3
"""Publish one finished master through the YouTube Data API.

    python scripts/publish_package.py package.json            # publish
    python scripts/publish_package.py package.json --dry-run   # plan only, no network

package.json:
    {
      "path": "/downloads/646-master.mp4",
      "title": "... #Shorts",
      "description": "...",
      "tags": ["ai", "news"],
      "privacy": "public",
      "captions": "/downloads/646.srt",
      "thumbnail": "/downloads/646-thumb.jpg",
      "playlist": "Alpha Explorer | AI News Shorts",
      "episode_id": "short:646"
    }

Credentials come from YT_CLIENT_ID / YT_CLIENT_SECRET / YT_REFRESH_TOKEN, or
from the files named by the matching *_FILE variables, so the vault copy of the
refresh token can be read from a 0600 file and deleted afterwards. The value is
never printed.

Exit codes: 0 published (or dry run ok), 1 blocked (one line on stderr, reason
also written to <ledger>/last-failure.json).
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.youtube_publish import PublishBlocked, one_line_failure, publish  # noqa: E402


def main(argv):
    if len(argv) < 2:
        print("usage: publish_package.py <package.json> [--dry-run]", file=sys.stderr)
        return 2
    package = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    dry_run = "--dry-run" in argv[2:]
    directory = os.environ.get("YT_UPLOAD_LEDGER_DIR", "/tmp/youtube-upload-ledger")
    try:
        result = publish(package, dry_run=dry_run, ledger_dir=directory)
    except Exception as exc:  # noqa: BLE001 - every failure gets one honest line
        line = one_line_failure(exc)
        Path(directory).mkdir(parents=True, exist_ok=True)
        (Path(directory) / "last-failure.json").write_text(
            json.dumps({"package": package.get("episode_id"), "reason": line}), encoding="utf-8")
        print(f"PUBLISH BLOCKED: {line}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    if dry_run:
        print("DRY RUN: nothing uploaded, nothing changed on the channel.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
