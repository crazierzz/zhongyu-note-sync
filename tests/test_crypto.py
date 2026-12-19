"""当日密钥必须按北京时间计算：服务器配 UTC 时也不能算成前一天。"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from datetime import date, datetime, timedelta, timezone

from python_note_sync import crypto

BEIJING = timezone(timedelta(hours=8))


class DailyKeyTests(unittest.TestCase):
    def test_key_is_16_bytes(self) -> None:
        self.assertEqual(len(crypto.daily_key()), 16)

    def test_explicit_day_is_deterministic(self) -> None:
        day = date(2026, 12, 13)
        self.assertEqual(crypto.daily_key(day), crypto.daily_key(day))
        self.assertNotEqual(crypto.daily_key(day), crypto.daily_key(date(2026, 12, 12)))

    def test_known_ciphertext(self) -> None:
        # 2026-12-12 的密钥算出来的密文（线上失败请求里的原值）
        self.assertEqual(
            crypto.encrypt_text("parentid=0&isNoteNode=true", day=date(2026, 12, 12)),
            "tGbRePipZdLFJsF8Hz089xdOv1oM7UDFV+yzpKLJIts=",
        )

    def test_roundtrip(self) -> None:
        blob = crypto.encrypt_text("parentid=123&isNoteNode=true")
        self.assertEqual(crypto.decrypt_text(blob), "parentid=123&isNoteNode=true")

    def test_service_today_is_beijing_date(self) -> None:
        expected = datetime.now(BEIJING).date()
        self.assertEqual(crypto.service_today(), expected)

    def test_day_is_independent_of_host_timezone(self) -> None:
        """TZ 指到 UTC / 美西时，日期仍取北京时间。"""
        code = "from python_note_sync.crypto import service_today; print(service_today())"
        expected = str(crypto.service_today())
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for zone in ("UTC", "America/Los_Angeles", "Europe/Berlin"):
            env = dict(os.environ, TZ=zone, PYTHONPATH=root)
            result = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertEqual(result.stdout.strip(), expected, f"TZ={zone}")


if __name__ == "__main__":
    unittest.main()
