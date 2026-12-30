import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import main as webui


QWEN_PROFILE = {
    "name": "oMLX",
    "provider": "openai",
    "endpoint": "http://127.0.0.1:8005",
    "models": ["qwen"],
    "selected_model": "qwen",
    "temperature": 1.0,
    "top_p": 0.95,
    "top_k": 20,
    "min_p": 0.0,
    "presence_penalty": 1.5,
    "repetition_penalty": 1.0,
    "disable_thinking": True,
}


class ProfileSamplingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_config(self, profile: dict, steps: dict | None = None) -> None:
        webui_config = {
            "llm-server": [profile],
            "default-llm-server-name": profile["name"],
            "capture-post": {"thinking_steps": ["polish", "title", "tags"]},
        }
        if steps is not None:
            webui_config["ai-steps"] = steps
            webui_config["ai-route"] = []
        self.path.write_text(json.dumps({"webui": webui_config}), encoding="utf-8")

    def send(self, step: str = "title") -> dict:
        captured: dict = {}

        def fake_http(method, url, body, api_key=None):
            captured["url"] = url
            captured["body"] = body
            return {"choices": [{"message": {"content": "ok"}}]}

        with mock.patch.object(webui, "CONFIG_PATH", self.path), mock.patch.object(
            webui, "_http_json", side_effect=fake_http
        ), mock.patch.object(webui, "_record_llm_usage"):
            webui._clip_chat("system", "prompt", step)
        return captured

    def test_profile_sampling_is_sent_with_thinking(self) -> None:
        self.write_config(QWEN_PROFILE)
        captured = self.send("title")
        body = captured["body"]
        self.assertTrue(captured["url"].endswith("/v1/chat/completions"))
        self.assertEqual(body["temperature"], 1.0)
        self.assertEqual(body["top_p"], 0.95)
        self.assertEqual(body["top_k"], 20)
        self.assertEqual(body["min_p"], 0.0)
        self.assertEqual(body["presence_penalty"], 1.5)
        self.assertEqual(body["repetition_penalty"], 1.0)
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": True})
        self.assertNotIn("max_tokens", body)

    def test_profile_without_sampling_keeps_old_body(self) -> None:
        profile = {k: v for k, v in QWEN_PROFILE.items() if k not in webui._SAMPLING_FIELDS}
        self.write_config(profile)
        body = self.send("polish")["body"]
        for field in webui._SAMPLING_FIELDS:
            self.assertNotIn(field, body)

    def test_zero_min_p_is_kept(self) -> None:
        self.assertEqual(webui._profile_sampling({"min_p": 0, "top_k": "20"}), {"min_p": 0.0, "top_k": 20})

    def test_invalid_values_are_skipped(self) -> None:
        self.assertEqual(webui._profile_sampling({"top_p": "abc", "presence_penalty": None}), {})

    def test_explicit_request_value_wins(self) -> None:
        self.write_config(QWEN_PROFILE)
        request = webui.LocalChatRequest(model="qwen", prompt="p", provider="openai", top_p=0.5)
        with mock.patch.object(webui, "CONFIG_PATH", self.path):
            updated = webui._request_with_profile_sampling(request, {"type": "openai-compat", "name": ""})
        self.assertEqual(updated.top_p, 0.5)
        self.assertEqual(updated.presence_penalty, 1.5)

    def test_normalize_keeps_sampling_fields(self) -> None:
        from app.config_schema import normalize_app_settings

        llm = normalize_app_settings({"llm": QWEN_PROFILE})["llm"]
        self.assertEqual(llm["presence_penalty"], 1.5)
        self.assertEqual(llm["top_k"], 20)


if __name__ == "__main__":
    unittest.main()
