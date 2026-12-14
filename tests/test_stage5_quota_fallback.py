"""Stage 5 must publish when no Gemini model is available, and stop when the
review comes back malformed. Standing instruction, 21 Oct 2026."""
import sys, unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "long-videos"))
import multi_llm_pipeline as mlp

PLAN = {"title": "T", "hook": "H", "chapters": [
    {"title": "C", "scenes": [{"narration": "n", "visual_type": "stock"}]}]}


class Stage5QuotaFallbackTests(unittest.TestCase):
    def test_quota_out_skips_pass_and_keeps_plan(self):
        with patch.object(mlp, "_call_gemini_review",
                          side_effect=mlp.GeminiUnavailable("429 on every model")):
            out, model = mlp.stage5_final_review(PLAN)
        self.assertEqual(out, PLAN)
        self.assertTrue(model.startswith("gemini-skipped"))

    def test_malformed_review_still_blocks(self):
        with patch.object(mlp, "_call_gemini_review",
                          return_value=("not json at all", "gemini-x")):
            with self.assertRaises(RuntimeError):
                mlp.stage5_final_review(PLAN)

    def test_structure_change_still_blocks(self):
        bad = '{"chapters": [{"title": "C", "scenes": [{"narration": "n", "visual_type": "stock"}, {"narration": "m", "visual_type": "stock"}]}]}'
        with patch.object(mlp, "_call_gemini_review", return_value=(bad, "gemini-x")):
            with self.assertRaises(RuntimeError):
                mlp.stage5_final_review(PLAN)

    def test_all_models_429_raises_unavailable(self):
        import requests
        resp = requests.models.Response()
        resp.status_code = 429
        err = requests.exceptions.HTTPError("429 Too Many Requests", response=resp)
        with patch("requests.post", side_effect=err), \
             patch.dict("os.environ", {"GEMINI_API_KEY": "k"}):
            with self.assertRaises(mlp.GeminiUnavailable):
                mlp._call_gemini_review("prompt")

    def test_retired_models_removed(self):
        import free_models
        self.assertNotIn("gemini-2.5-flash", free_models.GEMINI_MODELS)
        self.assertNotIn("gemini-2.5-pro", free_models.GEMINI_MODELS)


class PublicMediaClassificationTests(unittest.TestCase):
    def test_bot_gate_is_inconclusive_not_a_failed_video(self):
        import subprocess
        from src.public_media_check import verify, PublicMediaUnverifiable
        from src.upload_ledger import UploadConflict
        err = subprocess.CalledProcessError(1, ["yt-dlp"], stderr=b"ERROR: Sign in to confirm you're not a bot")
        with patch("src.public_media_check.subprocess.run", side_effect=err):
            with self.assertRaises(PublicMediaUnverifiable) as e:
                verify("abc", "source.mp4")
        self.assertIsInstance(e.exception, UploadConflict)
        self.assertIn("blocked this IP", str(e.exception))


if __name__ == "__main__":
    unittest.main()
