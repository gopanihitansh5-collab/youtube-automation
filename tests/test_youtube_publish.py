"""Publishing through the Data API: order, privacy, degradation, budget, dry run.

Nothing here talks to YouTube. A fake service records the calls the publisher
would make, so the sequence and the fail-closed behaviour are checkable offline.
"""
import json
import os
import tempfile
import unittest
from unittest import mock

from src import youtube_publish as yp


class _Exec:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class FakeService:
    """Records every API call; returns shaped responses."""

    def __init__(self, processing="succeeded", caption_error=None, playlists=None):
        self.calls = []
        self.processing = processing
        self.caption_error = caption_error
        self.playlist_data = playlists if playlists is not None else [
            {"id": "PLnews", "snippet": {"title": "Alpha Explorer | AI News Shorts"}},
        ]
        self.privacy = "private"

    # resource groups -----------------------------------------------------
    def videos(self):
        return _Videos(self)

    def captions(self):
        return _Captions(self)

    def thumbnails(self):
        return _Thumbnails(self)

    def playlists(self):
        return _Playlists(self)

    def playlistItems(self):
        return _PlaylistItems(self)

    # helpers -------------------------------------------------------------
    def names(self):
        return [c[0] for c in self.calls]


class _Videos:
    def __init__(self, svc):
        self.svc = svc

    def list(self, **kwargs):
        self.svc.calls.append(("videos.list", kwargs))
        svc = self.svc

        def run():
            return {"items": [{
                "status": {"uploadStatus": "processed", "privacyStatus": svc.privacy},
                "processingDetails": {"processingStatus": svc.processing},
            }]}
        return _Exec(run)

    def delete(self, id=None):
        self.svc.calls.append(("videos.delete", {"id": id}))
        svc = self.svc
        svc.deleted = True
        return _Exec(lambda: None)

    def update(self, part=None, body=None):
        self.svc.calls.append(("videos.update", {"part": part, "body": body}))
        svc = self.svc
        svc.privacy = body["status"]["privacyStatus"]
        return _Exec(lambda: {"id": body["id"]})


class _Captions:
    def __init__(self, svc):
        self.svc = svc

    def insert(self, part=None, body=None, media_body=None):
        self.svc.calls.append(("captions.insert", {"part": part, "body": body}))
        svc = self.svc

        def run():
            if svc.caption_error:
                raise RuntimeError(svc.caption_error)
            return {"id": "cap-1"}
        return _Exec(run)


class _Thumbnails:
    def __init__(self, svc):
        self.svc = svc

    def set(self, videoId=None, media_body=None):
        self.svc.calls.append(("thumbnails.set", {"videoId": videoId}))
        return _Exec(lambda: {"kind": "youtube#thumbnailSetResponse"})


class _Playlists:
    def __init__(self, svc):
        self.svc = svc

    def list(self, **kwargs):
        self.svc.calls.append(("playlists.list", kwargs))
        svc = self.svc
        return _Exec(lambda: {"items": svc.playlist_data})


class _PlaylistItems:
    def __init__(self, svc):
        self.svc = svc

    def insert(self, part=None, body=None):
        self.svc.calls.append(("playlistItems.insert", {"part": part, "body": body}))
        return _Exec(lambda: {"id": "pli-1"})


def _package(directory, **overrides):
    master = os.path.join(directory, "master.mp4")
    with open(master, "wb") as stream:
        stream.write(b"fake-mp4-bytes" * 64)
    captions = os.path.join(directory, "captions.srt")
    with open(captions, "w", encoding="utf-8") as stream:
        stream.write("1\n00:00:00,000 --> 00:00:02,000\nhello\n")
    thumb = os.path.join(directory, "thumb.jpg")
    with open(thumb, "wb") as stream:
        stream.write(b"\xff\xd8\xff\xd9")
    package = {
        "path": master, "title": "A test #Shorts", "description": "desc",
        "tags": ["ai"], "privacy": "public", "captions": captions,
        "thumbnail": thumb, "playlist": "Alpha Explorer | AI News Shorts",
        "episode_id": "short:test",
    }
    package.update(overrides)
    return package


