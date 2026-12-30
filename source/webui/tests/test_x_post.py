"""Tests for the X (Twitter) post branch of the web-article pipeline."""

import copy
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from app import web_article

FIXTURE = Path(__file__).parent / "fixtures" / "x_note_tweet.json"
TWEET_ID = "2137916304212574469"


def load_fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def legacy_payload() -> dict:
    """A short post: no note_tweet, legacy full_text ends with the photo t.co link."""
    return {
        "tweetResult": {
            "result": {
                "__typename": "Tweet",
                "rest_id": "111",
                "core": {
                    "user_results": {
                        "result": {"legacy": {"name": "Alice &amp; Bob", "screen_name": "alice"}}
                    }
                },
                "legacy": {
                    "created_at": "Tue Dec 29 14:19:02 +0000 2026",
                    "full_text": "Look at this &lt;photo&gt; https://t.co/LINK1 https://t.co/MEDIA1",
                    "entities": {
                        "urls": [
                            {
                                "url": "https://t.co/LINK1",
                                "expanded_url": "https://example.com/page",
                                "display_url": "example.com/page",
                            }
                        ],
                        "media": [{"url": "https://t.co/MEDIA1"}],
                    },
                    "extended_entities": {
                        "media": [
                            {
                                "type": "photo",
                                "url": "https://t.co/MEDIA1",
                                "media_url_https": "https://pbs.twimg.com/media/one.jpg",
                            },
                            {
                                "type": "photo",
                                "url": "https://t.co/MEDIA1",
                                "media_url_https": "https://pbs.twimg.com/media/two.jpg",
                            },
                        ]
                    },
                },
            }
        }
    }


