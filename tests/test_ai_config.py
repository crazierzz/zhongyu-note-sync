"""AI 配置：假名 →（provider, 模型, 思考强度）的解析、持久化与迁移。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python_note_sync import ai_provider as ap
from python_note_sync.client import CloudNotesError

V2 = {
    "format": "zhongyu-ai-providers",
    "version": 2,
    "default_alias": "快",
    "system_prompt": "系统",
    "providers": {"ds": {"base_url": "https://api.deepseek.com"}},
    "aliases": {
        "快": {"provider": "ds", "model": "deepseek-chat",
               "reasoning_effort": "none",
               "context_window_tokens": 32000, "max_output_tokens": 4096},
        "深": {"provider": "ds", "model": "deepseek-reasoner",
               "reasoning_effort": "high",
               "context_window_tokens": 32000, "max_output_tokens": 4096},
    },
}

V1 = {
    "format": "zhongyu-ai-providers",
    "version": 1,
    "default_model": "ds/deepseek-chat",
    "default_reasoning_effort": "low",
    "system_prompt": "系统",
    "aliases": {"旧别名": "ds/deepseek-chat"},
    "providers": {
        "ds": {
            "base_url": "https://api.deepseek.com",
            "models": {
                "deepseek-chat": {"supports_images": True,
                                  "context_window_tokens": 32000,
                                  "max_output_tokens": 4096},
                "deepseek-reasoner": {"supports_images": True,
                                      "reasoning_effort": "high",
                                      "context_window_tokens": 64000,
                                      "max_output_tokens": 8192},
            },
        }
    },
}


class RegistryTestBase(unittest.TestCase):
    payload: dict = V2

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "ai.json"
        self.path.write_text(json.dumps(self.payload, ensure_ascii=False), encoding="utf-8")
        self.registry = ap.AIProviderRegistry(self.path)


class ResolveTests(RegistryTestBase):
    def test_alias_resolves_to_provider_and_model(self) -> None:
        provider, model = self.registry.spec("快")
        self.assertEqual(provider.provider_id, "ds")
        self.assertEqual(provider.base_url, "https://api.deepseek.com")
        self.assertEqual(model.model_id, "deepseek-chat")
        self.assertEqual(model.reasoning_effort, "none")

    def test_effort_travels_with_alias(self) -> None:
        self.assertEqual(self.registry.spec("深")[1].reasoning_effort, "high")

    def test_unknown_alias_lists_candidates(self) -> None:
        with self.assertRaises(CloudNotesError) as caught:
            self.registry.spec("不存在")
        self.assertIn("快", str(caught.exception))

    def test_full_model_ref_is_rejected_with_hint(self) -> None:
        with self.assertRaises(CloudNotesError):
            self.registry.entry("ds/deepseek-chat")

    def test_empty_alias_is_rejected(self) -> None:
        with self.assertRaises(CloudNotesError):
            self.registry.entry("")

    def test_default_alias_comes_from_config(self) -> None:
        self.assertEqual(self.registry.default_alias, "快")


class MutationTests(RegistryTestBase):
    def test_variant_alias_reuses_provider_with_other_effort(self) -> None:
        # 同一 provider/模型，只换思考强度（不再有 copy 命令，直接用 set-alias 语义）
        entry = self.registry.add_alias(
            "快-深", provider_id="ds", model_id="deepseek-chat",
            reasoning_effort="high",
        )
        self.assertEqual(entry.provider_id, "ds")
        self.assertEqual(entry.model_id, "deepseek-chat")
        self.assertEqual(entry.reasoning_effort, "high")
        reloaded = ap.AIProviderRegistry(self.path)
        self.assertEqual(reloaded.spec("快-深")[1].reasoning_effort, "high")

    def test_variant_alias_can_switch_model(self) -> None:
        entry = self.registry.add_alias(
            "推理", provider_id="ds", model_id="deepseek-reasoner",
            reasoning_effort="medium",
        )
        self.assertEqual(entry.model_id, "deepseek-reasoner")
        self.assertEqual(entry.reasoning_effort, "medium")

    def test_add_alias_makes_default_when_first(self) -> None:
        empty = ai_provider_empty(self.path)
        entry = empty.add_alias("唯一", provider_id="ds", model_id="m")
        self.assertEqual(empty.default_alias, entry.alias)

    def test_set_default_persists(self) -> None:
        self.assertEqual(self.registry.set_default("深"), "深")
        self.assertEqual(ap.AIProviderRegistry(self.path).default_alias, "深")

    def test_remove_alias_reassigns_default(self) -> None:
        self.registry.remove_alias("快")
        self.assertEqual(self.registry.default_alias, "深")
        self.registry.remove_alias("深")
        self.assertEqual(self.registry.default_alias, "")

    def test_remove_last_alias_leaves_provider(self) -> None:
        self.registry.remove_alias("快")
        self.registry.remove_alias("深")
        self.assertIn("ds", self.registry.providers)
        self.assertEqual(self.registry.aliases, {})

    def test_add_provider_then_alias(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "ai.json"
        registry = ap.AIProviderRegistry(path)
        with patch.object(ap.secrets, "set", lambda *_a: None):
            registry.add_provider("p2", "https://api.example/v1", "key")
            entry = registry.add_alias("新", provider_id="p2", model_id="m1",
                                       reasoning_effort="low", make_default=True)
        self.assertEqual(registry.default_alias, "新")
        self.assertEqual(entry.describe(), "p2/m1（思考强度 low）")
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["version"], 2)
        self.assertNotIn("key", json.dumps(saved))

    def test_remove_provider_clears_aliases_and_key(self) -> None:
        with patch.object(ap.secrets, "delete", lambda *_a: None):
            self.registry.remove_provider("ds")
        self.assertEqual(self.registry.providers, {})
        self.assertEqual(self.registry.aliases, {})
        self.assertEqual(self.registry.default_alias, "")

    def test_add_alias_rejects_unknown_provider(self) -> None:
        with self.assertRaises(CloudNotesError):
            self.registry.add_alias("x", provider_id="nope", model_id="m")

    def test_alias_charset_is_validated(self) -> None:
        with self.assertRaises(CloudNotesError):
            self.registry.add_alias("a/b", provider_id="ds", model_id="m")


class MigrationTests(RegistryTestBase):
    payload = V1

    def test_v1_models_become_aliases(self) -> None:
        self.assertIn("deepseek-chat", self.registry.aliases)
        self.assertIn("deepseek-reasoner", self.registry.aliases)
        self.assertEqual(self.registry.spec("deepseek-reasoner")[1].reasoning_effort, "high")
        # 未单独设强度的模型继承 v1 的全局默认
        self.assertEqual(self.registry.spec("deepseek-chat")[1].reasoning_effort, "low")

    def test_v1_old_aliases_are_merged(self) -> None:
        self.assertIn("旧别名", self.registry.aliases)
        self.assertEqual(self.registry.spec("旧别名")[1].model_id, "deepseek-chat")

    def test_v1_default_model_maps_to_alias(self) -> None:
        self.assertEqual(self.registry.default_alias, "deepseek-chat")

    def test_migration_marks_needs_save(self) -> None:
        self.assertTrue(self.registry.needs_save)
        self.registry.set_default("deepseek-reasoner")
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["version"], 2)
        self.assertFalse(self.registry.needs_save)


class ValidationTests(unittest.TestCase):
    def _load(self, payload: dict) -> ap.AIProviderRegistry:
        temporary = tempfile.mkdtemp()
        path = Path(temporary) / "ai.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return ap.AIProviderRegistry(path)

    def test_bad_alias_charset(self) -> None:
        broken = json.loads(json.dumps(V2))
        broken["aliases"]["a/b"] = broken["aliases"].pop("快")
        with self.assertRaises(CloudNotesError):
            self._load(broken)

    def test_alias_with_unknown_provider(self) -> None:
        broken = json.loads(json.dumps(V2))
        broken["aliases"]["快"]["provider"] = "nope"
        with self.assertRaises(CloudNotesError):
            self._load(broken)

    def test_default_alias_must_exist(self) -> None:
        broken = json.loads(json.dumps(V2))
        broken["default_alias"] = "不存在"
        with self.assertRaises(CloudNotesError):
            self._load(broken)

    def test_unknown_version_rejected(self) -> None:
        broken = json.loads(json.dumps(V2))
        broken["version"] = 99
        with self.assertRaises(CloudNotesError):
            self._load(broken)

    def test_effort_value_validated(self) -> None:
        broken = json.loads(json.dumps(V2))
        broken["aliases"]["快"]["reasoning_effort"] = "extreme"
        with self.assertRaises(CloudNotesError):
            self._load(broken)


class RequestPayloadTests(unittest.TestCase):
    def _call(self, effort: str, message: dict):
        provider = ap.ProviderConfig("ds", "https://api.deepseek.com")
        model = ap.ModelConfig(model_id="m", reasoning_effort=effort,
                               context_window_tokens=8000, max_output_tokens=1024)
        captured: dict = {}

        class Response:
            status_code = 200

            def json(self):
                return {"choices": [{"message": message}]}

        def fake_post(url, json=None, **kwargs):  # noqa: A002
            captured["payload"] = json
            return Response()

        with patch.object(ap.secrets, "get", lambda *_a: "key"), \
                patch.object(ap.httpx, "post", fake_post):
            completion = ap.request_completion(
                provider, model, [{"role": "user", "content": "hi"}]
            )
        return captured, completion

    def test_effort_sent_when_not_none(self) -> None:
        captured, _ = self._call("high", {"content": "答"})
        self.assertEqual(captured["payload"]["reasoning_effort"], "high")

    def test_effort_omitted_when_none(self) -> None:
        captured, _ = self._call("none", {"content": "答"})
        self.assertNotIn("reasoning_effort", captured["payload"])

    def test_reasoning_content_captured(self) -> None:
        _captured, completion = self._call(
            "high", {"content": "答", "reasoning_content": "推理"}
        )
        self.assertEqual((completion.text, completion.reasoning), ("答", "推理"))

    def test_reasoning_dict_captured(self) -> None:
        _captured, completion = self._call(
            "low", {"content": "答", "reasoning": {"content": "另一种"}}
        )
        self.assertEqual(completion.reasoning, "另一种")

    def test_empty_reply_rejected(self) -> None:
        with self.assertRaises(CloudNotesError):
            self._call("none", {"content": ""})


class ListFormatTests(RegistryTestBase):
    def test_alias_rows_are_aligned(self) -> None:
        from python_note_sync.cli import _display_width, _format_provider_table

        with patch.object(ap.secrets, "get", lambda *_a: "k"):
            text = _format_provider_table(self.registry)
        rows = [line for line in text.splitlines()
                if line.startswith("  快") or line.startswith("  深")]
        # 每行里 provider/模型 与 思考强度 两列的起始显示位置必须一致
        model_starts = {_display_width(line[: line.index("ds/deepseek")]) for line in rows}
        effort_starts = {
            _display_width(line[: line.index("none" if "none" in line else "high")])
            for line in rows
        }
        self.assertEqual(len(model_starts), 1, "模型列未对齐")
        self.assertEqual(len(effort_starts), 1, "思考强度列未对齐")

    def test_default_and_key_markers(self) -> None:
        from python_note_sync.cli import _format_provider_table

        with patch.object(ap.secrets, "get", lambda *_a: "k"):
            text = _format_provider_table(self.registry)
        self.assertIn("← 当前", text)
        self.assertIn("密钥已配置", text)

    def test_missing_key_is_flagged(self) -> None:
        from python_note_sync.cli import _format_provider_table

        with patch.object(ap.secrets, "get", lambda *_a: None):
            text = _format_provider_table(self.registry)
        self.assertIn("缺少密钥", text)


def ai_provider_empty(path: Path) -> ap.AIProviderRegistry:
    """基于已有 provider 但清空假名的注册表（测试辅助）。"""
    payload = json.loads(json.dumps(V2))
    payload["aliases"] = {}
    payload["default_alias"] = ""
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return ap.AIProviderRegistry(path)




class AddProviderTests(unittest.TestCase):
    """add 只管 provider（地址 + 密钥），不再顺带建假名。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "ai.json"
        self.registry = ap.AIProviderRegistry(self.path)

    def _add(self, provider_id: str = "p", url: str = "https://api.example/v1",
             key: str = "key"):
        with patch.object(ap.secrets, "set", lambda *_a: None):
            return self.registry.add_provider(provider_id, url, key)

    def test_add_creates_provider_only(self) -> None:
        self.assertTrue(self._add())
        self.assertIn("p", self.registry.providers)
        self.assertEqual(self.registry.aliases, {}, "add 不应创建假名")
        self.assertEqual(self.registry.default_alias, "")

    def test_add_returns_false_when_updating(self) -> None:
        self._add()
        self.assertFalse(self._add(url="https://api2.example/v1"))
        self.assertEqual(
            self.registry.providers["p"].base_url, "https://api2.example/v1"
        )

    def test_empty_key_rejected(self) -> None:
        with self.assertRaises(CloudNotesError):
            self._add(key="   ")
        self.assertFalse(self.path.exists())

    def test_plaintext_base_url_rejected(self) -> None:
        with self.assertRaises(CloudNotesError):
            self._add(url="http://api.example/v1")
        self.assertFalse(self.path.exists())

    def test_bad_provider_id_rejected(self) -> None:
        with self.assertRaises(CloudNotesError):
            self._add(provider_id="bad id")
        self.assertFalse(self.path.exists())

    def test_key_not_written_into_config(self) -> None:
        self._add(key="super-secret")
        self.assertNotIn("super-secret", self.path.read_text(encoding="utf-8"))

    def test_alias_requires_existing_provider(self) -> None:
        with self.assertRaises(CloudNotesError):
            self.registry.add_alias("快", provider_id="missing", model_id="m1")

    def test_second_add_keeps_aliases(self) -> None:
        self._add()
        self.registry.add_alias("快", provider_id="p", model_id="m1", make_default=True)
        self._add(url="https://api2.example/v1")
        self.assertEqual(self.registry.default_alias, "快")
        self.assertIn("快", self.registry.aliases)


