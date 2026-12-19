"""投递一页：一律用新 fileId 重建，撞主键就再换一个。"""

from __future__ import annotations

import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from python_note_sync import runner, transport
from python_note_sync.state import SyncState


class UploadBundleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = SyncState(Path(self.tmp.name) / "state.sqlite3")
        self.addCleanup(self.state.close)
        self.state.create_session("acc", "src", "target")
        self.state.create_turn("acc", "src", 0, "深", "提示", None, "old-id", "名字")
        self.state.store_reply("acc", "src", 0, "回复")
        self.turn = self.state.unfinished_turns("acc", "src")[0]
        self.client = types.SimpleNamespace(
            access_token="", api_base="https://api", username="u", user_id="101"
        )
        self.messages: list[str] = []

    def deliver(self, *, file_id: str, upload) -> str:
        with patch.object(runner.page_builder, "upload_pages", upload):
            return runner._upload_bundle(
                self.client,
                self.state,
                self.turn,
                [],
                note_name="名字",
                target_id="target",
                file_id=file_id,
                emit=self.messages.append,
            )

    @staticmethod
    def recorder(calls, fail_first: bool = False):
        def upload(_adapter, *, user_id, file_id, pages, note_name, parent_id, progress):
            calls.append(file_id)
            if fail_first and len(calls) == 1:
                raise transport.ZhongYuError(
                    '保存笔记失败：{"code":9999,"msg":"Duplicate entry '
                    "'demo-101-xxx' for key 'ezy_notes.PRIMARY'\"}"
                )
            return {"pageCount": 1}

        return upload

    def test_uses_given_file_id(self) -> None:
        calls: list[str] = []
        self.assertEqual(
            self.deliver(file_id="fresh-id", upload=self.recorder(calls)), "fresh-id"
        )
        self.assertEqual(calls, ["fresh-id"])

    def test_duplicate_switches_to_another_id_and_updates_state(self) -> None:
        calls: list[str] = []
        result = self.deliver(file_id="taken-id", upload=self.recorder(calls, fail_first=True))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], "taken-id")
        self.assertNotEqual(calls[1], "taken-id")
        self.assertEqual(result, calls[1])
        revised = self.state.unfinished_turns("acc", "src")[0]
        self.assertEqual(revised["output_file_id"], result)
        self.assertTrue(any("换新 id 重投" in message for message in self.messages))

    def test_other_errors_still_raise(self) -> None:
        def upload(_adapter, **_kwargs):
            raise transport.ZhongYuError("保存笔记失败：HTTP 500")

        with self.assertRaises(transport.ZhongYuError):
            self.deliver(file_id="any", upload=upload)


class RebuildOnDeliverTests(unittest.TestCase):
    """续做时 always 换新 id：不管云端那条笔记是 live 还是 recycled。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = SyncState(Path(self.tmp.name) / "state.sqlite3")
        self.addCleanup(self.state.close)
        self.state.create_session("acc", "src", "target")
        self.state.create_turn("acc", "src", 0, "深", "提示", None, "old-id", "名字")
        self.state.store_reply("acc", "src", 0, "回复")

    def test_replace_output_file_id(self) -> None:
        self.state.replace_output_file_id("acc", "src", 0, "new-id")
        turns = self.state.unfinished_turns("acc", "src")
        self.assertEqual([turn["output_file_id"] for turn in turns], ["new-id"])

    def test_new_ids_differ(self) -> None:
        ids = {runner.generate_custom_file_id("h") for _ in range(20)}
        self.assertEqual(len(ids), 20)


if __name__ == "__main__":
    unittest.main()