class XStatusIdTests(unittest.TestCase):
    def test_url_variants(self) -> None:
        cases = {
            "https://x.com/libhhv/status/2137916304212574469?Ow=LIgTImIgQK8er8xIVss&s=20": TWEET_ID,
            "https://x.com/libhhv/status/2137916304212574469": TWEET_ID,
            "https://www.x.com/libhhv/status/123": "123",
            "https://mobile.x.com/libhhv/status/123": "123",
            "http://twitter.com/libhhv/status/123": "123",
            "https://www.twitter.com/libhhv/status/123/": "123",
            "https://mobile.twitter.com/libhhv/status/123": "123",
            "https://x.com/i/status/123": "123",
            "https://twitter.com/i/web/status/123": "123",
            "https://x.com/libhhv/status/123/photo/1": "123",
            "https://x.com/libhhv/status/123/video/1?s=20": "123",
            "https://X.com/libhhv/status/123#frag": "123",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(web_article.x_status_id(url), expected)

    def test_non_status_urls_do_not_match(self) -> None:
        for url in (
            "https://x.com/libhhv",
            "https://x.com/home",
            "https://example.com/libhhv/status/123",
            "https://notx.com/libhhv/status/123",
            "https://x.com/libhhv/status/abc",
            "",
        ):
            with self.subTest(url=url):
                self.assertEqual(web_article.x_status_id(url), "")


class XMarkdownTests(unittest.TestCase):
    def test_note_tweet_long_text_author_date_and_video(self) -> None:
        markdown = web_article.x_post_markdown(load_fixture(), tweet_id=TWEET_ID)
        note = load_fixture()["tweetResult"]["result"]["note_tweet"]["note_tweet_results"]["result"]["text"]
        self.assertGreater(len(note), 2000)
        self.assertTrue(markdown.startswith("# 卧槽！！土豆姐"))
        self.assertIn("- Author: 急急国王 (@libhhv)", markdown)
        self.assertIn("- Posted: 2026-12-29 22:19 (UTC+8)", markdown)
        self.assertIn(f"- Post: https://x.com/libhhv/status/{TWEET_ID}", markdown)
        # Text from the end of the long note (absent from the truncated legacy full_text).
        self.assertIn("先把质量控制做好，再让 Agent 通宵替你干活！🔥", markdown)
        self.assertNotIn("t.co/", markdown)
        self.assertIn(
            "![Video thumbnail](https://pbs.twimg.com/amplify_video_thumb/2137916224462065664/img/jvBu7PxtpruEozZe.jpg)",
            markdown,
        )
        self.assertIn(f"[Video on X](https://x.com/libhhv/status/{TWEET_ID}/video/1)", markdown)
        self.assertEqual(web_article.extract_title(markdown), markdown.splitlines()[0][2:])

    def test_note_tweet_links_are_expanded(self) -> None:
        markdown = web_article.x_post_markdown(load_fixture(), tweet_id=TWEET_ID)
        self.assertIn("http://github.com/poteto/noodle", markdown)
        self.assertIn("http://x.com/0xCodez/status", markdown)
        self.assertEqual(markdown.count("http://github.com/poteto/brainma"), 2)
        images = web_article.extract_image_urls(markdown)
        self.assertEqual(len(images), 1)

    def test_legacy_full_text_photo_and_entities(self) -> None:
        markdown = web_article.x_post_markdown(legacy_payload(), tweet_id="111")
        self.assertIn("# Look at this <photo> https://example.com/page", markdown)
        self.assertIn("- Author: Alice & Bob (@alice)", markdown)
        self.assertIn("Look at this <photo> https://example.com/page\n", markdown + "\n")
        self.assertNotIn("t.co/", markdown)
        self.assertIn("![](https://pbs.twimg.com/media/one.jpg)", markdown)
        self.assertIn("![](https://pbs.twimg.com/media/two.jpg)", markdown)

    def test_visibility_wrapper_is_unwrapped(self) -> None:
        payload = load_fixture()
        inner = payload["tweetResult"]["result"]
        payload["tweetResult"]["result"] = {
            "__typename": "TweetWithVisibilityResults",
            "tweet": inner,
        }
        markdown = web_article.x_post_markdown(payload, tweet_id=TWEET_ID)
        self.assertIn("- Author: 急急国王 (@libhhv)", markdown)

    def test_quoted_post_is_included(self) -> None:
        payload = legacy_payload()
        quoted = copy.deepcopy(legacy_payload()["tweetResult"]["result"])
        quoted["legacy"]["full_text"] = "Quoted words https://t.co/LINK1"
        payload["tweetResult"]["result"]["quoted_status_result"] = {"result": quoted}
        markdown = web_article.x_post_markdown(payload, tweet_id="111")
        self.assertIn("> Quoted post from Alice & Bob (@alice):", markdown)
        self.assertIn("> Quoted words https://example.com/page", markdown)

    def test_unavailable_and_tombstone_raise_clear_errors(self) -> None:
        with self.assertRaises(web_article.XPostError) as ctx:
            web_article.x_post_markdown(
                {"tweetResult": {"result": {"__typename": "TweetUnavailable", "reason": "Protected"}}},
                tweet_id="5",
            )
        self.assertIn("could not be fetched via yt-dlp guest access", str(ctx.exception))
        self.assertIn("Protected", str(ctx.exception))
        with self.assertRaises(web_article.XPostError) as ctx:
            web_article.x_post_markdown(
                {"tweetResult": {"result": {"tombstone": {"text": {"text": "This Post is unavailable."}}}}},
                tweet_id="5",
            )
        self.assertIn("This Post is unavailable.", str(ctx.exception))
        with self.assertRaises(web_article.XPostError):
            web_article.x_post_markdown({"tweetResult": {}}, tweet_id="5")


class XFetchTests(unittest.TestCase):
    def test_fetch_markdown_uses_x_branch_not_html(self) -> None:
        with patch.object(web_article, "_fetch_x_tweet_json", return_value=load_fixture()) as fetch, patch.object(
            web_article, "fetch_html", side_effect=AssertionError("HTML fetch must not run")
        ):
            markdown = web_article.fetch_markdown(
                f"https://x.com/libhhv/status/{TWEET_ID}?Ow=LIgTImIgQK8er8xIVss&s=20"
            )
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0], TWEET_ID)
        self.assertIn("- Author: 急急国王 (@libhhv)", markdown)

    def test_ytdlp_failure_is_reported_clearly(self) -> None:
        class BoomIE:
            _GRAPHQL_ENDPOINT = "x/TweetResultByRestId"

            def __init__(self, ydl):
                pass

            def _call_graphql_api(self, endpoint, tweet_id):
                raise RuntimeError("HTTP Error 429: Too Many Requests")

        import yt_dlp.extractor.twitter as twitter_module

        with patch.object(twitter_module, "TwitterIE", BoomIE):
            with self.assertRaises(web_article.XPostError) as ctx:
                web_article.fetch_markdown("https://twitter.com/libhhv/status/123")
        message = str(ctx.exception)
        self.assertIn("The X post 123 could not be fetched via yt-dlp guest access", message)
        self.assertIn("429", message)
        self.assertNotIn("JavaScript app shell", message)


if __name__ == "__main__":
    unittest.main()