if __name__ == "__main__":
    unittest.main()


class ImageMessageTests(unittest.TestCase):
    """回归：图文消息的构造（曾因漏 import base64 在真实运行时报 NameError）。"""

    def test_image_content_becomes_data_url(self) -> None:
        import tempfile
        from pathlib import Path

        from PIL import Image

        from python_note_sync.ai_provider import _image_content

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "a.png"
        Image.new("RGB", (10, 10), "white").save(path)
        url, size = _image_content(path)
        self.assertTrue(url.startswith("data:image/png;base64,"))
        self.assertGreater(size, 0)

    def test_build_messages_attaches_image(self) -> None:
        import tempfile
        from pathlib import Path

        from PIL import Image

        from python_note_sync.ai_provider import _image_content  # noqa: F401
        from python_note_sync.ai_provider import ModelConfig, build_messages

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "a.png"
        Image.new("RGB", (10, 10), "white").save(path)
        messages = build_messages(
            "系统", [], "看图", path, ModelConfig(model_id="m")
        )
        self.assertIsInstance(messages[-1]["content"], list)
        self.assertEqual(messages[-1]["content"][0]["type"], "text")
        self.assertEqual(messages[-1]["content"][1]["type"], "image_url")

    def test_unsupported_image_format_rejected(self) -> None:
        import tempfile
        from pathlib import Path

        from python_note_sync.ai_provider import _image_content

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "a.bin"
        path.write_bytes(b"not an image")
        with self.assertRaises(CloudNotesError):
            _image_content(path)


