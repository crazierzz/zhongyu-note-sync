"""降低暴露面：活跃时段判断、请求间隔、限流退避。"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from python_note_sync import client as client_module

class ThrottledRequestTests(unittest.TestCase):
    def make_client(self, handler):
        instance = client_module.CloudNotesClient("school", "user", "pw")
        instance.api_base = "https://example.invalid"
        instance.http = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(instance.http.close)
        self.addCleanup(instance.close)
        return instance

    def test_retries_on_429_then_succeeds(self) -> None:
        calls = []

        def handler(request):
            calls.append(request.url)
            if len(calls) == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            return httpx.Response(200, text="ok")

        client = self.make_client(handler)
        with patch.object(client_module, "_sleep", lambda _s: None):
            response = client._request("GET", "/x")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), 2)

    def test_gives_up_after_three_attempts(self) -> None:
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(503)

        client = self.make_client(handler)
        with patch.object(client_module, "_sleep", lambda _s: None):
            response = client._request("GET", "/x")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(len(calls), 3)

    def test_no_retry_on_plain_500(self) -> None:
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(500)

        client = self.make_client(handler)
        with patch.object(client_module, "_sleep", lambda _s: None):
            response = client._request("GET", "/x")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(len(calls), 1)

    def test_request_delay_sleeps_between_requests(self) -> None:
        slept: list[float] = []
        client = self.make_client(lambda request: httpx.Response(200, text="ok"))
        client.request_delay = (2.0, 4.0)
        with patch.object(client_module, "_sleep", slept.append), patch.object(
            client_module.random, "uniform", lambda low, high: high
        ):
            client._request("GET", "/x")
            client._request("GET", "/y")
        self.assertEqual(slept, [4.0, 4.0])


class RunSurfaceTests(unittest.TestCase):
    """run 只跑一次任务：不该出现任何节律/窗口参数。"""

    def setUp(self) -> None:
        root = str(Path(__file__).resolve().parent.parent)
        self.help_text = subprocess.run(
            [sys.executable, "-m", "python_note_sync", "run", "--help"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            cwd=root,
            env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONPATH=root),
        ).stdout

    def test_no_pacing_flags(self) -> None:
        for flag in ("--low-risk", "--active-hours", "--active-tz", "--ignore-window"):
            self.assertNotIn(flag, self.help_text, f"run 不应再有 {flag}")
        # 请求间隔由显式参数控制（默认 0）
        self.assertIn("--request-delay", self.help_text)

    def test_stop_lock_flags_kept(self) -> None:
        for flag in ("--resume", "--stop-path", "--stop-name", "--no-stop-check"):
            self.assertIn(flag, self.help_text)

    def test_core_task_flags_kept(self) -> None:
        for flag in ("--source", "--target", "--pattern", "--max-pages", "--trace"):
            self.assertIn(flag, self.help_text)


if __name__ == "__main__":
    unittest.main()
