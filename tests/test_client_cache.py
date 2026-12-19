"""目录列举缓存：一次 run 内同一 parent_id 只请求一次。"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from python_note_sync import transport
from python_note_sync.client import CloudNotesClient


def make_note_payload(name: str, file_id: str, kind: int = 0) -> dict:
    return {"fileId": file_id, "fileName": name, "type": kind, "parentId": "0"}


class ListChildrenCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = CloudNotesClient("school", "user", "pw")
        self.addCleanup(self.client.close)
        self.calls: list[str] = []

    def fake_cloud_data(self, method, endpoint, *, query=None, body=None):
        self.calls.append(query or "")
        parent = (query or "").split("=")[1].split("&")[0]
        return {
            "noteList": [
                make_note_payload("c", "c-id"),
                make_note_payload("stop", "stop-id"),
            ]
            if parent == "0"
            else []
        }

    def test_same_parent_only_fetches_once(self) -> None:
        with patch.object(self.client, "_cloud_data", self.fake_cloud_data):
            first = self.client.list_children("0")
            second = self.client.list_children("0")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(first, second)
        self.assertEqual([note.file_name for note in first], ["c", "stop"])

    def test_different_parents_are_separate_entries(self) -> None:
        with patch.object(self.client, "_cloud_data", self.fake_cloud_data):
            self.client.list_children("0")
            self.client.list_children("c-id")
        self.assertEqual(len(self.calls), 2)

    def test_invalidate_forces_refetch(self) -> None:
        with patch.object(self.client, "_cloud_data", self.fake_cloud_data):
            self.client.list_children("0")
            self.client.invalidate_children()
            self.client.list_children("0")
        self.assertEqual(len(self.calls), 2)

    def test_resolve_folder_reuses_root_listing(self) -> None:
        """空跑时 c / c-i / c-o 三次解析共享同一份 root 列表。"""
        def fake(method, endpoint, *, query=None, body=None):
            self.calls.append(query or "")
            parent = (query or "").split("=")[1].split("&")[0]
            table = {
                "0": [make_note_payload("c", "c-id")],
                "c-id": [make_note_payload("i", "i-id"), make_note_payload("o", "o-id")],
                "i-id": [],
            }
            return {"noteList": table.get(parent, [])}

        with patch.object(self.client, "_cloud_data", fake):
            self.assertEqual(self.client.resolve_folder("c"), "c-id")
            self.assertEqual(self.client.resolve_folder("c/i"), "i-id")
            self.assertEqual(self.client.resolve_folder("c/o"), "o-id")
            self.client.list_children("c-id")   # 急停检查再列一次
        # 只有 "0" 与 "c-id" 两次真实请求（i-id 那次是显式调用）
        self.assertEqual(self.calls, [
            "parentid=0&isNoteNode=true",
            "parentid=c-id&isNoteNode=true",
        ])


class TransportInvalidationTests(unittest.TestCase):
    """写操作之后缓存必须失效，否则会读到旧目录。"""

    class FakeClient:
        def __init__(self) -> None:
            self.invalidated = 0

        def invalidate_children(self) -> None:
            self.invalidated += 1

        def enc(self, text: str) -> str:
            return text

    def test_save_note_invalidates(self) -> None:
        cli = self.FakeClient()
        with patch.object(transport, "_post_raw", lambda *a, **k: (200, '{"code":0}')):
            transport.save_note(cli, "101", "fid", "名字", "https://oss/", "0")
        self.assertEqual(cli.invalidated, 1)

    def test_missing_capability_is_tolerated(self) -> None:
        class Bare:
            def enc(self, text: str) -> str:
                return text

        with patch.object(transport, "_post_raw", lambda *a, **k: (200, '{"code":0}')):
            transport.save_note(Bare(), "101", "fid", "名字", "https://oss/", "0")


if __name__ == "__main__":
    unittest.main()
