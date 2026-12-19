"""基础模块回归：crypto / note_text / page_commands / db_tools / provider / client / state。

这些模块没有随本次格式重写而改动，测试保留为"防回归"，不追求覆盖所有分支。
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from python_note_sync import note_text, page_commands, page_geometry
from python_note_sync.ai_provider import build_messages, ModelConfig
from python_note_sync.client import (
    CloudNotesClient,
    CloudNotesError,
    _normalize_oss_resource_url,
    _require_https,
)
from python_note_sync.crypto import daily_key, decrypt_text, encrypt_text
from python_note_sync.db_tools import split_statements
from python_note_sync.state import SyncState

TEMPLATES = Path(__file__).resolve().parents[1] / "python_note_sync" / "templates"


class CryptoTests(unittest.TestCase):
    def test_roundtrip(self) -> None:
        text = '{"中文": 1, "nested": [true, null]}'
        self.assertEqual(decrypt_text(encrypt_text(text)), text)

    def test_key_changes_daily(self) -> None:
        keys = {daily_key(date(2026, 12, day)) for day in range(1, 8)}
        self.assertGreater(len(keys), 1)
        self.assertTrue(all(len(key) == 16 for key in keys))

    def test_ciphertext_is_base64(self) -> None:
        value = encrypt_text("abc")
        self.assertTrue(value.isascii())
        self.assertEqual(len(value) % 4, 0)


class PageCommandTests(unittest.TestCase):
    def test_plain_prompt(self) -> None:
        commands = page_commands.parse_page_commands("请解释这一页")
        self.assertEqual(commands.prompt, "请解释这一页")
        self.assertFalse(commands.include_image)
        self.assertIsNone(commands.model_ref)

    def test_image_and_model(self) -> None:
        commands = page_commands.parse_page_commands(
            "!model 带图\n!image\n看图说话"
        )
        self.assertTrue(commands.include_image)
        self.assertEqual(commands.model_ref, "带图")
        self.assertEqual(commands.prompt, "看图说话")

    def test_model_can_be_specified_on_any_page(self) -> None:
        # 不再有"锁定模型"：任意页都可以重新指定假名
        commands = page_commands.parse_page_commands("!model 深\n继续")
        self.assertEqual(commands.model_ref, "深")

    def test_duplicate_model_command_rejected(self) -> None:
        with self.assertRaises(CloudNotesError):
            page_commands.parse_page_commands("!model 快\n!model 深\nx")

    def test_model_needs_argument(self) -> None:
        with self.assertRaises(CloudNotesError):
            page_commands.parse_page_commands("!model\nx")

    def test_empty_prompt_is_allowed(self) -> None:
        # 空提示词合法（纯图片页会自动补默认提示词，见 test_page_input）
        commands = page_commands.parse_page_commands("!image\n")
        self.assertEqual(commands.prompt, "")
        self.assertTrue(commands.include_image)


class NoteTextTests(unittest.TestCase):
    def test_template_has_no_text_is_not_an_error(self) -> None:
        snapshot = (TEMPLATES / page_geometry.PAGE_SNAPSHOT).read_bytes()
        self.assertEqual(note_text.referenced_text_files(snapshot), ())
        extraction = note_text.extract_page_text_with_diagnostics(snapshot, {})
        # 没有文本框是正常状态：不报错，只标记诊断，交给 runner 决定自动看图
        self.assertIsNone(extraction.error)
        self.assertEqual(extraction.text.strip(), "")
        self.assertEqual([d["reason"] for d in extraction.diagnostics], ["no_text"])


class DbToolTests(unittest.TestCase):
    def test_split_statements(self) -> None:
        self.assertEqual(
            split_statements("SELECT 1; SELECT 2;"),
            ["SELECT 1;", "SELECT 2;"],
        )
        self.assertEqual(split_statements("  "), [])

    def test_split_keeps_inner_semicolon_in_string(self) -> None:
        statements = split_statements("SELECT ';' AS x; SELECT 2")
        self.assertEqual(len(statements), 2)


class ProviderTests(unittest.TestCase):
    def test_build_messages_includes_system_and_history(self) -> None:
        model = ModelConfig(
            model_id="m", context_window_tokens=8000, max_output_tokens=512,
        )
        history = [
            {"prompt_text": "旧问题", "reply_text": "旧回答"},
        ]
        messages = build_messages("你是助手", history, "新问题", None, model)
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("你是助手", messages[0]["content"])
        self.assertEqual([m["role"] for m in messages[1:]], ["user", "assistant", "user"])
        self.assertEqual(messages[-1]["content"], "新问题")

    def test_build_messages_trims_history_to_budget(self) -> None:
        model = ModelConfig(
            model_id="m", context_window_tokens=2000, max_output_tokens=512,
        )
        history = [
            {"prompt_text": "问" * 4000, "reply_text": "答" * 4000},
        ]
        messages = build_messages("系统", history, "现在", None, model)
        self.assertEqual(len(messages), 2, "超预算的历史应被丢弃")


class ClientGuardTests(unittest.TestCase):
    def test_require_https_rejects_plaintext(self) -> None:
        with self.assertRaises(CloudNotesError):
            _require_https("http://example.com/api")

    def test_require_https_accepts_tls(self) -> None:
        self.assertEqual(_require_https("https://example.com/api"), "https://example.com/api")

    def test_oss_url_upgrade(self) -> None:
        upgraded, changed = _normalize_oss_resource_url(
            "http://bucket.oss-cn-hangzhou.aliyuncs.com/a/b.bin"
        )
        self.assertTrue(upgraded.startswith("https://"))
        self.assertTrue(changed)

    def test_same_origin(self) -> None:
        self.assertTrue(
            CloudNotesClient._same_origin(  # noqa: SLF001
                "https://a.example/x", "https://a.example/y"
            )
        )
        self.assertFalse(
            CloudNotesClient._same_origin(  # noqa: SLF001
                "https://a.example/x", "https://b.example/y"
            )
        )


class StateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "state.sqlite3"
        self.state = SyncState(self.path)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.state.close)

    def test_session_and_turn_lifecycle(self) -> None:
        self.state.create_session("acct", "note", "folder")
        self.assertEqual(self.state.get_session("acct", "note")["target_folder_id"], "folder")
        turn = self.state.create_turn(
            "acct", "note", 0, "p/m", "提示词", None, "h" + "a" * 32, "回复-第1页"
        )
        self.assertEqual(turn["status"], "pending_ai")
        self.assertEqual(len(self.state.unfinished_turns("acct", "note")), 1)

        self.state.store_reply("acct", "note", 0, "回答")
        self.assertEqual(self.state.get_turn("acct", "note", 0)["status"], "pending_upload")

        self.state.mark_turn_complete("acct", "note", 0)
        self.assertEqual(self.state.get_turn("acct", "note", 0)["status"], "complete")
        self.assertEqual(self.state.unfinished_turns("acct", "note"), [])

    def test_known_page_indices(self) -> None:
        self.state.create_session("acct", "note", "folder")
        self.state.create_turn("acct", "note", 3, "p/m", "x", None, "h" + "b" * 32, "n")
        self.assertEqual(self.state.known_page_indices("acct", "note"), {3})

    def test_conversation_history_order(self) -> None:
        self.state.create_session("acct", "note", "folder")
        for index in (0, 1):
            self.state.create_turn(
                "acct", "note", index, "p/m", f"问{index}", None, "h" + "c" * 32, "n"
            )
            self.state.store_reply("acct", "note", index, f"答{index}")
            self.state.mark_turn_complete("acct", "note", index)
        history = self.state.conversation_history("acct", "note", "9999")
        self.assertEqual([item["prompt_text"] for item in history], ["问0", "问1"])

    def test_read_only_never_creates_file(self) -> None:
        missing = Path(self._tmp.name) / "absent.sqlite3"
        state = SyncState(missing, read_only=True)
        try:
            self.assertEqual(state.inspect_notes(), [])
        finally:
            state.close()
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()


class ReplyNameTests(unittest.TestCase):
    """回复笔记命名：只有重名时才追加源 id 前 6 位。"""

    @staticmethod
    def _note(file_id: str, name: str):
        from python_note_sync.models import Note

        return Note(file_id, name, 12, "0", "", {})

    def test_unique_name_has_no_suffix(self) -> None:
        from python_note_sync.runner import (
            _safe_note_name, duplicate_source_names, name_suffix_for,
        )

        notes = [self._note("aaaaaa1111", "作文"), self._note("bbbbbb2222", "实验")]
        duplicates = duplicate_source_names(notes)
        self.assertEqual(duplicates, set())
        self.assertEqual(
            _safe_note_name("作文", 0, name_suffix_for(notes[0], duplicates)),
            "作文-第1页",
        )

    def test_duplicate_names_get_id_suffix(self) -> None:
        from python_note_sync.runner import (
            _safe_note_name, duplicate_source_names, name_suffix_for,
        )

        a = self._note("aaaaaa1111", "作文")
        b = self._note("bbbbbb2222", "作文")
        c = self._note("cccccc3333", "实验")
        duplicates = duplicate_source_names([a, b, c])
        self.assertEqual(duplicates, {"作文"})
        self.assertEqual(_safe_note_name("作文", 2, name_suffix_for(a, duplicates)), "作文-aaaaaa-第3页")
        self.assertEqual(_safe_note_name("作文", 2, name_suffix_for(b, duplicates)), "作文-bbbbbb-第3页")
        self.assertEqual(_safe_note_name("实验", 0, name_suffix_for(c, duplicates)), "实验-第1页")

    def test_name_sanitises_and_truncates(self) -> None:
        from python_note_sync.runner import _safe_note_name

        name = _safe_note_name("a/b:c*" + "长" * 100, 0, "-abcdef")
        self.assertNotIn("/", name)
        self.assertTrue(name.endswith("-第1页"))
        self.assertLessEqual(len(name), 48 + len("-第1页"))

    def test_render_title_strips_page_suffix(self) -> None:
        from python_note_sync.runner import _reply_title

        self.assertEqual(_reply_title("化学sm-第1页"), "化学sm")
        self.assertEqual(_reply_title("作文-3f9a2c-第12页"), "作文-3f9a2c")
        self.assertEqual(_reply_title("没有后缀"), "没有后缀")
        self.assertEqual(_reply_title("-第1页"), "-第1页", "全是后缀时保留原样")


class StateCleanupTests(unittest.TestCase):
    """清空 / 按源 id / 按目标 id 删除状态（SQLite 无外键，必须两表一起删）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "state.sqlite3"
        self.state = SyncState(self.path)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.state.close)
        self._seed()

    def _seed(self) -> None:
        for source, target in (("note-a", "folder-x"), ("note-b", "folder-y")):
            self.state.create_session("acct", source, target)
            for index in range(2):
                self.state.create_turn(
                    "acct", source, index, "快", f"问{index}", None,
                    "h" + "a" * 32, f"{source}-第{index + 1}页",
                )

    def _counts(self) -> tuple[int, int]:
        pages = self.state.connection.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
        sessions = self.state.connection.execute(
            "SELECT COUNT(*) FROM sessions").fetchone()[0]
        return int(sessions), int(pages)

    def test_clear_all_removes_both_tables(self) -> None:
        result = self.state.clear_all()
        self.assertTrue(result["applied"])
        self.assertEqual((result["sessions"], result["pages"]), (2, 4))
        self.assertEqual(self._counts(), (0, 0))

    def test_clear_all_dry_run_keeps_data(self) -> None:
        result = self.state.clear_all(dry_run=True)
        self.assertFalse(result["applied"])
        self.assertEqual((result["sessions"], result["pages"]), (2, 4))
        self.assertEqual(self._counts(), (2, 4))

    def test_remove_source_matches_substring(self) -> None:
        result = self.state.remove_source("note-a")
        self.assertEqual((result["sessions"], result["pages"]), (1, 2))
        self.assertEqual(result["sources"], ["note-a"])
        sessions, pages = self._counts()
        self.assertEqual((sessions, pages), (1, 2), "只删匹配的那条源笔记")

    def test_remove_source_by_partial_id(self) -> None:
        result = self.state.remove_source("te-a")
        self.assertEqual(result["sources"], ["note-a"])

    def test_remove_source_unknown_is_noop(self) -> None:
        result = self.state.remove_source("不存在")
        self.assertEqual((result["sessions"], result["pages"]), (0, 0))
        self.assertEqual(self._counts(), (2, 4))

    def test_remove_target_removes_bound_sources(self) -> None:
        result = self.state.remove_target("folder-x")
        self.assertEqual((result["sessions"], result["pages"]), (1, 2))
        self.assertEqual(result["targets"], ["folder-x"])
        self.assertEqual(self._counts(), (1, 2))

    def test_remove_target_unknown_is_noop(self) -> None:
        result = self.state.remove_target("nope")
        self.assertEqual((result["sessions"], result["pages"]), (0, 0))
        self.assertEqual(self._counts(), (2, 4))

    def test_remove_dry_run_keeps_data(self) -> None:
        result = self.state.remove_source("note-b", dry_run=True)
        self.assertFalse(result["applied"])
        self.assertEqual((result["sessions"], result["pages"]), (1, 2))
        self.assertEqual(self._counts(), (2, 4))

    def test_empty_needle_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.state.remove_source("   ")

    def test_read_only_cannot_clear(self) -> None:
        readonly = SyncState(self.path, read_only=True)
        self.addCleanup(readonly.close)
        with self.assertRaises(RuntimeError):
            readonly.clear_all()


class TargetChangeTests(unittest.TestCase):
    """改了 --target 时的策略：无活可干就跳过，有活就报错（不静默重建会话）。"""

    def test_same_target_is_ok(self) -> None:
        from python_note_sync.runner import target_change_action

        self.assertEqual(
            target_change_action(bound_target="f1", requested_target="f1", has_work=True),
            "ok",
        )

    def test_changed_target_without_work_is_skipped(self) -> None:
        from python_note_sync.runner import target_change_action

        self.assertEqual(
            target_change_action(bound_target="f1", requested_target="f2", has_work=False),
            "skip",
        )

    def test_changed_target_with_work_conflicts(self) -> None:
        from python_note_sync.runner import target_change_action

        self.assertEqual(
            target_change_action(bound_target="f1", requested_target="f2", has_work=True),
            "conflict",
        )
