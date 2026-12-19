"""任务配置（task.json）与 run 的来源解析、--request-delay。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from python_note_sync import cli
from python_note_sync.client import CloudNotesError
from python_note_sync.task_config import (
    TaskConfig,
    clear_task,
    load_task,
    save_task,
    validate_task,
)


class TaskConfigFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "task.json"

    def test_roundtrip(self) -> None:
        config = TaskConfig(
            school="demo",
            username="demo",
            source="c/i",
            target="c/o",
            pattern="^作文.*",
            max_pages=5,
        )
        saved = save_task(config, self.path)
        self.assertEqual(saved, self.path)
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(payload["format"], "zhongyu-task")
        self.assertEqual(payload["version"], 1)
        self.assertEqual(load_task(self.path), config)

    def test_settle_default_and_roundtrip(self) -> None:
        config = TaskConfig("s", "u", "c/i", "c/o", settle_seconds=300)
        save_task(config, self.path)
        self.assertEqual(load_task(self.path), config)
        legacy = {
            "school": "s", "username": "u", "source": "c/i", "target": "c/o"
        }
        self.assertEqual(validate_task(legacy).settle_seconds, 120)

    def test_negative_settle_rejected(self) -> None:
        with self.assertRaises(CloudNotesError):
            validate_task(
                {
                    "school": "s", "username": "u", "source": "c/i", "target": "c/o",
                    "settle_seconds": -1,
                }
            )

    def test_missing_file_mentions_task_set(self) -> None:
        with self.assertRaises(CloudNotesError) as caught:
            load_task(self.path)
        self.assertIn("task set", str(caught.exception))

    def test_invalid_pattern_rejected(self) -> None:
        with self.assertRaises(CloudNotesError):
            validate_task(
                {"school": "s", "username": "u", "source": "c/i", "target": "c/o", "pattern": "("}
            )

    def test_missing_field_rejected(self) -> None:
        with self.assertRaises(CloudNotesError):
            validate_task({"school": "s", "username": "u", "source": "c/i"})

    def test_negative_pages_rejected(self) -> None:
        with self.assertRaises(CloudNotesError):
            validate_task(
                {"school": "s", "username": "u", "source": "c/i", "target": "c/o", "max_pages": -1}
            )

    def test_clear(self) -> None:
        save_task(TaskConfig("s", "u", "c/i", "c/o"), self.path)
        self.assertTrue(clear_task(self.path))
        self.assertFalse(clear_task(self.path))
        self.assertFalse(self.path.exists())


class TaskCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "task.json"

    def invoke(self, argv: list[str]) -> tuple[int | None, str, str]:
        output = io.StringIO()
        error = io.StringIO()
        with patch.object(cli.sys, "argv", ["zy-note-sync", *argv]), \
                redirect_stdout(output), redirect_stderr(error):
            try:
                cli.main()
            except SystemExit as exc:
                return exc.code, output.getvalue(), error.getvalue()
        return None, output.getvalue(), error.getvalue()

    def test_set_then_show(self) -> None:
        code, out, _ = self.invoke([
            "task", "set", "--config", str(self.path),
            "--school", "demo", "--username", "demo",
            "--source", "c/i", "--target", "c/o", "--pattern", ".*", "--max-pages", "8",
            "--settle-seconds", "300",
        ])
        self.assertIsNone(code)
        self.assertIn("任务配置已保存", out)
        config = load_task(self.path)
        self.assertEqual(config.max_pages, 8)
        self.assertEqual(config.settle_seconds, 300)

        code, out, _ = self.invoke(["task", "show", "--config", str(self.path), "--json"])
        self.assertIsNone(code)
        payload = json.loads(out)
        self.assertEqual(payload["source"], "c/i")
        self.assertEqual(payload["max_pages"], 8)
        self.assertEqual(payload["settle_seconds"], 300)

    def test_clear(self) -> None:
        save_task(TaskConfig("s", "u", "c/i", "c/o"), self.path)
        code, out, _ = self.invoke(["task", "clear", "--config", str(self.path)])
        self.assertIsNone(code)
        self.assertIn("已删除", out)
        self.assertFalse(self.path.exists())


class RunUsesTaskConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "task.json"
        save_task(
            TaskConfig("demo", "user", "c/源", "c/目标", "^笔记", max_pages=7), self.path
        )

    def invoke(self, argv: list[str]):
        client = MagicMock()
        client.api_base = "https://api.example"
        client.user_id = "101"
        client.__enter__.return_value = client
        client.__exit__.return_value = False
        output = io.StringIO()
        error = io.StringIO()
        with patch.object(cli, "CloudNotesClient", return_value=client) as client_cls, \
                patch.object(cli, "TokenStore"), \
                patch.object(cli, "SyncState") as state, \
                patch.object(cli, "AIProviderRegistry"), \
                patch.object(cli.secrets, "get", return_value="pw"), \
                patch.object(cli, "run_sync", MagicMock(return_value=(1, 0))) as runner, \
                patch.object(cli.sys, "argv", ["zy-note-sync", *argv]), \
                redirect_stdout(output), redirect_stderr(error):
            state.return_value = MagicMock()
            try:
                cli.main()
            except SystemExit as exc:
                return exc.code, output.getvalue(), error.getvalue(), runner, client_cls
        return None, output.getvalue(), error.getvalue(), runner, client_cls

    def test_run_without_args_reads_task(self) -> None:
        code, _out, _err, runner, client_cls = self.invoke([
            "run", "--task-config", str(self.path),
        ])
        self.assertIsNone(code)
        self.assertTrue(runner.called)
        kwargs = runner.call_args.kwargs
        self.assertEqual(kwargs["source_path"], "c/源")
        self.assertEqual(kwargs["target_path"], "c/目标")
        self.assertEqual(kwargs["pattern"], "^笔记")
        self.assertEqual(kwargs["max_pages"], 7)
        self.assertEqual(kwargs["settle_seconds"], 120)
        # 默认不延迟
        self.assertIsNone(client_cls.call_args.kwargs.get("request_delay"))

    def test_request_delay_flag_enables_spacing(self) -> None:
        code, _out, _err, runner, client_cls = self.invoke([
            "run", "--task-config", str(self.path), "--request-delay", "10",
        ])
        self.assertIsNone(code)
        self.assertEqual(client_cls.call_args.kwargs.get("request_delay"), (0.5, 10.0))

    def test_settle_seconds_flag_overrides_task(self) -> None:
        code, _out, _err, runner, _client = self.invoke([
            "run", "--task-config", str(self.path), "--settle-seconds", "30",
        ])
        self.assertIsNone(code)
        self.assertEqual(runner.call_args.kwargs["settle_seconds"], 30)

    def test_negative_settle_rejected_by_cli(self) -> None:
        code, _out, error, runner, _client = self.invoke([
            "run", "--task-config", str(self.path), "--settle-seconds", "-1",
        ])
        self.assertEqual(code, 2)
        self.assertIn("--settle-seconds", error)
        self.assertFalse(runner.called)

    def test_max_pages_flag_overrides_task(self) -> None:
        _code, _out, _err, runner, _client = self.invoke([
            "run", "--task-config", str(self.path), "--max-pages", "3",
        ])
        self.assertEqual(runner.call_args.kwargs["max_pages"], 3)

    def test_missing_task_config_reports_error(self) -> None:
        missing = Path(self.tmp.name) / "missing.json"
        code, _out, error, runner, _client = self.invoke(["run", "--task-config", str(missing)])
        self.assertEqual(code, 2)
        self.assertIn("task set", error)
        self.assertFalse(runner.called)

    def test_login_check_with_account_only(self) -> None:
        code, out, _err, runner, _client = self.invoke([
            "run", "--school", "demo", "--username", "demo", "--login-check",
        ])
        self.assertIsNone(code)
        self.assertFalse(runner.called)
        self.assertIn('"mode": "login-check"', out)

    def test_login_check_reads_task_for_account(self) -> None:
        code, out, _err, runner, _client = self.invoke([
            "run", "--task-config", str(self.path), "--login-check",
        ])
        self.assertIsNone(code)
        self.assertIn('"schoolCode": "demo"', out)


if __name__ == "__main__":
    unittest.main()
