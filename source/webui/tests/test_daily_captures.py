"""Today's capture list recognizes a normalized UID and records the decision."""

from datetime import date, datetime
import tempfile
import unittest
from unittest.mock import patch

from app import clip_requests
from app import daily_captures
from app.daily_captures import DuplicateCapture
from app.main import _submit_clip_url
from app.note_id import note_guid_for_source
from app.threads_watch import _queue_into


PAGE = "https://example.com/posts/already-saved"
PAGE_WITH_TRACKING = PAGE + "?utm_source=share"


class DailyCaptureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        daily_captures.configure(self.temporary.name)
        clip_requests.configure(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_tracking_query_is_the_same_uid(self) -> None:
        today = date(2026, 11, 19)
        guid = daily_captures.claim(PAGE, today=today)
        found = daily_captures.lookup(PAGE_WITH_TRACKING, today=today)
        assert found is not None
        self.assertEqual(found["guid"], guid)
        self.assertEqual(guid, note_guid_for_source(PAGE))

    def test_next_day_is_not_a_duplicate(self) -> None:
        daily_captures.claim(PAGE, today=date(2026, 11, 19))
        self.assertIsNone(daily_captures.lookup(PAGE, today=date(2026, 11, 20)))

    def test_api_default_records_cancelled_and_does_not_download(self) -> None:
        daily_captures.claim(PAGE, today=date.today())
        with patch("app.main.clip_executor") as executor:
            record = _submit_clip_url(PAGE_WITH_TRACKING)
        executor.submit.assert_not_called()
        self.assertEqual(record["status"], "duplicate_cancelled")
        self.assertEqual(record["message"], "Duplicate cancelled")
        self.assertEqual(record["duplicate"], "cancelled")
        self.assertEqual(record["guid"], note_guid_for_source(PAGE))
        self.assertIn(record["guid"], record["error"])
        stored = clip_requests.get(record["id"])
        assert stored is not None
        self.assertEqual(stored["status"], "duplicate_cancelled")

    def test_confirm_records_proceeded_and_starts_the_download(self) -> None:
        daily_captures.claim(PAGE, today=date.today())
        with patch("app.main.clip_executor") as executor:
            record = _submit_clip_url(PAGE, confirm_duplicate=True)
        executor.submit.assert_called_once()
        self.assertEqual(record["duplicate"], "proceeded")
        self.assertEqual(record["message"], "Duplicate continued")
        self.assertEqual(record["guid"], note_guid_for_source(PAGE))
        self.assertNotEqual(record["status"], "duplicate_cancelled")

    def test_claim_reports_the_existing_entry(self) -> None:
        daily_captures.claim(PAGE, today=date(2026, 11, 19), now=datetime(2026, 11, 19, 9, 0).astimezone())
        with self.assertRaises(DuplicateCapture) as ctx:
            daily_captures.claim(PAGE, today=date(2026, 11, 19))
        self.assertEqual(ctx.exception.guid, note_guid_for_source(PAGE))
        self.assertEqual(ctx.exception.existing["url"], PAGE)


THREADS_SHARE = "https://www.threads.com/share/BAVkEfbLMh"
RESOLVE_429 = RuntimeError("Could not resolve the Threads share URL: HTTP Error 429: ")


def _run_inline(function, *args):
    function(*args)


class ReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        daily_captures.configure(self.temporary.name)
        clip_requests.configure(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)

    def test_release_removes_only_that_uid_for_that_day(self) -> None:
        day = date(2026, 12, 9)
        daily_captures.claim(PAGE, today=day)
        daily_captures.claim("https://example.com/other", today=day)
        daily_captures.claim(PAGE, today=date(2026, 12, 10))
        self.assertTrue(daily_captures.release(PAGE_WITH_TRACKING, today=day))
        self.assertIsNone(daily_captures.lookup(PAGE, today=day))
        self.assertIsNotNone(daily_captures.lookup("https://example.com/other", today=day))
        self.assertIsNotNone(daily_captures.lookup(PAGE, today=date(2026, 12, 10)))
        self.assertFalse(daily_captures.release(PAGE, today=day))

    def test_released_uid_can_be_claimed_again_without_a_duplicate(self) -> None:
        day = date(2026, 12, 9)
        daily_captures.claim(PAGE, today=day)
        daily_captures.release(PAGE, today=day)
        daily_captures.claim(PAGE, today=day)


@patch("app.main.clip_executor")
class FailedCaptureTests(unittest.TestCase):
    """A capture that fails before saving anything must not block the retry."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        daily_captures.configure(self.temporary.name)
        clip_requests.configure(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)

    def test_failed_post_clip_releases_the_claim_and_the_retry_is_not_a_duplicate(self, executor) -> None:
        executor.submit.side_effect = _run_inline
        with patch("app.main.clip_pipeline.run_post", side_effect=RESOLVE_429):
            first = _submit_clip_url(THREADS_SHARE)
            self.assertEqual(clip_requests.get(first["id"])["status"], "failed")
            self.assertIsNone(daily_captures.lookup(THREADS_SHARE))
            retry = _submit_clip_url(THREADS_SHARE)
        self.assertNotEqual(retry["status"], "duplicate_cancelled")
        self.assertNotIn("duplicate", clip_requests.get(retry["id"]))

    def test_failed_article_clip_releases_the_claim(self, executor) -> None:
        executor.submit.side_effect = _run_inline
        with patch("app.main.clip_pipeline.run_article", side_effect=RuntimeError("boom")):
            record = _submit_clip_url(PAGE)
        self.assertEqual(clip_requests.get(record["id"])["status"], "failed")
        self.assertIsNone(daily_captures.lookup(PAGE))

    def test_successful_clip_keeps_its_claim(self, executor) -> None:
        executor.submit.side_effect = _run_inline
        with patch("app.main.clip_pipeline.run_post", return_value=None):
            _submit_clip_url(THREADS_SHARE)
        self.assertIsNotNone(daily_captures.lookup(THREADS_SHARE))

    def test_failed_confirmed_repeat_keeps_the_earlier_claim(self, executor) -> None:
        executor.submit.side_effect = _run_inline
        daily_captures.claim(THREADS_SHARE)
        with patch("app.main.clip_pipeline.run_post", side_effect=RESOLVE_429):
            record = _submit_clip_url(THREADS_SHARE, confirm_duplicate=True)
        stored = clip_requests.get(record["id"])
        self.assertEqual(stored["status"], "failed")
        self.assertEqual(stored["duplicate"], "proceeded")
        self.assertIsNotNone(daily_captures.lookup(THREADS_SHARE))

    def test_cancelled_duplicate_does_not_release_anything(self, executor) -> None:
        daily_captures.claim(THREADS_SHARE)
        record = _submit_clip_url(THREADS_SHARE)
        self.assertEqual(record["status"], "duplicate_cancelled")
        executor.submit.assert_not_called()
        self.assertIsNotNone(daily_captures.lookup(THREADS_SHARE))


class WatchDuplicateTests(unittest.TestCase):
    def test_cancelled_duplicate_is_not_a_queue_failure(self) -> None:
        entry = {"url": PAGE}
        failures: list[str] = []
        queued = _queue_into(
            entry,
            lambda url: {
                "id": "20261119-210000",
                "status": "duplicate_cancelled",
                "duplicate": "cancelled",
                "message": "Duplicate cancelled",
            },
            failures,
        )
        self.assertEqual(queued, 0)
        self.assertEqual(failures, [])
        self.assertEqual(entry["status"], "duplicate")
        self.assertEqual(entry["clip_request_id"], "20261119-210000")
        self.assertIn("Duplicate cancelled", entry["error"])
