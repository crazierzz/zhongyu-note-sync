"""服务端时钟：所有与服务器对时间的日期/时间戳都必须走 clock.py。"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from python_note_sync import clock

BEIJING = timezone(timedelta(hours=8))


class ServiceClockTests(unittest.TestCase):
    def test_now_is_beijing(self) -> None:
        delta = abs((clock.service_now() - datetime.now(BEIJING)).total_seconds())
        self.assertLess(delta, 5)

    def test_today_matches_beijing_date(self) -> None:
        self.assertEqual(clock.service_today(), datetime.now(BEIJING).date())

    def test_stamp_format(self) -> None:
        stamp = clock.service_stamp()
        self.assertEqual(len(stamp), 8)
        self.assertTrue(stamp.isdigit())

    def test_independent_of_host_timezone(self) -> None:
        code = "from python_note_sync.clock import service_stamp; print(service_stamp())"
        expected = clock.service_stamp()
        root = str(Path(__file__).resolve().parent.parent)
        for zone in ("UTC", "America/Los_Angeles", "Europe/Berlin", "Asia/Shanghai"):
            env = dict(os.environ, TZ=zone, PYTHONPATH=root, PYTHONIOENCODING="utf-8")
            result = subprocess.run(
                [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True
            )
            self.assertEqual(result.stdout.strip(), expected, f"TZ={zone}")


class NoLocalDateTests(unittest.TestCase):
    """包内不得再出现 date.today()/datetime.now() 这类"本机时间"用法。"""

    # status 报告里的 timeZone 字段就是"本机时区"，本来就该取本地
    ALLOWED_FILES = {"cli.py"}

    def test_no_local_date_calls(self) -> None:
        root = Path(__file__).resolve().parent.parent / "python_note_sync"
        offenders = []
        for source_file in sorted(root.glob("*.py")):
            if source_file.name in {"clock.py", "crypto.py"} | self.ALLOWED_FILES:
                continue
            for number, line in enumerate(
                source_file.read_text(encoding="utf-8").splitlines(), start=1
            ):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                for pattern in ("date.today()", "datetime.now()", "datetime.datetime.now()"):
                    if pattern in line:
                        offenders.append(f"{source_file.name}:{number} {stripped[:80]}")
        self.assertEqual(offenders, [], "这些地方应该用 clock.service_now()/service_stamp()")


if __name__ == "__main__":
    unittest.main()
