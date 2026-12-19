"""CLI run 分支的冒烟测试：参数校验、registry 传递、login-check 早退。"""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

from python_note_sync import cli


def _run_args(*extra: str) -> list[str]:
    return [
        "run", "--school", "demo", "--username", "user",
        "--source", "c/i", "--target", "c/o", "--pattern", ".*", *extra,
    ]


class RunCommandTests(unittest.TestCase):
    def _invoke(self, argv: list[str], *, run_sync=None, run_result=(2, 0)):
        client = MagicMock()
        client.api_base = "https://api.example"
        client.user_id = "101"
        client.__enter__.return_value = client
        client.__exit__.return_value = False
        with patch.object(cli, "CloudNotesClient", return_value=client), \
                patch.object(cli, "TokenStore"), \
                patch.object(cli, "SyncState") as state, \
                patch.object(cli, "AIProviderRegistry") as registry, \
                patch.object(cli.secrets, "get", return_value="pw"), \
                patch.object(cli, "run_sync", run_sync or MagicMock(return_value=run_result)) as runner, \
                patch.object(cli.sys, "argv", ["zy-note-sync", *argv]), \
                redirect_stdout(io.StringIO()) as output:
            state.return_value = MagicMock()
            try:
                cli.main()
            except SystemExit as exc:
                return exc.code, output.getvalue(), runner, registry
        return None, output.getvalue(), runner, registry

    def test_run_passes_registry_and_state(self) -> None:
        code, output, runner, registry = self._invoke(_run_args())
        self.assertIsNone(code)
        self.assertTrue(runner.called, "run_sync 应被调用")
        kwargs = runner.call_args.kwargs
        self.assertIs(kwargs["registry"], registry.return_value)
        self.assertEqual(kwargs["max_pages"], 10)
        self.assertEqual(kwargs["settle_seconds"], 120)
        self.assertIn("已上传 2 轮", output)

    def test_missing_required_option_exits(self) -> None:
        argv = ["run", "--school", "demo", "--username", "user", "--source", "c/i"]
        code, _output, runner, _registry = self._invoke(argv)
        self.assertEqual(code, 2, "缺少 --target/--pattern 应以 parser.error 退出")
        self.assertFalse(runner.called)

    def test_login_check_does_not_run_sync(self) -> None:
        argv = ["run", "--school", "demo", "--username", "user", "--login-check"]
        code, output, runner, _registry = self._invoke(argv)
        self.assertIsNone(code)
        self.assertFalse(runner.called, "login-check 不应触发 run_sync")
        self.assertIn('"mode": "login-check"', output)

    def test_max_pages_negative_rejected(self) -> None:
        code, _output, runner, _registry = self._invoke(_run_args("--max-pages", "-1"))
        self.assertEqual(code, 2)
        self.assertFalse(runner.called)

    def test_settle_seconds_flag_passed_to_run_sync(self) -> None:
        code, _output, runner, _registry = self._invoke(
            _run_args("--settle-seconds", "0")
        )
        self.assertIsNone(code)
        self.assertEqual(runner.call_args.kwargs["settle_seconds"], 0)

    def test_settle_seconds_negative_rejected(self) -> None:
        code, _output, runner, _registry = self._invoke(
            _run_args("--settle-seconds", "-1")
        )
        self.assertEqual(code, 2)
        self.assertFalse(runner.called)

    def test_failed_turns_exit_nonzero(self) -> None:
        code, output, _runner, _registry = self._invoke(_run_args(), run_result=(0, 1))
        self.assertEqual(code, 1)
        self.assertIn("失败 1", output)


if __name__ == "__main__":
    unittest.main()


class StateMaintenanceTests(unittest.TestCase):
    """status --clear / --remove-source / --remove-target 的 CLI 行为。"""

    def setUp(self) -> None:
        import tempfile
        from pathlib import Path

        from python_note_sync.state import SyncState

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "state.sqlite3"
        state = SyncState(self.path)
        for source, target in (("note-aaa", "folder-x"), ("note-bbb", "folder-y")):
            state.create_session("acct", source, target)
            for index in range(2):
                state.create_turn(
                    "acct", source, index, "快", f"q{index}", None,
                    "h" + "a" * 32, f"n{index}",
                )
        state.close()

    def _counts(self):
        from python_note_sync.state import SyncState

        state = SyncState(self.path, read_only=True)
        try:
            pages = state.connection.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
            sessions = state.connection.execute(
                "SELECT COUNT(*) FROM sessions").fetchone()[0]
        finally:
            state.close()
        return int(sessions), int(pages)

    def _run(self, *argv):
        with patch.object(cli.sys, "argv",
                          ["zy-note-sync", "status", *argv, "--state", str(self.path)]), \
                redirect_stdout(io.StringIO()) as output:
            try:
                cli.main()
            except SystemExit as exc:
                return exc.code, output.getvalue()
        return None, output.getvalue()

    def test_clear_requires_yes(self) -> None:
        code, _ = self._run("--clear")
        self.assertEqual(code, 2)
        self.assertEqual(self._counts(), (2, 4), "未确认时不得修改")

    def test_clear_dry_run_keeps_data(self) -> None:
        code, output = self._run("--clear", "--dry-run")
        self.assertIsNone(code)
        self.assertIn("将删除", output)
        self.assertEqual(self._counts(), (2, 4))

    def test_clear_with_yes_wipes_both_tables(self) -> None:
        code, output = self._run("--clear", "--yes")
        self.assertIsNone(code)
        self.assertIn("已删除", output)
        self.assertEqual(self._counts(), (0, 0))

    def test_remove_source(self) -> None:
        code, _ = self._run("--remove-source", "note-aaa")
        self.assertIsNone(code)
        self.assertEqual(self._counts(), (1, 2))

    def test_remove_target(self) -> None:
        code, _ = self._run("--remove-target", "folder-y")
        self.assertIsNone(code)
        self.assertEqual(self._counts(), (1, 2))

    def test_missing_state_file_is_reported_without_creating(self) -> None:
        code, output = self._run("--clear", "--yes")
        self.assertIsNone(code)

        from pathlib import Path

        missing = Path(self._tmp.name) / "absent.sqlite3"
        with patch.object(cli.sys, "argv",
                          ["zy-note-sync", "status", "--clear", "--yes", "--state", str(missing)]), \
                redirect_stdout(io.StringIO()) as output:
            cli.main()
        self.assertIn("不存在", output.getvalue())
        self.assertFalse(missing.exists())
