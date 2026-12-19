"""急停开关：c/stop 笔记 → 切到停止挡位；以及标记文件的读写。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from python_note_sync import stop_switch
from python_note_sync.models import Note


def make_note(name: str, file_id: str = "fid", kind: int = 12) -> Note:
    return Note.from_api({"fileId": file_id, "fileName": name, "type": kind, "parentId": "c"})


class FakeClient:
    def __init__(self, children=None, fail: bool = False) -> None:
        self.children = children or []
        self.fail = fail

    def resolve_folder(self, path: str) -> str:
        if self.fail:
            raise RuntimeError("目录不存在")
        return "c-id"

    def list_children(self, parent_id: str = "0") -> list[Note]:
        return list(self.children)


class FindStopNoteTests(unittest.TestCase):
    def test_matches_ignoring_case_and_spaces(self) -> None:
        notes = [make_note("笔记"), make_note("  STOP  ", "x")]
        found = stop_switch.find_stop_note(notes)
        self.assertIsNotNone(found)
        self.assertEqual(found.file_id, "x")

    def test_no_match(self) -> None:
        self.assertIsNone(stop_switch.find_stop_note([make_note("stoper"), make_note("停")]))

    def test_custom_name(self) -> None:
        self.assertIsNotNone(
            stop_switch.find_stop_note([make_note("急停")], stop_name="急停")
        )


class FlagFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state.sqlite3"

    def test_flag_path_next_to_state(self) -> None:
        self.assertEqual(stop_switch.flag_path(self.state).name, "stop")
        self.assertEqual(stop_switch.flag_path(self.state).parent, self.state.parent)

    def test_write_read_clear(self) -> None:
        self.assertIsNone(stop_switch.read_flag(self.state))
        stop_switch.write_flag(self.state, note=make_note("stop", "abc"), where="c/stop")
        payload = stop_switch.read_flag(self.state)
        self.assertEqual(payload["noteId"], "abc")
        self.assertTrue(payload["triggeredAt"])
        self.assertTrue(stop_switch.clear_flag(self.state))
        self.assertIsNone(stop_switch.read_flag(self.state))
        self.assertFalse(stop_switch.clear_flag(self.state))

    def test_broken_flag_is_tolerated(self) -> None:
        stop_switch.flag_path(self.state).write_text("{not json", encoding="utf-8")
        payload = stop_switch.read_flag(self.state)
        self.assertIsInstance(payload, dict)


class PreflightTests(unittest.TestCase):
    """进程启动、联网之前的前置判断：有锁就一个请求都不发。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state.sqlite3"

    def test_no_flag_runs(self) -> None:
        action, message = stop_switch.preflight(self.state)
        self.assertEqual((action, message), ("run", ""))

    def test_flag_locks(self) -> None:
        stop_switch.write_flag(self.state, note=make_note("stop", "n1"), where="c/stop")
        action, message = stop_switch.preflight(self.state)
        self.assertEqual(action, "locked")
        self.assertIn("不发送任何请求", message)
        self.assertIn("--resume", message)
        self.assertIsNotNone(stop_switch.read_flag(self.state))

    def test_resume_clears_and_runs(self) -> None:
        stop_switch.write_flag(self.state, note=make_note("stop", "n1"), where="c/stop")
        action, message = stop_switch.preflight(self.state, resume=True)
        self.assertEqual(action, "run")
        self.assertIn("--resume", message)
        self.assertIsNone(stop_switch.read_flag(self.state))

    def test_ignore_bypasses(self) -> None:
        stop_switch.write_flag(self.state, note=make_note("stop", "n1"), where="c/stop")
        action, message = stop_switch.preflight(self.state, ignore=True)
        self.assertEqual((action, message), ("run", ""))


class DecideTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state.sqlite3"

    def test_clean_run(self) -> None:
        action, message = stop_switch.decide(FakeClient(), self.state)
        self.assertEqual(action, "run")
        self.assertEqual(message, "")
        self.assertIsNone(stop_switch.read_flag(self.state))

    def test_stop_note_triggers_and_flags(self) -> None:
        client = FakeClient([make_note("stop", "n1")])
        action, message = stop_switch.decide(client, self.state)
        self.assertEqual(action, "stopped")
        self.assertIn("停止挡位", message)
        self.assertIsNotNone(stop_switch.read_flag(self.state))

    def test_second_call_while_paused(self) -> None:
        client = FakeClient([make_note("stop", "n1")])
        stop_switch.decide(client, self.state)
        action, message = stop_switch.decide(client, self.state)
        self.assertEqual(action, "paused")
        self.assertIn("急停中", message)

    def test_note_removed_does_not_auto_resume(self) -> None:
        """锁存在时进程根本不会联网，所以云端删笔记不会自动解锁。"""
        stop_switch.decide(FakeClient([make_note("stop", "n1")]), self.state)
        action, message = stop_switch.decide(FakeClient([]), self.state)
        self.assertEqual(action, "run")
        self.assertEqual(message, "")
        self.assertIsNotNone(stop_switch.read_flag(self.state))

    def test_detect_failure_without_flag_does_not_block(self) -> None:
        action, message = stop_switch.decide(FakeClient(fail=True), self.state)
        self.assertEqual(action, "run")
        self.assertIn("跳过急停检查", message)

    def test_detect_failure_with_flag_stays_paused(self) -> None:
        stop_switch.decide(FakeClient([make_note("stop", "n1")]), self.state)
        action, message = stop_switch.decide(FakeClient(fail=True), self.state)
        self.assertEqual(action, "paused")
        self.assertIn("--resume", message)

    def test_custom_path_and_name(self) -> None:
        client = FakeClient([make_note("halt")])
        action, _ = stop_switch.decide(
            client, self.state, stop_path="d", stop_name="halt"
        )
        self.assertEqual(action, "stopped")
        payload = json.loads(stop_switch.flag_path(self.state).read_text(encoding="utf-8"))
        self.assertEqual(payload["where"], "d/halt")


if __name__ == "__main__":
    unittest.main()
