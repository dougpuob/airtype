"""Selectable ASR backend: whisper.cpp (default) or an OpenAI-format server such as oMLX + Qwen3-ASR."""
import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from app import main as webui
from app import whisper as whisper_module
from app.config_schema import normalize_app_settings, read_webui_settings
from app.whisper import WhisperCppTranscriber


class _Stub:
    """Local HTTP server that records requests and replies with a canned response."""

    def __init__(self, routes):
        # routes: {(method, path): (status, body_dict_or_callable)}
        self.routes = routes
        self.requests = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                stub.requests.append(
                    {"method": self.command, "path": self.path, "headers": dict(self.headers), "body": body}
                )
                status, payload = stub.routes.get((self.command, self.path), (404, {"error": "not found"}))
                if callable(payload):
                    payload = payload()
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = _serve
            do_POST = _serve

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def calls(self, path):
        return [item for item in self.requests if item["path"] == path]


def _write_wav(path: str) -> None:
    with wave.open(path, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(16000)
        wav_file.writeframes(b"\x00\x00" * 16000)


ASR_PATH = "/v1/audio/transcriptions"


class ConfigNormalisationTests(unittest.TestCase):
    def test_defaults_keep_whisper_cpp(self) -> None:
        settings = normalize_app_settings({})
        self.assertEqual(settings["whisper"]["backend"], "whisper-cpp")
        self.assertEqual(
            settings["asr_openai"],
            {
                "llm_server_name": "oMLX",
                "model": "Qwen3-ASR-1.7B-8bit",
                "prompt": "",
                "fallback_to_whisper": True,
            },
        )

    def test_unknown_backend_falls_back_to_default(self) -> None:
        self.assertEqual(normalize_app_settings({"whisper": {"backend": "bogus"}})["whisper"]["backend"], "whisper-cpp")
        self.assertEqual(normalize_app_settings({"whisper": {"backend": "openai-asr"}})["whisper"]["backend"], "openai-asr")
        self.assertEqual(normalize_app_settings({"whisper": {"backend": "openai_asr"}})["whisper"]["backend"], "openai-asr")

    def test_hyphen_and_underscore_keys_are_accepted(self) -> None:
        hyphen = normalize_app_settings(
            {"asr_openai": {"llm-server-name": "Other", "model": "m", "prompt": "p", "fallback_to_whisper": False}}
        )["asr_openai"]
        self.assertEqual(
            hyphen, {"llm_server_name": "Other", "model": "m", "prompt": "p", "fallback_to_whisper": False}
        )
        underscore = normalize_app_settings({"asr_openai": {"llm_server_name": "Other", "fallback_to_whisper": 0}})["asr_openai"]
        self.assertEqual(underscore["llm_server_name"], "Other")
        self.assertIs(underscore["fallback_to_whisper"], False)
        self.assertEqual(underscore["model"], "Qwen3-ASR-1.7B-8bit")

    def test_save_and_read_roundtrip_keeps_other_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"localapp": {"keep": 1}, "webui": {"whisper-server": {"language": "en"}}}, handle)
            incoming = {
                "whisper": {"language": "zh-tw", "backend": "openai-asr"},
                "asr_openai": {"llm_server_name": "oMLX", "model": "Qwen3-ASR-0.6B-8bit", "fallback_to_whisper": False},
            }
            with mock.patch.object(webui, "CONFIG_PATH", path):
                nested = webui._settings_request_to_nested(incoming)
                webui._write_backend_config_settings_json(nested)
            with open(path, encoding="utf-8") as handle:
                document = json.load(handle)
            self.assertEqual(document["localapp"], {"keep": 1})
            self.assertEqual(document["webui"]["whisper-server"]["backend"], "openai-asr")
            self.assertEqual(
                document["webui"]["asr-openai"],
                {
                    "llm-server-name": "oMLX",
                    "model": "Qwen3-ASR-0.6B-8bit",
                    "prompt": "",
                    "fallback_to_whisper": False,
                },
            )
            loaded = read_webui_settings(path)
            self.assertEqual(loaded["whisper"]["backend"], "openai-asr")
            self.assertEqual(loaded["asr_openai"]["model"], "Qwen3-ASR-0.6B-8bit")
            self.assertIs(loaded["asr_openai"]["fallback_to_whisper"], False)


class OpenAiAsrBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wav = os.path.join(self.tmp.name, "clip.wav")
        _write_wav(self.wav)
        self.whisper_model = os.path.join(self.tmp.name, "ggml-test.bin")
        open(self.whisper_model, "wb").close()
        self.stubs = []
        self.transcriber = WhisperCppTranscriber()

    def tearDown(self) -> None:
        for stub in self.stubs:
            stub.close()

    def _stub(self, routes):
        stub = _Stub(routes)
        self.stubs.append(stub)
        return stub

    def _configure(self, asr_stub=None, backend="openai-asr", **asr_overrides):
        servers = []
        if asr_stub is not None:
            servers = [{"name": "oMLX", "provider": "openai", "endpoint": asr_stub.url + "/", "api_key": "test-key"}]
        asr = {"llm_server_name": "oMLX", "model": "Qwen3-ASR-1.7B-8bit", "prompt": "", "fallback_to_whisper": True}
        asr.update(asr_overrides)
        settings = normalize_app_settings({"whisper": {"backend": backend}, "asr_openai": asr})
        patches = [
            mock.patch.object(whisper_module, "_read_backend_settings", return_value=settings),
            mock.patch.object(whisper_module, "_read_llm_servers", return_value=servers),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def _whisper_stub(self, text="whisper text"):
        return self._stub(
            {
                ("POST", "/inference"): (
                    200,
                    {
                        "text": text,
                        "transcription": [{"offsets": {"from": 0, "to": 1000}, "text": text}],
                    },
                )
            }
        )

    def _use_whisper_stub(self, whisper_stub):
        patch = mock.patch.object(
            self.transcriber, "_ensure_local_server", side_effect=lambda *args, **kwargs: whisper_stub.url
        )
        patch.start()
        self.addCleanup(patch.stop)

    def _run(self, language="zh-tw", **kwargs):
        return self.transcriber.transcribe(self.wav, model_path=self.whisper_model, language=language, **kwargs)

    def test_request_fields_headers_and_result_shape(self) -> None:
        asr = self._stub({("POST", ASR_PATH): (200, {"text": "第一行\n第二行"})})
        self._configure(asr, prompt="AirType, oMLX")
        whisper_stub = self._whisper_stub()
        self._use_whisper_stub(whisper_stub)

        result = self._run(language="zh-tw")

        self.assertEqual(len(asr.calls(ASR_PATH)), 1)
        request = asr.calls(ASR_PATH)[0]
        self.assertEqual(request["headers"]["Authorization"], "Bearer test-key")
        self.assertTrue(request["headers"]["Content-Type"].startswith("multipart/form-data; boundary="))
        body = request["body"]
        for expected in (
            b'name="model"\r\n\r\nQwen3-ASR-1.7B-8bit',
            b'name="response_format"\r\n\r\njson',
            b'name="language"\r\n\r\nzh',
            b'name="prompt"\r\n\r\nAirType, oMLX',
            b'name="file"; filename="input.wav"',
        ):
            self.assertIn(expected, body)
        self.assertEqual(whisper_stub.requests, [])
        self.assertEqual(result["text"], "第一行\n第二行")
        self.assertEqual(result["language"], "zh-tw")
        self.assertEqual([segment["text"] for segment in result["segments"]], ["第一行", "第二行"])
        self.assertTrue(all(segment["has_timestamps"] is False for segment in result["segments"]))
        self.assertAlmostEqual(result["duration"], 1.0, places=2)
        self.assertEqual(result["debug"]["backend"], "openai-asr")
        self.assertIsNone(result["debug"]["fallback"])
        self.assertEqual(result["debug"]["model"], "Qwen3-ASR-1.7B-8bit")
        self.assertNotIn("test-key", json.dumps(result["debug"]))
        self.assertIn("convert_wav", result["debug"]["timing_ms"])

    def test_language_and_prompt_are_optional(self) -> None:
        asr = self._stub({("POST", ASR_PATH): (200, {"text": "hello"})})
        self._configure(asr)
        self._run(language="auto")
        body = asr.calls(ASR_PATH)[0]["body"]
        self.assertNotIn(b'name="language"', body)
        self.assertNotIn(b'name="prompt"', body)
        self._run(language="en")
        self.assertIn(b'name="language"\r\n\r\nen', asr.calls(ASR_PATH)[1]["body"])

    def test_zh_tw_output_is_converted_to_traditional(self) -> None:
        asr = self._stub({("POST", ASR_PATH): (200, {"text": "这是简体中文的软件测试"})})
        self._configure(asr)
        result = self._run(language="zh-tw")
        self.assertEqual(result["segments"][0]["text"], result["text"])
        self.assertIn("這", result["text"])
        self.assertNotIn("这", result["text"])
        self.assertNotIn("软", result["text"])

    def test_zh_cn_output_is_simplified_and_other_languages_untouched(self) -> None:
        asr = self._stub({("POST", ASR_PATH): (200, {"text": "這是繁體中文"})})
        self._configure(asr)
        self.assertEqual(self._run(language="zh-cn")["text"], "这是繁体中文")
        self.assertEqual(self._run(language="en")["text"], "這是繁體中文")

    def test_segment_callback_receives_segments(self) -> None:
        asr = self._stub({("POST", ASR_PATH): (200, {"text": "a\nb"})})
        self._configure(asr)
        seen = []
        self._run(segment_callback=seen.append)
        self.assertEqual([segment["text"] for segment in seen], ["a", "b"])

    def test_http_error_falls_back_to_whisper_cpp(self) -> None:
        asr = self._stub({("POST", ASR_PATH): (500, {"error": "boom"})})
        self._configure(asr)
        whisper_stub = self._whisper_stub("來自 whisper")
        self._use_whisper_stub(whisper_stub)
        with mock.patch.object(whisper_module, "append_service_log") as log:
            result = self._run()
        self.assertEqual(result["text"], "來自 whisper")
        self.assertEqual(result["debug"]["fallback"], "whisper-cpp")
        self.assertEqual(result["debug"]["backend"], "whisper-cpp")
        self.assertEqual(result["debug"]["requested_backend"], "openai-asr")
        self.assertIn("HTTP 500", result["debug"]["fallback_reason"])
        self.assertTrue(result["segments"][0]["has_timestamps"])
        self.assertEqual(len(whisper_stub.calls("/inference")), 1)
        messages = [call.args[1] for call in log.call_args_list]
        self.assertTrue(any("openai-asr failed" in message and "falling back to whisper.cpp" in message for message in messages))
        self.assertFalse(any("test-key" in message for message in messages))

    def test_empty_text_falls_back_to_whisper_cpp(self) -> None:
        asr = self._stub({("POST", ASR_PATH): (200, {"text": "   "})})
        self._configure(asr)
        whisper_stub = self._whisper_stub("whisper text")
        self._use_whisper_stub(whisper_stub)
        result = self._run()
        self.assertEqual(result["text"], "whisper text")
        self.assertEqual(result["debug"]["fallback"], "whisper-cpp")
        self.assertIn("empty text", result["debug"]["fallback_reason"])

    def test_unreachable_server_falls_back(self) -> None:
        asr = self._stub({})
        self._configure(asr)
        asr.close()
        self.stubs.remove(asr)
        whisper_stub = self._whisper_stub("still works")
        self._use_whisper_stub(whisper_stub)
        result = self._run()
        self.assertEqual(result["text"], "still works")
        self.assertEqual(result["debug"]["fallback"], "whisper-cpp")

    def test_missing_llm_server_falls_back(self) -> None:
        self._configure(None)
        whisper_stub = self._whisper_stub("still works")
        self._use_whisper_stub(whisper_stub)
        result = self._run()
        self.assertEqual(result["text"], "still works")
        self.assertIn("not found", result["debug"]["fallback_reason"])

    def test_fallback_disabled_raises_and_skips_whisper(self) -> None:
        asr = self._stub({("POST", ASR_PATH): (200, {"text": ""})})
        self._configure(asr, fallback_to_whisper=False)
        whisper_stub = self._whisper_stub()
        self._use_whisper_stub(whisper_stub)
        with self.assertRaisesRegex(RuntimeError, "empty text"):
            self._run()
        self.assertEqual(whisper_stub.requests, [])

        asr.routes[("POST", ASR_PATH)] = (503, {"error": "down"})
        with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
            self._run()
        self.assertEqual(whisper_stub.requests, [])

    def test_cancel_during_request_does_not_fall_back(self) -> None:
        def slow():
            time.sleep(2)
            return {"text": "late"}

        asr = self._stub({("POST", ASR_PATH): (200, slow)})
        self._configure(asr)
        whisper_stub = self._whisper_stub()
        self._use_whisper_stub(whisper_stub)
        cancel = threading.Event()
        threading.Timer(0.4, cancel.set).start()
        started = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            self._run(cancel_event=cancel)
        self.assertLess(time.monotonic() - started, 1.8)
        self.assertEqual(whisper_stub.requests, [])

    def test_progress_callback_is_called(self) -> None:
        asr = self._stub({("POST", ASR_PATH): (200, {"text": "ok"})})
        self._configure(asr)
        events = []
        self._run(progress_callback=lambda percent, message: events.append((percent, message)))
        self.assertEqual(events[0][0], 5)
        self.assertTrue(any("Qwen3-ASR" in message for _, message in events))
        self.assertEqual(events[-1][0], 92)

    def test_whisper_cpp_backend_never_calls_openai(self) -> None:
        asr = self._stub({("POST", ASR_PATH): (200, {"text": "should not be used"})})
        self._configure(asr, backend="whisper-cpp")
        whisper_stub = self._whisper_stub("plain whisper")
        self._use_whisper_stub(whisper_stub)
        result = self._run()
        self.assertEqual(result["text"], "plain whisper")
        self.assertEqual(asr.requests, [])
        self.assertNotEqual(result["debug"].get("fallback"), "whisper-cpp")
        self.assertNotIn("backend", result["debug"])

    def test_whisper_cpp_backend_still_requires_the_model(self) -> None:
        self._configure(None, backend="whisper-cpp")
        with self.assertRaises(whisper_module.WhisperCppNotConfigured):
            self.transcriber.transcribe(self.wav, model_path=os.path.join(self.tmp.name, "missing.bin"))


class AsrOpenAiTestEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = _Stub({("GET", "/v1/models"): (200, {"data": [{"id": "Qwen3-ASR-1.7B-8bit"}, {"id": "other"}]})})
        self.addCleanup(self.stub.close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = os.path.join(self.tmp.name, "config.json")
        with open(self.config, "w", encoding="utf-8") as handle:
            json.dump(
                {"webui": {"llm-server": [{"name": "oMLX", "provider": "openai", "endpoint": self.stub.url, "api_key": "saved-key"}]}},
                handle,
            )
        patch = mock.patch.object(webui, "CONFIG_PATH", self.config)
        patch.start()
        self.addCleanup(patch.stop)

    def _call(self, settings):
        return asyncio.run(webui.test_asr_openai(webui.AppSettingsRequest(settings=settings)))

    def test_model_listed(self) -> None:
        result = self._call({"asr_openai": {"llm_server_name": "oMLX", "model": "Qwen3-ASR-1.7B-8bit"}})
        self.assertTrue(result["ok"])
        self.assertTrue(result["model_listed"])
        self.assertEqual(result["models_count"], 2)
        self.assertEqual(self.stub.requests[0]["headers"]["Authorization"], "Bearer saved-key")
        self.assertNotIn("saved-key", json.dumps(result))

    def test_model_not_listed(self) -> None:
        result = self._call({"asr_openai": {"llm_server_name": "oMLX", "model": "nope"}})
        self.assertFalse(result["ok"])
        self.assertTrue(result["reachable"])
        self.assertIn("not listed", result["error"])

    def test_unsaved_route_edits_are_used_and_key_kept(self) -> None:
        routes = [{"name": "oMLX", "type": "openai-compat", "endpoint": self.stub.url + "/", "api_key": ""}]
        result = self._call({"asr_openai": {"llm_server_name": "oMLX"}, "ai_routes": routes})
        self.assertTrue(result["ok"])
        self.assertEqual(self.stub.requests[0]["headers"]["Authorization"], "Bearer saved-key")

    def test_unknown_server_and_unreachable_server(self) -> None:
        missing = self._call({"asr_openai": {"llm_server_name": "ghost"}})
        self.assertFalse(missing["ok"])
        self.assertIn("ghost", missing["error"])
        self.stub.close()
        down = self._call({"asr_openai": {"llm_server_name": "oMLX"}})
        self.assertFalse(down["ok"])
        self.assertTrue(down["error"])



class AsrBadgeStatusTests(unittest.TestCase):
    """GET /api/whisper-server/status shows the openai-asr (oMLX) server when that backend is selected."""

    MODELS = {"data": [{"id": "Qwen3-ASR-1.7B-8bit"}, {"id": "other"}]}

    def setUp(self) -> None:
        self.stubs = []
        webui._openai_asr_status_cache.update({"key": None, "at": 0.0, "result": None})

    def tearDown(self) -> None:
        for stub in self.stubs:
            stub.close()
        webui._openai_asr_status_cache.update({"key": None, "at": 0.0, "result": None})

    def _stub(self, routes):
        stub = _Stub(routes)
        self.stubs.append(stub)
        return stub

    def _configure(self, endpoint, backend="openai-asr", model="Qwen3-ASR-1.7B-8bit"):
        servers = [{"name": "oMLX", "provider": "openai", "endpoint": endpoint, "api_key": "test-key"}] if endpoint else []
        settings = normalize_app_settings(
            {"whisper": {"backend": backend}, "asr_openai": {"llm_server_name": "oMLX", "model": model}}
        )
        for target, name, value in (
            (whisper_module, "_read_backend_settings", settings),
            (whisper_module, "_read_llm_servers", servers),
        ):
            patch = mock.patch.object(target, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def _status(self):
        return asyncio.run(webui.whisper_server_status())

    def test_model_listed_is_running(self) -> None:
        stub = self._stub({("GET", "/v1/models"): (200, self.MODELS)})
        self._configure(stub.url + "/")
        result = self._status()
        self.assertTrue(result["running"])
        self.assertEqual(result["mode"], "openai-asr")
        self.assertTrue(result["endpoint"].startswith(stub.url))
        self.assertEqual(stub.requests[0]["headers"]["Authorization"], "Bearer test-key")
        self.assertNotIn("test-key", json.dumps(result))

    def test_model_not_listed_is_offline(self) -> None:
        stub = self._stub({("GET", "/v1/models"): (200, {"data": [{"id": "other"}]})})
        self._configure(stub.url + "/")
        result = self._status()
        self.assertFalse(result["running"])
        self.assertEqual(result["endpoint"], "")

    def test_unreachable_server_is_offline(self) -> None:
        stub = self._stub({})
        url = stub.url
        stub.close()
        self.stubs.remove(stub)
        self._configure(url + "/")
        result = self._status()
        self.assertFalse(result["running"])
        self.assertEqual(result["mode"], "openai-asr")

    def test_result_is_cached_for_a_few_seconds(self) -> None:
        stub = self._stub({("GET", "/v1/models"): (200, self.MODELS)})
        self._configure(stub.url + "/")
        self._status()
        self._status()
        self.assertEqual(len(stub.calls("/v1/models")), 1)
        webui._openai_asr_status_cache["at"] -= webui.OPENAI_ASR_STATUS_TTL_SECONDS + 1
        self._status()
        self.assertEqual(len(stub.calls("/v1/models")), 2)

    def test_whisper_backend_keeps_managed_server_status(self) -> None:
        self._configure("", backend="whisper-cpp")
        with mock.patch.object(webui.transcriber, "status", return_value={"running": False, "endpoint": ""}) as status:
            result = self._status()
        status.assert_called_once()
        self.assertEqual(result, {"ok": True, "running": False, "endpoint": ""})


if __name__ == "__main__":
    unittest.main()
