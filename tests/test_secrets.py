"""跨平台凭据层：后端选择、文件/环境变量后端、自动回退。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python_note_sync import secrets
from python_note_sync.client import CloudNotesError


class SecretsTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "secrets.json"
        self._env = patch.dict(
            os.environ,
            {"ZY_NOTE_SYNC_SECRETS_FILE": str(self.path)},
            clear=False,
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        self._clear_backend_env()
        secrets.reset_cache()
        self.addCleanup(secrets.reset_cache)

    def _clear_backend_env(self) -> None:
        os.environ.pop("ZY_NOTE_SYNC_SECRET_BACKEND", None)

    def use_backend(self, name: str) -> None:
        os.environ["ZY_NOTE_SYNC_SECRET_BACKEND"] = name
        secrets.reset_cache()


class BackendSelectionTests(SecretsTestBase):
    def test_explicit_backend_is_respected(self) -> None:
        for name in ("keyring", "file", "env"):
            self.use_backend(name)
            self.assertEqual(secrets.backend(), name)

    def test_invalid_backend_rejected(self) -> None:
        self.use_backend("boom")
        secrets.reset_cache()
        with self.assertRaises(CloudNotesError):
            secrets.backend()

    def test_auto_falls_back_to_file_when_keyring_unusable(self) -> None:
        secrets.reset_cache()
        with patch.object(secrets, "_keyring_usable", lambda: False):
            self.assertEqual(secrets.backend(), "file")

    def test_auto_uses_keyring_when_usable(self) -> None:
        secrets.reset_cache()
        with patch.object(secrets, "_keyring_usable", lambda: True):
            self.assertEqual(secrets.backend(), "keyring")

    def test_describe_mentions_backend(self) -> None:
        self.use_backend("file")
        self.assertIn("secrets.json", secrets.describe())
        self.use_backend("env")
        self.assertIn("环境变量", secrets.describe())


class FileBackendTests(SecretsTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.use_backend("file")

    def test_roundtrip(self) -> None:
        secrets.set("svc", "key", "value")
        self.assertEqual(secrets.get("svc", "key"), "value")
        secrets.delete("svc", "key")
        self.assertIsNone(secrets.get("svc", "key"))

    def test_missing_key_returns_none(self) -> None:
        self.assertIsNone(secrets.get("svc", "nope"))

    def test_file_is_json_and_grouped_by_service(self) -> None:
        secrets.set("svc-a", "k1", "v1")
        secrets.set("svc-b", "k2", "v2")
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(payload, {"svc-a": {"k1": "v1"}, "svc-b": {"k2": "v2"}})

    @unittest.skipIf(os.name == "nt", "POSIX 之外 chmod 无意义（Windows 走 keyring）")
    def test_file_mode_is_0600(self) -> None:
        secrets.set("svc", "key", "value")
        mode = self.path.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_delete_removes_empty_service(self) -> None:
        secrets.set("svc", "key", "value")
        secrets.delete("svc", "key")
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertNotIn("svc", payload)

    def test_corrupted_file_reports_error(self) -> None:
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(CloudNotesError):
            secrets.get("svc", "key")


class EnvBackendTests(SecretsTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.use_backend("env")

    def test_account_password_from_env(self) -> None:
        with patch.dict(os.environ, {"ZY_NOTE_SYNC_PASSWORD": "pw"}):
            self.assertEqual(secrets.get(secrets.ACCOUNT_SERVICE, "demo|user"), "pw")

    def test_token_cache_is_not_stored_in_env(self) -> None:
        with patch.dict(os.environ, {"ZY_NOTE_SYNC_PASSWORD": "pw"}):
            self.assertIsNone(
                secrets.get(secrets.ACCOUNT_SERVICE, "tokens|demo|user|access")
            )

    def test_ai_key_from_env(self) -> None:
        with patch.dict(os.environ, {"ZY_NOTE_SYNC_AI_KEY_DS": "sk-1"}):
            self.assertEqual(secrets.get(secrets.AI_SERVICE, "ds"), "sk-1")

    def test_ai_key_normalises_provider_id(self) -> None:
        with patch.dict(os.environ, {"ZY_NOTE_SYNC_AI_KEY_MY_PROV": "sk-2"}):
            self.assertEqual(secrets.get(secrets.AI_SERVICE, "my-prov"), "sk-2")

    def test_env_backend_is_read_only(self) -> None:
        with self.assertRaises(CloudNotesError):
            secrets.set(secrets.AI_SERVICE, "ds", "sk-3")

    def test_delete_is_noop(self) -> None:
        secrets.delete(secrets.AI_SERVICE, "ds")   # 不应抛错


class RuntimeFallbackTests(SecretsTestBase):
    def test_keyring_failure_falls_back_to_file(self) -> None:
        self.use_backend("keyring")
        secrets.set  # noqa: B018 - 仅确认存在
        # 先用手写文件模拟已有凭据
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps({secrets.AI_SERVICE: {"ds": "sk-file"}}), encoding="utf-8"
        )
        with patch("keyring.get_password", side_effect=RuntimeError("no dbus")):
            self.assertEqual(secrets.get(secrets.AI_SERVICE, "ds"), "sk-file")


if __name__ == "__main__":
    unittest.main()