class PlanTests(unittest.TestCase):
    def test_full_scope_runs_the_whole_stack(self):
        steps = yp.plan({"captions": "a.srt", "thumbnail": "t.jpg",
                         "playlist": "PLx", "privacy": "public"},
                        {yp.UPLOAD_SCOPE, yp.FULL_SCOPE})
        self.assertEqual(steps["insert_privacy"], "private")
        self.assertTrue(steps["captions"] and steps["playlist"] and steps["privacy_flip"])
        self.assertEqual(steps["skipped"], [])
        self.assertEqual(steps["units_estimate"],
                         yp.COST_CAPTIONS_INSERT + yp.COST_THUMBNAIL_SET
                         + yp.COST_PLAYLIST_INSERT + yp.COST_PLAYLIST_LIST
                         + yp.COST_VIDEOS_UPDATE + yp.COST_VIDEOS_LIST * 4)

    def test_unlisted_is_a_flip_not_a_skip(self):
        steps = yp.plan({"captions": "a.srt", "thumbnail": "t.jpg", "playlist": "PLx",
                         "privacy": "unlisted"}, {yp.UPLOAD_SCOPE, yp.FULL_SCOPE})
        self.assertEqual(steps["insert_privacy"], "private")
        self.assertTrue(steps["privacy_flip"])

    def test_private_needs_no_flip(self):
        steps = yp.plan({"privacy": "private"}, {yp.UPLOAD_SCOPE, yp.FULL_SCOPE})
        self.assertEqual(steps["insert_privacy"], "private")
        self.assertFalse(steps["privacy_flip"])

    def test_upload_only_scope_degrades_with_a_named_reason(self):
        steps = yp.plan({"captions": "a.srt", "thumbnail": "t.jpg",
                         "playlist": "PLx", "privacy": "public"},
                        {yp.UPLOAD_SCOPE})
        self.assertEqual(steps["insert_privacy"], "public")
        self.assertFalse(steps["captions"])
        self.assertTrue(steps["thumbnail"])  # thumbnails.set accepts youtube.upload
        self.assertFalse(steps["playlist"])
        self.assertFalse(steps["privacy_flip"])
        joined = " ".join(steps["skipped"])
        self.assertIn("captions", joined)
        self.assertIn("force-ssl", joined)


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.package = _package(self.dir)
        patcher = mock.patch("src.youtube_upload.upload",
                             return_value="https://youtu.be/vid123")
        self.insert = patcher.start()
        self.addCleanup(patcher.stop)
        verify = mock.patch("src.public_media_check.verify", return_value={"anonymous": True})
        self.public_verify = verify.start()
        self.addCleanup(verify.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_full_stack_order_private_then_public(self):
        service = FakeService()
        result = yp.publish(self.package, service=service, ledger_dir=self.dir, sleep=lambda s: None)
        self.assertEqual(result["url"], "https://youtu.be/vid123")
        self.assertEqual(self.insert.call_args.args[4], "private")
        order = [name for name in service.names()
                 if name in ("captions.insert", "thumbnails.set", "playlistItems.insert",
                             "videos.update")]
        self.assertEqual(order, ["captions.insert", "thumbnails.set",
                                 "playlistItems.insert", "videos.update"])
        update = [c for c in service.calls if c[0] == "videos.update"][0][1]
        self.assertEqual(update["body"]["status"]["privacyStatus"], "public")
        self.assertTrue(self.public_verify.called, "public rendition must be proven")
        receipt_path = os.path.join(
            self.dir, [f for f in os.listdir(self.dir) if f.endswith(".json")
                       and f.startswith("ae-receipt-")][0])
        with open(receipt_path, encoding="utf-8") as stream:
            receipt = json.load(stream)
        self.assertEqual(receipt["publication_state"], "api_stack_complete")
        self.assertTrue(receipt["steps"]["privacy"]["ok"])

    def test_upload_only_token_never_flips_public(self):
        service = FakeService()
        yp.publish(self.package, service=service, ledger_dir=self.dir, sleep=lambda s: None)
        # service= bypasses the refresh, so prove the degradation path directly:
        with mock.patch.object(yp, "refresh_access_token", return_value=("tok", {yp.UPLOAD_SCOPE})):
            service2 = FakeService()
            with mock.patch.object(yp, "build_service", return_value=service2):
                yp.publish(dict(self.package, episode_id="short:test2"),
                           ledger_dir=self.dir, sleep=lambda s: None)
        self.assertNotIn("videos.update", service2.names())
        self.assertNotIn("captions.insert", service2.names())
        self.assertEqual(self.insert.call_args_list[-1].args[4], "public")

    def test_processing_failure_never_reaches_public(self):
        service = FakeService(processing="failed")
        with self.assertRaises(yp.PublishBlocked) as caught:
            yp.publish(self.package, service=service, ledger_dir=self.dir, sleep=lambda s: None)
        self.assertEqual(caught.exception.reason, "processing_failed")
        self.assertNotIn("videos.update", service.names())
        self.assertFalse(self.public_verify.called)

    def test_caption_already_present_is_not_a_failure(self):
        service = FakeService(caption_error="Caption track already exists for language en")
        result = yp.publish(self.package, service=service, ledger_dir=self.dir, sleep=lambda s: None)
        self.assertFalse(result["dry_run"])
        self.assertIn("videos.update", service.names())

    def test_unknown_playlist_blocks_with_the_titles_it_saw(self):
        service = FakeService()
        with self.assertRaises(yp.PublishBlocked) as caught:
            yp.publish(dict(self.package, playlist="No Such Playlist"),
                       service=service, ledger_dir=self.dir, sleep=lambda s: None)
        self.assertEqual(caught.exception.reason, "playlist_not_found")
        self.assertIn("Alpha Explorer", caught.exception.detail)
        self.assertNotIn("videos.update", service.names())

    def test_daily_insert_bucket_is_respected(self):
        with open(os.path.join(self.dir, "api-budget.json"), "w") as stream:
            json.dump({"date": yp._pacific_today(), "units": 0,
                       "inserts": yp.DAILY_INSERTS_SAFE}, stream)
        with self.assertRaises(yp.PublishBlocked) as caught:
            yp.publish(self.package, service=FakeService(), ledger_dir=self.dir, sleep=lambda s: None)
        self.assertEqual(caught.exception.reason, "daily_insert_bucket_exhausted")
        self.assertFalse(self.insert.called)

    def test_daily_unit_pool_is_respected(self):
        with open(os.path.join(self.dir, "api-budget.json"), "w") as stream:
            json.dump({"date": yp._pacific_today(), "units": yp.DAILY_UNITS_SAFE - 100,
                       "inserts": 0}, stream)
        with self.assertRaises(yp.PublishBlocked) as caught:
            yp.publish(self.package, service=FakeService(), ledger_dir=self.dir, sleep=lambda s: None)
        self.assertIn(caught.exception.reason, ("daily_api_budget_exhausted", "daily_insert_bucket_exhausted"))
        self.assertEqual(caught.exception.reason, "daily_api_budget_exhausted")

    def test_missing_master_blocks_before_any_call(self):
        with self.assertRaises(yp.PublishBlocked) as caught:
            yp.publish(dict(self.package, path=os.path.join(self.dir, "nope.mp4")),
                       service=FakeService(), ledger_dir=self.dir)
        self.assertEqual(caught.exception.reason, "master_missing")
        self.assertFalse(self.insert.called)

    def test_dry_run_touches_nothing(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            result = yp.publish(self.package, dry_run=True, ledger_dir=self.dir)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["plan"]["insert_privacy"], "public")  # no scopes known
        self.assertTrue(result["scope_note"])
        self.assertFalse(self.insert.called)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "api-budget.json")))


