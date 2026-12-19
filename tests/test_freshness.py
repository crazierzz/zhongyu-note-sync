"""静默期：时间戳解析、最近活动时间、run_sync 延后行为。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from python_note_sync.clock import SERVICE_TZ
from python_note_sync.freshness import (
    is_still_settling,
    latest_note_activity,
    parse_server_time,
)
from python_note_sync.models import Note, NoteResource
from python_note_sync.runner import run_sync
from python_note_sync.state import SyncState


def _at(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=SERVICE_TZ)


def _note(update_time: str, raw: dict | None = None) -> Note:
    return Note("note-1", "作文", 12, "0", update_time, raw or {})


def _resource(index: int, *, create: str = "", update: str = "", **extra: object) -> NoteResource:
    raw: dict[str, object] = {"createTimeStamp": create, "updateTimeStamp": update, **extra}
    return NoteResource(index, 1, "https://example/x", raw)


class ParseServerTimeTests(unittest.TestCase):
    def test_naive_server_string_is_beijing_time(self) -> None:
        parsed = parse_server_time("2026-12-19 17:05:34")
        self.assertEqual(parsed, _at("2026-12-19 17:05:34"))
        self.assertEqual(parsed.tzinfo, SERVICE_TZ)

    def test_iso_and_zulu(self) -> None:
        self.assertEqual(
            parse_server_time("2026-12-19T09:05:34Z"),
            _at("2026-12-19 17:05:34"),
        )
        self.assertEqual(
            parse_server_time("2026-12-19T17:05:34+08:00"),
            _at("2026-12-19 17:05:34"),
        )

    def test_epoch_seconds_and_milliseconds(self) -> None:
        expected = _at("2026-12-19 17:05:34")
        self.assertEqual(parse_server_time(int(expected.timestamp())), expected)
        self.assertEqual(parse_server_time(int(expected.timestamp() * 1000)), expected)
        self.assertEqual(parse_server_time(str(int(expected.timestamp()))), expected)

    def test_empty_zero_and_invalid_are_none(self) -> None:
        for value in (None, "", "0", 0, "not-a-time", "2026-13-40 99:99:99", False):
            self.assertIsNone(parse_server_time(value), repr(value))


class LatestActivityTests(unittest.TestCase):
    def test_latest_of_note_and_resources(self) -> None:
        note = _note("2026-12-19 17:05:34", {"createTime": "2026-12-01 10:00:00"})
        resources = [
            _resource(0, create="2026-12-19 17:05:30", update="2026-12-19 17:05:32"),
            _resource(1, create="2026-12-18 09:00:00", update="2026-12-18 09:00:00"),
        ]
        latest, source = latest_note_activity(note, resources)
        self.assertEqual(latest, _at("2026-12-19 17:05:34"))
        self.assertIn("updateTime", source)

    def test_latest_resource_wins_and_expiration_is_ignored(self) -> None:
        note = _note("2026-12-19 17:05:30")
        resources = [
            _resource(
                2,
                create="2026-12-19 17:05:30",
                update="2026-12-19 17:05:35",
                expirationTimeStamp="2030-01-01 00:00:00",
            ),
        ]
        latest, source = latest_note_activity(note, resources)
        self.assertEqual(latest, _at("2026-12-19 17:05:35"))
        self.assertIn("updateTimeStamp", source)
        self.assertIn("第3页", source)

    def test_no_usable_timestamp(self) -> None:
        self.assertEqual(
            latest_note_activity(_note(""), [_resource(0)]),
            (None, ""),
        )


class StillSettlingTests(unittest.TestCase):
    def test_boundary_and_disable(self) -> None:
        now = _at("2026-12-19 17:07:00")
        latest = _at("2026-12-19 17:05:00")
        self.assertTrue(is_still_settling(latest, now, 121))
        self.assertFalse(is_still_settling(latest, now, 120))
        self.assertFalse(is_still_settling(latest, now, 0))
        self.assertFalse(is_still_settling(None, now, 120))
        future = _at("2026-12-19 17:08:00")
        self.assertTrue(is_still_settling(future, now, 120), "未来时间按刚修改处理")


class RunFreshnessGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = SyncState(Path(self.tmp.name) / "state.sqlite3")
        self.addCleanup(self.state.close)
        self.client = MagicMock()
        self.client.account_key = "acct"
        self.client.resolve_folder.side_effect = lambda path: f"id-{path}"
        self.client.list_children.return_value = [_note("2026-12-19 17:05:34")]
        self.client.get_resources.return_value = [
            _resource(0, create="2026-12-19 17:05:30", update="2026-12-19 17:05:32")
        ]
        self.now = _at("2026-12-19 17:06:00")
        self.registry = MagicMock()

    def _run(self, *, settle_seconds: int = 120, at: datetime | None = None):
        trace: list[str] = []
        with patch("python_note_sync.runner.service_now", return_value=at or self.now):
            result = run_sync(
                client=self.client,
                source_path="c/i",
                target_path="c/o",
                pattern=".*",
                registry=self.registry,
                state=self.state,
                max_pages=10,
                settle_seconds=settle_seconds,
                trace=trace.append,
            )
        return result, trace

    def test_fresh_first_seen_note_is_deferred_without_state_or_ai(self) -> None:
        with patch("python_note_sync.runner._prepare_new_turn") as prepare, \
                patch("python_note_sync.runner._complete_turn") as complete:
            result, trace = self._run()
        self.assertEqual(result, (0, 0))
        self.assertFalse(prepare.called)
        self.assertFalse(complete.called)
        self.assertIsNone(self.state.get_session("acct", "note-1"))
        self.assertEqual(self.state.known_page_indices("acct", "note-1"), set())
        self.assertTrue(any("静默期 120 秒未到" in line for line in trace))

    def test_existing_session_defers_only_new_pending_pages(self) -> None:
        self.state.create_session("acct", "note-1", "id-c/o")
        self.state.create_turn(
            "acct", "note-1", 0, "p/m", "x", None, "h" + "a" * 32, "n"
        )
        self.state.store_reply("acct", "note-1", 0, "答")
        self.state.mark_turn_complete("acct", "note-1", 0)
        self.client.get_resources.return_value = [
            _resource(0, create="2026-12-19 17:05:30", update="2026-12-19 17:05:32"),
            _resource(1, create="2026-12-19 17:05:33", update="2026-12-19 17:05:33"),
        ]
        with patch("python_note_sync.runner._prepare_new_turn") as prepare:
            result, trace = self._run()
        self.assertEqual(result, (0, 0))
        self.assertFalse(prepare.called)
        self.assertEqual(self.state.known_page_indices("acct", "note-1"), {0})
        self.assertTrue(any("延后 1 个待处理新页" in line for line in trace))

    def test_fresh_note_still_resumes_unfinished_turn(self) -> None:
        self.state.create_session("acct", "note-1", "id-c/o")
        self.state.create_turn(
            "acct", "note-1", 0, "p/m", "x", None, "h" + "a" * 32, "n"
        )
        self.client.get_resources.return_value = [
            _resource(0, create="2026-12-19 17:05:30", update="2026-12-19 17:05:32"),
            _resource(1, create="2026-12-19 17:05:33", update="2026-12-19 17:05:33"),
        ]
        with patch("python_note_sync.runner._complete_turn") as complete, \
                patch("python_note_sync.runner._prepare_new_turn") as prepare:
            result, trace = self._run()
        self.assertEqual(result, (1, 0))
        self.assertTrue(complete.called)
        self.assertFalse(prepare.called)
        self.assertTrue(any("延后 1 个待处理新页" in line for line in trace))

    def test_settle_zero_processes_fresh_new_page(self) -> None:
        fake_turn = {"page_index": 0, "status": "pending_ai"}
        with patch("python_note_sync.runner._prepare_new_turn", return_value=fake_turn) as prepare, \
                patch("python_note_sync.runner._complete_turn") as complete:
            result, _trace = self._run(settle_seconds=0)
        self.assertEqual(result, (1, 0))
        self.assertTrue(prepare.called)
        self.assertTrue(complete.called)

    def test_old_note_processes_normally(self) -> None:
        old = _at("2026-12-19 17:00:00")
        self.client.list_children.return_value = [_note("2026-12-19 17:00:00")]
        self.client.get_resources.return_value = [
            _resource(0, create="2026-12-19 16:59:00", update="2026-12-19 17:00:00")
        ]
        fake_turn = {"page_index": 0, "status": "pending_ai"}
        with patch("python_note_sync.runner._prepare_new_turn", return_value=fake_turn) as prepare, \
                patch("python_note_sync.runner._complete_turn"):
            result, _trace = self._run(at=old + timedelta(seconds=120))
        self.assertEqual(result, (1, 0))
        self.assertTrue(prepare.called)


if __name__ == "__main__":
    unittest.main()