class EmptyReplyDiagnosticsTests(unittest.TestCase):
    """空回复时必须给出可定位的信息（finish_reason / 字段 / 推理长度）。"""

    def _call(self, message: dict, finish: str | None = None):
        provider = ap.ProviderConfig("ds", "https://api.deepseek.com")
        model = ap.ModelConfig(model_id="m")

        class Response:
            status_code = 200

            def json(self):
                choice = {"message": message}
                if finish:
                    choice["finish_reason"] = finish
                return {"choices": [choice]}

        with patch.object(ap.secrets, "get", lambda *_a: "key"), \
                patch.object(ap.httpx, "post", lambda *_a, **_k: Response()):
            return ap.request_completion(provider, model, [{"role": "user", "content": "x"}])

    def test_empty_content_reports_finish_reason_and_fields(self) -> None:
        with self.assertRaises(CloudNotesError) as caught:
            self._call({"content": "", "reasoning_content": "想了很久"}, finish="length")
        text = str(caught.exception)
        self.assertIn("finish_reason=length", text)
        self.assertIn("reasoning_content", text)
        self.assertIn("推理已用尽输出上限", text)

    def test_reasoning_only_hint(self) -> None:
        with self.assertRaises(CloudNotesError) as caught:
            self._call({"content": "", "reasoning_content": "推理"}, finish="stop")
        self.assertIn("只有推理内容", str(caught.exception))

    def test_truncated_without_reasoning_hint(self) -> None:
        with self.assertRaises(CloudNotesError) as caught:
            self._call({"content": ""}, finish="length")
        self.assertIn("调大假名的 max_output_tokens", str(caught.exception))

    def test_unknown_shape_hint(self) -> None:
        with self.assertRaises(CloudNotesError) as caught:
            self._call({"role": "assistant"}, finish="stop")
        self.assertIn("content 字段", str(caught.exception))