class CaptionSidecarTests(unittest.TestCase):
    def test_ass_becomes_srt_without_override_tags(self):
        ass = "\n".join([
            "[Script Info]",
            "ScriptType: v4.00+",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
            "Dialogue: 0,0:00:00.10,0:00:02.50,Default,,0,0,0,,{\\an8\\fad(200,200)}Hello there",
            "Dialogue: 0,0:00:02.60,0:00:05.00,Default,,0,0,0,,Second line\\Ncontinues",
            "Dialogue: 0,0:00:05.10,0:00:06.00,Default,,0,0,0,,{\\i1}",
        ])
        srt = yp.ass_to_srt(ass)
        self.assertIn("1\n00:00:00,100 --> 00:00:02,500\nHello there", srt)
        self.assertIn("2\n00:00:02,600 --> 00:00:05,000\nSecond line\ncontinues", srt)
        self.assertNotIn("{\\", srt)
        self.assertNotIn("Dialogue", srt)
        self.assertEqual(srt.count("-->"), 2)  # the empty cue is dropped

    def test_no_ass_means_no_sidecar(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(yp.caption_sidecar(os.path.join(directory, "missing.ass"),
                                                 os.path.join(directory, "out.srt")))


class ThumbnailMimeTests(unittest.TestCase):
    def test_png_thumbnail_is_sent_as_png(self):
        from unittest import mock as _mock
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "thumb.png")
            with open(path, "wb") as stream:
                stream.write(b"\x89PNG\r\n")
            budget = yp.DailyBudget(directory)
            captured = {}

            def fake_media(p, mimetype=None, resumable=None):
                captured["mimetype"] = mimetype
                return object()

            with _mock.patch.object(yp, "MediaFileUpload", None, create=True):
                pass
            import googleapiclient.http as ghttp
            with _mock.patch.object(ghttp, "MediaFileUpload", fake_media):
                yp.set_thumbnail(FakeService(), "vid123", path, budget)
            self.assertEqual(captured["mimetype"], "image/png")


class DeleteTests(unittest.TestCase):
    def test_delete_is_recorded_and_costs_fifty_units(self):
        with tempfile.TemporaryDirectory() as directory:
            service = FakeService()
            budget = yp.DailyBudget(directory)
            self.assertEqual(yp.delete_video(service, "vid123", budget), "deleted")
            self.assertIn(("videos.delete", {"id": "vid123"}), service.calls)
            self.assertEqual(budget.data["units"], yp.COST_VIDEOS_DELETE)


class VerifyScriptGuardTests(unittest.TestCase):
    def test_refuses_a_title_that_could_look_like_real_content(self):
        import subprocess
        import sys
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        result = subprocess.run(
            [sys.executable, os.path.join(root, "scripts", "verify_api_publish.py"),
             "--master", "/tmp/x.mp4", "--ass", "/tmp/x.ass", "--thumbnail", "/tmp/x.jpg",
             "--playlist", "30s Fix", "--title", "A real episode title"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 2)
        self.assertIn("refusing", result.stderr)


class FailureLineTests(unittest.TestCase):
    def test_one_line_reasons(self):
        self.assertEqual(yp.one_line_failure(yp.PublishBlocked("processing_timeout", "600s")),
                         "processing_timeout (600s)")
        self.assertEqual(yp.one_line_failure(ValueError("boom")), "unexpected (ValueError: boom)")


if __name__ == "__main__":
    unittest.main()
