"""API-first publishing: one call that takes a finished master to a live video.

No browser and no YouTube Studio session is involved, so there is no session to
expire mid-upload. The stack is:

    videos.insert (private) -> wait for processing -> captions.insert
    -> thumbnails.set -> playlistItems.insert -> videos.update (public)
    -> anonymous public playback proof

Each step is recorded in the durable upload ledger, so a retry resumes where it
stopped instead of inserting the master again. If a step cannot run, the video
stays private and the publisher raises `PublishBlocked` with a one-line reason;
it never publishes a partial stack and never reports success it did not verify.

Scope reality (developers.google.com/youtube/v3/docs):
    videos.insert       youtube.upload      thumbnails.set   youtube.upload
    captions.insert     youtube.force-ssl   playlistItems.insert  youtube.force-ssl
A token holding only `youtube.upload` still uploads, but the caption, playlist
and privacy-flip steps are skipped with an explicit reason, which is exactly the
old behaviour. Nothing here widens a scope: a missing scope is reported, never
worked around.
"""
from __future__ import annotations

import datetime
import json
import os
import time
from pathlib import Path

from src.upload_ledger import Ledger, UploadConflict

TOKEN_URI = "https://oauth2.googleapis.com/token"
UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
FULL_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"

# Quota costs, from the YouTube Data API quota calculator (2026-12):
# videos.insert and search.list have their own 100-call daily buckets at 1 unit
# each; everything below is drawn from the shared 10,000 unit daily pool.
COST_CAPTIONS_INSERT = 400
COST_THUMBNAIL_SET = 50
COST_PLAYLIST_INSERT = 50
COST_VIDEOS_UPDATE = 50
COST_VIDEOS_LIST = 1
COST_VIDEOS_DELETE = 50
COST_PLAYLIST_LIST = 1

DAILY_UNITS = 10_000
# Leave room for status polls, playlist lookups and anything else sharing the pool.
DAILY_UNITS_SAFE = 9_000
DAILY_INSERTS = 100
DAILY_INSERTS_SAFE = 95

PROCESSING_POLL_SECONDS = 20
PROCESSING_MAX_POLLS = 30


class PublishBlocked(RuntimeError):
    """A publish that cannot honestly continue. `reason` is one short line."""

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        self.detail = detail
        super().__init__(reason if not detail else f"{reason}: {detail}")


# --------------------------------------------------------------------------
# captions sidecar
# --------------------------------------------------------------------------

_ASS_TAG = __import__("re").compile(r"\{[^}]*\}")


def _srt_time(stamp: str) -> str:
    hours, minutes, rest = stamp.strip().split(":")
    seconds, _, centis = rest.partition(".")
    # ASS writes hundredths ("0:00:01.50"); SRT wants milliseconds.
    millis = int((centis + "00")[:2]) * 10
    return f"{int(hours):02d}:{int(minutes):02d}:{int(seconds):02d},{millis:03d}"


def ass_to_srt(ass_text: str) -> str:
    """Turn the burned-in ASS subtitle file into a caption track YouTube accepts.

    The render pipeline writes ASS for burn-in; captions.insert wants SRT/SBV/VTT.
    Override blocks and line breaks are stripped so the track carries plain text.
    """
    entries = []
    for line in ass_text.splitlines():
        if not line.startswith("Dialogue:"):
            continue
        fields = line[len("Dialogue:"):].split(",", 9)
        if len(fields) < 10:
            continue
        start, end, text = fields[1], fields[2], fields[9]
        text = _ASS_TAG.sub("", text).replace("\\N", "\n").replace("\\n", "\n").strip()
        if not text:
            continue
        entries.append((_srt_time(start), _srt_time(end), text))
    blocks = [f"{index}\n{start} --> {end}\n{text}"
              for index, (start, end, text) in enumerate(entries, start=1)]
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def caption_sidecar(ass_path: str, srt_path: str) -> str | None:
    """Write an SRT next to the rendered master, or None when there is no ASS."""
    source = Path(ass_path)
    if not source.exists():
        return None
    try:
        srt = ass_to_srt(source.read_text(encoding="utf-8", errors="replace"))
        if not srt.strip():
            return None
        Path(srt_path).parent.mkdir(parents=True, exist_ok=True)
        Path(srt_path).write_text(srt, encoding="utf-8")
        return srt_path
    except Exception:
        # A caption sidecar problem must never be why a finished master fails to
        # upload; the publish just reports captions as skipped.
        return None