class HistoricalImageTests(unittest.TestCase):
    """历史轮次的缓存图丢失时降级为纯文本，不让整轮对话失败。"""

    def test_missing_historical_image_falls_back_to_text(self) -> None:
        from python_note_sync.ai_provider import ModelConfig, build_messages

        history = [{
            "prompt_text": "旧问题",
            "reply_text": "旧回答",
            "image_path": "/nonexistent/never/here.png",
        }]
        messages = build_messages(
            "系统", history, "新问题", None, ModelConfig(model_id="m")
        )
        self.assertEqual(messages[1]["content"], "旧问题")
        self.assertIsInstance(messages[1]["content"], str)
        self.assertEqual(messages[-1]["content"], "新问题")

    def test_current_turn_image_still_required(self) -> None:
        from pathlib import Path

        from python_note_sync.ai_provider import ModelConfig, build_messages

        with self.assertRaises(CloudNotesError):
            build_messages(
                "系统", [], "看图", Path("/nonexistent/nowhere.png"),
                ModelConfig(model_id="m"),
            )


class OutputLimitTests(unittest.TestCase):
    """max_tokens 的默认与截断处理（思考模型的输出额度会被推理吃掉）。"""

    def _call(self, message: dict, finish: str | None = None, *, limit="default"):
        provider = ap.ProviderConfig("ds", "https://api.deepseek.com")
        if limit == "default":
            model = ap.ModelConfig(model_id="m")
        else:
            model = ap.ModelConfig(model_id="m", max_output_tokens=limit)
        captured: dict = {}

        class Response:
            status_code = 200

            def json(self):
                choice = {"message": message}
                if finish:
                    choice["finish_reason"] = finish
                return {"choices": [choice]}

        def fake_post(url, json=None, **kwargs):  # noqa: A002
            captured["payload"] = json
            return Response()

        with patch.object(ap.secrets, "get", lambda *_a: "key"), \
                patch.object(ap.httpx, "post", fake_post):
            completion = ap.request_completion(
                provider, model, [{"role": "user", "content": "x"}]
            )
        return captured, completion

    def test_max_tokens_omitted_by_default(self) -> None:
        captured, _ = self._call({"content": "答"}, "stop")
        self.assertNotIn("max_tokens", captured["payload"])

    def test_max_tokens_sent_when_explicit(self) -> None:
        captured, _ = self._call({"content": "答"}, "stop", limit=2048)
        self.assertEqual(captured["payload"]["max_tokens"], 2048)

    def test_zero_in_config_means_do_not_send(self) -> None:
        from python_note_sync.ai_provider import _optional_output_tokens

        self.assertIsNone(_optional_output_tokens(0, context=100000))
        self.assertIsNone(_optional_output_tokens(None, context=100000))
        self.assertEqual(_optional_output_tokens(4096, context=100000), 4096)

    def test_finish_reason_is_captured(self) -> None:
        _captured, completion = self._call({"content": "答"}, "length")
        self.assertEqual(completion.finish_reason, "length")

    def test_truncated_reply_becomes_error(self) -> None:
        from python_note_sync.ai_provider import Completion
        from python_note_sync.runner import truncated_reply_error

        completion = Completion(text="半截", reasoning="想" * 100, finish_reason="length")
        error = truncated_reply_error(
            completion, ap.ModelConfig(model_id="m", max_output_tokens=None),
            reply_chars=2,
        )
        self.assertIsNotNone(error)
        self.assertIn("截断", str(error))
        self.assertIn("reasoning_effort", str(error), "未设上限时应建议降思考强度")

    def test_truncated_error_mentions_explicit_limit(self) -> None:
        from python_note_sync.ai_provider import Completion
        from python_note_sync.runner import truncated_reply_error

        error = truncated_reply_error(
            Completion(text="半截", reasoning="", finish_reason="length"),
            ap.ModelConfig(model_id="m", max_output_tokens=4096),
            reply_chars=2,
        )
        self.assertIn("4096", str(error))

    def test_normal_finish_is_not_error(self) -> None:
        from python_note_sync.ai_provider import Completion
        from python_note_sync.runner import truncated_reply_error

        self.assertIsNone(
            truncated_reply_error(
                Completion(text="完整", finish_reason="stop"),
                ap.ModelConfig(model_id="m", max_output_tokens=None),
                reply_chars=2,
            )
        )

    def test_effort_max_is_allowed(self) -> None:
        self.assertIn("max", ap.REASONING_EFFORTS)
        self.assertEqual(ap.normalize_effort("max"), "max")
