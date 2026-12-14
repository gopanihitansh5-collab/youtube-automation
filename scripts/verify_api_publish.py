#!/usr/bin/env python3
"""Prove the API publish path once, with a real master, then remove the video.

    python scripts/verify_api_publish.py --master m.mp4 --ass m.ass \
        --thumbnail t.jpg --playlist "30s Fix" --title "[API test] ..." \
        --mode unlisted

Steps: insert private, wait for processing, caption track from the render's own
ASS, thumbnail, playlist, then either stay private or flip to unlisted so the
served video can be fetched anonymously and proven to play. The video is deleted
at the end, including when a step fails.

A private video cannot be fetched anonymously, so the anonymous playback proof
needs --mode unlisted. Neither mode is public, and nothing is left behind.
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import youtube_publish as yp  # noqa: E402
from src.upload_ledger import Ledger  # noqa: E402

TEST_TITLE_PREFIX = "[API test]"


def ledger_video_id(master, episode, directory):
    try:
        return Ledger(master, episode, directory, store=None).data.get("video_id")
    except Exception:
        return None


def read_back(service, video_id, playlist_id):
    """Independent confirmation of every step, from separate API reads."""
    evidence = {}
    video = service.videos().list(part="snippet,status,processingDetails",
                                  id=video_id).execute()
    item = (video.get("items") or [{}])[0]
    evidence["video"] = {
        "title": item.get("snippet", {}).get("title"),
        "privacyStatus": item.get("status", {}).get("privacyStatus"),
        "uploadStatus": item.get("status", {}).get("uploadStatus"),
        "processingStatus": item.get("processingDetails", {}).get("processingStatus"),
        "hasCustomThumbnail": any(
            t.get("url") for t in (item.get("snippet", {}).get("thumbnails") or {}).values()),
    }
    tracks = service.captions().list(part="snippet", videoId=video_id).execute()
    evidence["captions"] = [
        {"id": t.get("id"), "language": t.get("snippet", {}).get("language"),
         "name": t.get("snippet", {}).get("name"),
         "trackKind": t.get("snippet", {}).get("trackKind")}
        for t in tracks.get("items", [])
    ]
    items = service.playlistItems().list(part="snippet", playlistId=playlist_id,
                                         maxResults=50).execute()
    evidence["playlist"] = [
        {"videoId": i.get("snippet", {}).get("resourceId", {}).get("videoId"),
         "title": i.get("snippet", {}).get("title")}
        for i in items.get("items", []) if i.get("snippet", {}).get("resourceId", {}).get("videoId") == video_id
    ]
    return evidence


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--master", required=True)
    parser.add_argument("--ass", required=True)
    parser.add_argument("--thumbnail", required=True)
    parser.add_argument("--playlist", required=True, help="exact playlist title or id")
    parser.add_argument("--title", required=True)
    parser.add_argument("--description", default="Path check for the API publisher. Not a published video.")
    parser.add_argument("--tags", default="api-test")
    parser.add_argument("--episode-id", default="api-test")
    parser.add_argument("--mode", choices=["private", "unlisted"], default="private")
    args = parser.parse_args(argv)

    if not args.title.startswith(TEST_TITLE_PREFIX):
        print(f"refusing: the title must start with {TEST_TITLE_PREFIX!r} so this can never look like real content",
              file=sys.stderr)
        return 2

    directory = os.environ.get("YT_UPLOAD_LEDGER_DIR", "/tmp/youtube-upload-ledger")
    os.environ["YT_PUBLISH_LOCAL_LEDGER"] = "1"
    report = {"mode": args.mode, "steps": {}, "deleted": False}
    video_id = None
    service = None
    try:
        creds = yp.credentials_from_env()
        access_token, granted = yp.refresh_access_token(creds)
        report["granted_scopes"] = sorted(granted)
        report["has_force_ssl"] = yp.FULL_SCOPE in granted
        service = yp.build_service(access_token, creds)

        srt = yp.caption_sidecar(args.ass, str(Path(directory) / "api-test.srt"))
        package = {
            "path": args.master, "title": args.title, "description": args.description,
            "tags": [t for t in args.tags.split(",") if t], "privacy": args.mode,
            "captions": srt, "captions_expected": True,
            "thumbnail": args.thumbnail, "playlist": args.playlist,
            "episode_id": args.episode_id,
        }
        report["plan"] = yp.plan(package, granted)

        result = yp.publish(package, ledger_dir=directory)
        video_id = result["video_id"]
        report["steps"]["publish"] = {"ok": True, "url": result["url"],
                                      "budget": result["budget_today"]}
        playlist_id = yp.resolve_playlist(service, args.playlist, yp.DailyBudget(directory))
        report["steps"]["read_back"] = read_back(service, video_id, playlist_id)
        if args.mode == "unlisted":
            # The pipeline's own verifier only runs its anonymous proof for a
            # public video, so an unlisted path check asks for it explicitly.
            from src.public_media_check import verify as public_verify
            report["steps"]["served_playback_proof"] = public_verify(video_id, args.master)
        else:
            report["steps"]["served_playback_proof"] = (
                "skipped: a private video cannot be fetched anonymously")
    except Exception as exc:  # noqa: BLE001 - report the line, then clean up
        report["steps"]["error"] = yp.one_line_failure(exc)
        report["error_type"] = type(exc).__name__
        video_id = video_id or ledger_video_id(args.master, args.episode_id, directory)
    finally:
        if video_id and service is not None:
            try:
                yp.delete_video(service, video_id, yp.DailyBudget(directory))
                gone = service.videos().list(part="status", id=video_id).execute()
                report["deleted"] = not (gone.get("items") or [])
                report["deleted_video_id"] = video_id
            except Exception as exc:  # noqa: BLE001
                report["delete_error"] = yp.one_line_failure(exc)
                report["deleted_video_id"] = video_id

    print(json.dumps(report, indent=2, sort_keys=True))
    ok = (report.get("steps", {}).get("error") is None and report.get("deleted")
          and not report.get("delete_error"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