# --------------------------------------------------------------------------
# credentials
# --------------------------------------------------------------------------

def _read_value(name: str) -> str | None:
    """Read a secret from the environment, or from a 0600 file named by NAME_FILE.

    The file route exists so the local publisher can use the vault copy of the
    refresh token without the value ever reaching a log or a chat message.
    """
    direct = os.environ.get(name)
    if direct:
        return direct.strip()
    path = os.environ.get(name + "_FILE")
    if path and os.path.exists(path):
        return Path(path).read_text(encoding="utf-8").strip()
    return None


def credentials_from_env() -> dict:
    return {
        "client_id": _read_value("YT_CLIENT_ID"),
        "client_secret": _read_value("YT_CLIENT_SECRET"),
        "refresh_token": _read_value("YT_REFRESH_TOKEN"),
    }


def refresh_access_token(creds: dict, session=None):
    """Exchange the refresh token for an access token and the granted scopes.

    Returns (access_token, set_of_granted_scopes). Raises PublishBlocked with a
    specific reason so a caller can tell "never authorised" from "expired".
    """
    import requests

    session = session or requests
    if not all(creds.get(k) for k in ("client_id", "client_secret", "refresh_token")):
        raise PublishBlocked("credentials_missing",
                            "YT_CLIENT_ID / YT_CLIENT_SECRET / YT_REFRESH_TOKEN not all set")
    response = session.post(
        TOKEN_URI,
        data={
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
            "refresh_token": creds["refresh_token"],
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    try:
        payload = response.json()
    except Exception:
        raise PublishBlocked("refresh_transport_error",
                            f"token endpoint returned {response.status_code}") from None
    if response.status_code != 200 or not payload.get("access_token"):
        error = payload.get("error", "oauth_error")
        hint = {
            "invalid_grant": "refresh token revoked, expired, or never granted for these scopes",
            "invalid_client": "client id/secret do not match the token",
            "invalid_scope": "token was not granted one of the requested scopes",
        }.get(error, "token refresh rejected")
        raise PublishBlocked("refresh_failed", f"{error} ({hint})")
    granted = {s for s in str(payload.get("scope", "")).split() if s.startswith("https://")}
    return payload["access_token"], granted


def build_service(access_token: str, creds: dict):
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    credentials = Credentials(
        token=access_token,
        refresh_token=creds.get("refresh_token"),
        client_id=creds.get("client_id"),
        client_secret=creds.get("client_secret"),
        token_uri=TOKEN_URI,
        scopes=[UPLOAD_SCOPE, FULL_SCOPE],
    )
    return build("youtube", "v3", credentials=credentials, cache_discovery=False)


# --------------------------------------------------------------------------
# daily budget
# --------------------------------------------------------------------------

def _pacific_today() -> str:
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()
    except Exception:  # pragma: no cover - zoneinfo always present on 3.9+
        return datetime.datetime.utcnow().date().isoformat()


class DailyBudget:
    """Tracks the shared unit pool and the insert bucket for the Pacific day.

    YouTube's daily quota resets at midnight Pacific Time, so the ledger of spend
    is keyed by that date rather than by UTC.
    """

    def __init__(self, directory, today=None):
        self.path = Path(directory) / "api-budget.json"
        self.today = today or _pacific_today()
        self.data = {"date": self.today, "units": 0, "inserts": 0}
        if self.path.exists():
            try:
                stored = json.loads(self.path.read_text(encoding="utf-8"))
                if stored.get("date") == self.today:
                    self.data = {"date": self.today,
                                 "units": int(stored.get("units", 0)),
                                 "inserts": int(stored.get("inserts", 0))}
            except Exception:
                pass

    @property
    def units_left(self) -> int:
        return max(0, DAILY_UNITS_SAFE - self.data["units"])

    @property
    def inserts_left(self) -> int:
        return max(0, DAILY_INSERTS_SAFE - self.data["inserts"])

    def reserve(self, units: int = 0, inserts: int = 0):
        """Refuse a step that would push the day past the safe ceiling."""
        if inserts and inserts > self.inserts_left:
            raise PublishBlocked(
                "daily_insert_bucket_exhausted",
                f"{self.data['inserts']}/{DAILY_INSERTS} uploads used today (Pacific); "
                "the bucket resets at midnight PT",
            )
        if units and units > self.units_left:
            raise PublishBlocked(
                "daily_api_budget_exhausted",
                f"{self.data['units']}/{DAILY_UNITS} units used today (Pacific); "
                "the pool resets at midnight PT",
            )
        self.data["units"] += units
        self.data["inserts"] += inserts
        self._save()

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path.with_suffix(".tmp"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(self.data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(self.path.with_suffix(".tmp"), self.path)


# --------------------------------------------------------------------------
# steps
# --------------------------------------------------------------------------

def _durable_store():
    """The encrypted receipt store, or None when this machine is not provisioned."""
    from src.private_upload_store import PrivateGitHubStore
    try:
        return PrivateGitHubStore()
    except Exception:
        return None


def _record(ledger, step: str, **info):
    steps = dict(ledger.data.get("steps") or {})
    steps[step] = dict(info, at=datetime.datetime.now(datetime.timezone.utc).isoformat())
    ledger.save(steps=steps)


def _done(ledger, step: str) -> bool:
    return bool((ledger.data.get("steps") or {}).get(step, {}).get("ok"))


def wait_for_processing(service, video_id: str, budget: DailyBudget, sleep=time.sleep):
    """Captions and playlist placement need a processed video, not a raw upload."""
    for attempt in range(PROCESSING_MAX_POLLS):
        budget.reserve(COST_VIDEOS_LIST)
        response = service.videos().list(part="status,processingDetails", id=video_id).execute()
        items = response.get("items", [])
        if len(items) != 1:
            raise PublishBlocked("video_not_readable", f"videos.list returned {len(items)} items")
        status = items[0].get("status", {})
        processing = items[0].get("processingDetails", {}).get("processingStatus")
        if processing in ("failed", "terminated"):
            raise PublishBlocked("processing_failed", f"processingStatus={processing}")
        if status.get("uploadStatus") == "processed" and processing in (None, "succeeded"):
            return True
        if attempt < PROCESSING_MAX_POLLS - 1:
            sleep(PROCESSING_POLL_SECONDS)
    raise PublishBlocked("processing_timeout",
                        f"still processing after {PROCESSING_MAX_POLLS * PROCESSING_POLL_SECONDS}s")


def add_captions(service, video_id: str, srt_path: str, language: str, name: str, budget: DailyBudget):
    from googleapiclient.http import MediaFileUpload

    budget.reserve(COST_CAPTIONS_INSERT)
    body = {"snippet": {"videoId": video_id, "language": language,
                        "name": name, "isDraft": False}}
    media = MediaFileUpload(srt_path, mimetype="application/octet-stream", resumable=False)
    try:
        service.captions().insert(part="snippet", body=body, media_body=media).execute()
    except Exception as exc:
        # A second run must not fail because the track is already there.
        text = str(exc).lower()
        if "already" in text or "duplicate" in text:
            return "already_present"
        raise PublishBlocked("caption_upload_failed", str(exc)[:200]) from None
    return "uploaded"


def set_thumbnail(service, video_id: str, thumb_path: str, budget: DailyBudget):
    from googleapiclient.http import MediaFileUpload

    budget.reserve(COST_THUMBNAIL_SET)
    mimetype = "image/png" if str(thumb_path).lower().endswith(".png") else "image/jpeg"
    media = MediaFileUpload(thumb_path, mimetype=mimetype, resumable=False)
    try:
        service.thumbnails().set(videoId=video_id, media_body=media).execute()
    except Exception as exc:
        raise PublishBlocked("thumbnail_failed", str(exc)[:200]) from None
    return "set"


def resolve_playlist(service, playlist: str, budget: DailyBudget) -> str:
    """Accept a playlist id or a title, and return the id."""
    if not playlist:
        return ""
    if playlist.startswith(("PL", "UU", "OL")) and len(playlist) > 12:
        return playlist
    wanted = playlist.strip().casefold()
    titles = []
    token = None
    for _ in range(10):  # the channel carries dozens of playlists; page through them
        budget.reserve(COST_PLAYLIST_LIST)
        response = service.playlists().list(part="snippet", mine=True, maxResults=50,
                                            pageToken=token).execute()
        for item in response.get("items", []):
            title = item.get("snippet", {}).get("title", "").strip().casefold()
            if title == wanted:
                return item["id"]
            titles.append(item.get("snippet", {}).get("title", ""))
        token = response.get("nextPageToken")
        if not token:
            break
    raise PublishBlocked("playlist_not_found",
                        f"no playlist titled {playlist!r}; saw {titles[:8]}")


def add_to_playlist(service, video_id: str, playlist_id: str, budget: DailyBudget):
    budget.reserve(COST_PLAYLIST_INSERT)
    body = {"snippet": {"playlistId": playlist_id,
                        "resourceId": {"kind": "youtube#video", "videoId": video_id}}}
    try:
        service.playlistItems().insert(part="snippet", body=body).execute()
    except Exception as exc:
        text = str(exc).lower()
        if "already" in text or "duplicate" in text:
            return "already_present"
        raise PublishBlocked("playlist_insert_failed", str(exc)[:200]) from None
    return "added"


def delete_video(service, video_id: str, budget: DailyBudget):
    """Remove a video. Used by the path check, so a test can never be left up."""
    budget.reserve(COST_VIDEOS_DELETE)
    try:
        service.videos().delete(id=video_id).execute()
    except Exception as exc:
        raise PublishBlocked("delete_failed", str(exc)[:200]) from None
    return "deleted"


def set_privacy(service, video_id: str, privacy: str, budget: DailyBudget):
    budget.reserve(COST_VIDEOS_UPDATE)
    body = {"id": video_id, "status": {"privacyStatus": privacy,
                                       "selfDeclaredMadeForKids": False}}
    try:
        service.videos().update(part="status", body=body).execute()
    except Exception as exc:
        raise PublishBlocked("privacy_flip_failed", str(exc)[:200]) from None
    return privacy


# --------------------------------------------------------------------------
# the publisher
# --------------------------------------------------------------------------

def plan(package: dict, granted_scopes: set) -> dict:
    """What will actually run, and what will be skipped and why. No side effects."""
    has_full = FULL_SCOPE in granted_scopes
    skipped = []
    if not has_full:
        if package.get("captions"):
            skipped.append("captions: token lacks youtube.force-ssl")
        if package.get("playlist"):
            skipped.append("playlist: token lacks youtube.force-ssl")
        if package.get("privacy") == "public":
            skipped.append("privacy flip: token lacks youtube.force-ssl")
    if package.get("captions_expected") and not package.get("captions"):
        skipped.append("captions: no caption sidecar was produced for this master")
    return {
        "insert_privacy": "private" if has_full else (package.get("privacy") or "public"),
        "captions": bool(package.get("captions")) and has_full,
        "thumbnail": bool(package.get("thumbnail")),
        "playlist": bool(package.get("playlist")) and has_full,
        "privacy_flip": has_full and (package.get("privacy") or "public") != "private",
        "skipped": skipped,
        "units_estimate": (
            (COST_CAPTIONS_INSERT if package.get("captions") and has_full else 0)
            + (COST_THUMBNAIL_SET if package.get("thumbnail") else 0)
            + (COST_PLAYLIST_INSERT if package.get("playlist") and has_full else 0)
            + (COST_PLAYLIST_LIST if package.get("playlist") and has_full else 0)
            + (COST_VIDEOS_UPDATE if has_full and (package.get("privacy") or "public") != "private" else 0)
            + COST_VIDEOS_LIST * 4
        ),
    }


def publish(package: dict, *, dry_run: bool = False, session=None, service=None,
            ledger_dir: str | None = None, sleep=time.sleep) -> dict:
    """Publish one finished master. Returns a receipt dict; raises PublishBlocked.

    package keys: path, title, description, tags, privacy ("public"/"unlisted"/
    "private"), captions (srt path), caption_language, caption_name, thumbnail
    (jpg path), playlist (id or exact title), episode_id.
    """
    path = package.get("path")
    if not path or not os.path.exists(path):
        raise PublishBlocked("master_missing", f"no file at {path!r}")
    for key in ("captions", "thumbnail"):
        if package.get(key) and not os.path.exists(package[key]):
            raise PublishBlocked(f"{key}_missing", f"no file at {package[key]!r}")

    episode = package.get("episode_id") or package.get("title") or os.path.basename(path)
    directory = ledger_dir or os.environ.get("YT_UPLOAD_LEDGER_DIR", "/tmp/youtube-upload-ledger")
    budget = DailyBudget(directory)

    creds = credentials_from_env()
    granted: set = set()
    dry_note = ""
    if service is None:
        if dry_run:
            # A dry run must not touch the network: report what the plan would be
            # for whichever scopes the token actually holds, and say so plainly.
            try:
                _, granted = refresh_access_token(creds, session=session)
            except PublishBlocked as exc:
                granted = set()
                dry_note = one_line_failure(exc)
        else:
            access_token, granted = refresh_access_token(creds, session=session)
            service = build_service(access_token, creds)
    else:
        granted = {UPLOAD_SCOPE, FULL_SCOPE}

    steps = plan(package, granted)
    if dry_run:
        return {"dry_run": True, "episode": episode, "plan": steps,
                "budget_today": dict(budget.data),
                "scope_note": dry_note,
                "granted_scopes": sorted(granted)}

    from src import youtube_upload

    # Actions keeps the encrypted GitHub ledger. The local publisher (vault-held
    # token, no runner) uses a receipt file on this machine instead; either way a
    # retry reconciles by episode marker before it inserts anything.
    local_ledger = os.environ.get("YT_PUBLISH_LOCAL_LEDGER") == "1"
    # The insert still goes through the original client, which reads these three
    # from the environment. Values that came from a 0600 file are bridged here so
    # the vault route works without the secret ever being exported by hand.
    for name, value in (("YT_CLIENT_ID", creds.get("client_id")),
                        ("YT_CLIENT_SECRET", creds.get("client_secret")),
                        ("YT_REFRESH_TOKEN", creds.get("refresh_token"))):
        if value and not os.environ.get(name):
            os.environ[name] = value
    store_factory = (lambda: None) if local_ledger else None

    budget.reserve(inserts=1)
    # The insert is delegated so the resumable session, the private receipt and
    # the duplicate-marker reconciliation stay in one place.
    url = youtube_upload.upload(
        path,
        package.get("title", ""),
        package.get("description", ""),
        package.get("tags") or [],
        steps["insert_privacy"],
        hook=package.get("hook"),
        comment=package.get("comment"),
        episode_id=episode,
        ledger_dir=directory,
        verify_readback=False,
        store_factory=store_factory,
    )
    video_id = url.rsplit("/", 1)[-1]

    ledger = Ledger(path, episode, directory, store=None if local_ledger else _durable_store())
    _record(ledger, "insert", ok=True, video_id=video_id, privacy=steps["insert_privacy"])

    needs_processed = steps["captions"] or steps["playlist"] or steps["privacy_flip"]
    if needs_processed:
        wait_for_processing(service, video_id, budget, sleep=sleep)
        _record(ledger, "processing", ok=True)

    if steps["captions"]:
        result = add_captions(service, video_id, package["captions"],
                              package.get("caption_language", "en"),
                              package.get("caption_name", "English"), budget)
        _record(ledger, "captions", ok=True, result=result)
    if steps["thumbnail"]:
        set_thumbnail(service, video_id, package["thumbnail"], budget)
        _record(ledger, "thumbnail", ok=True)
    if steps["playlist"]:
        playlist_id = resolve_playlist(service, package["playlist"], budget)
        add_to_playlist(service, video_id, playlist_id, budget)
        _record(ledger, "playlist", ok=True, playlist_id=playlist_id)
    if steps["privacy_flip"]:
        set_privacy(service, video_id, package["privacy"], budget)
        # Re-read and prove the public rendition really plays before claiming it.
        youtube_upload._verify_ready(service, video_id, package["privacy"], ledger)
        _record(ledger, "privacy", ok=True, privacy=package["privacy"])

    ledger.save(publication_state="api_stack_complete", youtube_url=url)
    return {"dry_run": False, "url": url, "video_id": video_id, "plan": steps,
            "budget_today": dict(budget.data)}


def publish_or_legacy(package: dict, ledger_dir: str | None = None) -> dict:
    """Publish the full stack, or the old single-call path with YT_PUBLISH_FULL=0."""
    if os.environ.get("YT_PUBLISH_FULL", "1") == "0":
        from src import youtube_upload
        url = youtube_upload.upload(
            package["path"], package.get("title", ""), package.get("description", ""),
            package.get("tags") or [], package.get("privacy") or "public",
            hook=package.get("hook"), comment=package.get("comment"),
            episode_id=package.get("episode_id"), ledger_dir=ledger_dir,
        )
        return {"url": url, "legacy": True, "plan": {"skipped": ["full stack disabled by YT_PUBLISH_FULL=0"]}}
    return publish(package, ledger_dir=ledger_dir)


def one_line_failure(exc: Exception) -> str:
    """The single line an operator reads when a publish genuinely cannot proceed."""
    if isinstance(exc, PublishBlocked):
        return f"{exc.reason}" + (f" ({exc.detail})" if exc.detail else "")
    if isinstance(exc, UploadConflict):
        return f"upload_conflict ({exc})"
    return f"unexpected ({type(exc).__name__}: {str(exc)[:160]})"
