from __future__ import annotations

import hashlib
import logging
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .client import CloudNotesError

log = logging.getLogger("python_note_sync")

SCHEMA_VERSION = 2
_LEGACY_TABLES = ("page_events", "turns", "pages", "sessions")
_SCHEMA = """CREATE TABLE IF NOT EXISTS sessions (
            account_key TEXT NOT NULL,
            source_file_id TEXT NOT NULL,
            target_folder_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (account_key, source_file_id)
        );
        CREATE TABLE IF NOT EXISTS pages (
            account_key TEXT NOT NULL,
            source_file_id TEXT NOT NULL,
            page_index INTEGER NOT NULL,
            status TEXT NOT NULL
                CHECK(status IN ('pending_ai','pending_upload','complete')),
            model_ref TEXT,
            prompt_text TEXT,
            image_path TEXT,
            reply_text TEXT,
            output_file_id TEXT,
            output_name TEXT,
            error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (account_key, source_file_id, page_index)
        );"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SyncState:
    """Local state keyed only by native ids: account, source note id, pageIndex.

    A row in ``pages`` means that page has already been handled; its ``status``
    is that page's turn state. Pages without a row have never been processed.
    """

    def __init__(self, path: Path, read_only: bool = False):
        self.read_only = read_only
        self.path = path
        self.media_dir = path.parent / "conversation-media"
        if not read_only:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.media_dir.mkdir(parents=True, exist_ok=True)
            self.connection = sqlite3.connect(path, timeout=30)
        elif path.exists():
            self.connection = sqlite3.connect(
                f"file:{path.resolve().as_posix()}?mode=ro", uri=True, timeout=30
            )
        else:
            self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys=ON")
        if read_only and path.exists() and self._schema_version() != SCHEMA_VERSION:
            # A read-only check never writes, so a stale database is treated exactly
            # like no state at all: the next run rebuilds it.
            self.connection.close()
            self.connection = sqlite3.connect(":memory:")
            self.connection.row_factory = sqlite3.Row
            log.warning(
                "本地状态库结构已过期，只读检查按“尚无状态”处理；下次 run 会重建状态库"
                "（现有页面将重新成为待处理页，可用 mark-seen 跳过）。"
            )
        if not read_only:
            self.connection.execute("PRAGMA journal_mode=WAL")
            self._rebuild_stale_schema()
            self.connection.executescript(_SCHEMA)
            self.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self.connection.commit()
        self.tables = {
            str(row[0])
            for row in self.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }

    def _schema_version(self) -> int:
        return int(self.connection.execute("PRAGMA user_version").fetchone()[0])

    def _rebuild_stale_schema(self) -> None:
        if self._schema_version() == SCHEMA_VERSION:
            return
        existing = {
            str(row[0])
            for row in self.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for table in _LEGACY_TABLES:
            if table not in existing:
                continue
            self.connection.execute(f"DROP TABLE {table}")
            log.warning(
                "本地状态库结构已更新，旧表 %s 已丢弃；现有页面将重新成为待处理页"
                "（可用 mark-seen 跳过）。",
                table,
            )

    def _has(self, table: str) -> bool:
        return table in self.tables

    def get_session(self, account: str, source_id: str) -> dict | None:
        if not self._has("sessions"):
            return None
        row = self.connection.execute(
            """SELECT * FROM sessions
               WHERE account_key=? AND source_file_id=?""",
            (account, source_id),
        ).fetchone()
        return dict(row) if row else None

    def create_session(
        self,
        account: str,
        source_id: str,
        target_id: str,
    ) -> None:
        self._require_writable()
        now = _now()
        with self.connection:
            self.connection.execute(
                """INSERT OR IGNORE INTO sessions
                   (account_key, source_file_id, target_folder_id, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (account, source_id, target_id, now, now),
            )

    def mark_pages_seen(
        self,
        account: str,
        source_id: str,
        page_indexes: Iterable[int],
    ) -> int:
        """Register pages as already handled without any prompt, reply or AI call."""
        self._require_writable()
        now = _now()
        rows = [(account, source_id, int(index), now, now) for index in page_indexes]
        if not rows:
            return 0
        with self.connection:
            before = self.connection.total_changes
            self.connection.executemany(
                """INSERT OR IGNORE INTO pages
                   (account_key, source_file_id, page_index, status, created_at, updated_at)
                   VALUES (?, ?, ?, 'complete', ?, ?)""",
                rows,
            )
            return self.connection.total_changes - before

    def known_page_indices(self, account: str, source_id: str) -> set[int]:
        if not self._has("pages"):
            return set()
        rows = self.connection.execute(
            """SELECT page_index FROM pages
               WHERE account_key=? AND source_file_id=?""",
            (account, source_id),
        ).fetchall()
        return {int(row["page_index"]) for row in rows}

    def last_model_ref(self, account: str, source_id: str) -> str:
        """该源笔记**最近一次**处理页用过的模型引用（现在是假名）。

        没有"锁定模型"的概念了：每页都可以重新指定 `!model`，没指定就沿用这里的值，
        再没有就用默认假名。取最新一页的 model_ref 即可。
        """
        if not self._has("pages"):
            return ""
        row = self.connection.execute(
            """SELECT model_ref FROM pages
               WHERE account_key=? AND source_file_id=? AND model_ref IS NOT NULL
               ORDER BY page_index DESC LIMIT 1""",
            (account, source_id),
        ).fetchone()
        return str(row["model_ref"]) if row else ""

    def inspect_notes(self) -> list[dict]:
        """Return every persisted source note with its page/task rows."""
        if not self._has("sessions"):
            return []
        pages_by_note: dict[tuple[str, str], list[dict]] = {}
        if self._has("pages"):
            for row in self.connection.execute(
                "SELECT * FROM pages ORDER BY page_index"
            ).fetchall():
                pages_by_note.setdefault(
                    (str(row["account_key"]), str(row["source_file_id"])), []
                ).append(
                    {
                        "pageIndex": int(row["page_index"]),
                        "status": str(row["status"]),
                        "modelRef": row["model_ref"],
                        "outputName": row["output_name"],
                        "outputFileId": row["output_file_id"],
                        "error": row["error"],
                        "hasReply": row["reply_text"] is not None,
                        "hasImage": row["image_path"] is not None,
                        "createdAt": str(row["created_at"]),
                        "updatedAt": str(row["updated_at"]),
                    }
                )
        notes: list[dict] = []
        for row in self.connection.execute(
            "SELECT * FROM sessions ORDER BY created_at, rowid"
        ).fetchall():
            key = (str(row["account_key"]), str(row["source_file_id"]))
            pages = pages_by_note.get(key, [])
            counts: dict[str, int] = {}
            for page in pages:
                counts[page["status"]] = counts.get(page["status"], 0) + 1
            notes.append(
                {
                    "accountKey": key[0],
                    "sourceFileId": key[1],
                    "targetFolderId": str(row["target_folder_id"]),
                    "createdAt": str(row["created_at"]),
                    "pages": pages,
                    "counts": counts,
                }
            )
        return notes

    def save_image(
        self,
        account: str,
        source_id: str,
        page_index: int,
        content: bytes,
        suffix: str,
    ) -> Path:
        self._require_writable()
        digest = hashlib.sha256(content).hexdigest()
        scope = hashlib.sha256(
            f"{account}|{source_id}|{page_index}".encode("utf-8")
        ).hexdigest()[:20]
        destination = self.media_dir / scope / digest[:2] / f"{digest}{suffix}"
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if hashlib.sha256(destination.read_bytes()).hexdigest() != digest:
                destination.unlink()
        if not destination.exists():
            temporary: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb", prefix=".media-", dir=destination.parent, delete=False
                ) as output:
                    temporary = Path(output.name)
                    output.write(content)
                    output.flush()
                temporary.replace(destination)
            finally:
                if temporary is not None and temporary.exists():
                    temporary.unlink()
        return destination

    def create_turn(
        self,
        account: str,
        source_id: str,
        page_index: int,
        model_ref: str,
        prompt_text: str,
        image_path: Path | None,
        output_file_id: str,
        output_name: str,
    ) -> dict:
        self._require_writable()
        now = _now()
        with self.connection:
            self.connection.execute(
                """INSERT OR IGNORE INTO pages
                   (account_key, source_file_id, page_index, status, model_ref,
                    prompt_text, image_path, output_file_id, output_name,
                    created_at, updated_at)
                   VALUES (?, ?, ?, 'pending_ai', ?, ?, ?, ?, ?, ?, ?)""",
                (
                    account,
                    source_id,
                    page_index,
                    model_ref,
                    prompt_text,
                    str(image_path) if image_path else None,
                    output_file_id,
                    output_name,
                    now,
                    now,
                ),
            )
        row = self.get_turn(account, source_id, page_index)
        if not row:
            raise CloudNotesError("无法保存待处理对话轮次")
        if row["model_ref"] != model_ref or row["prompt_text"] != prompt_text:
            raise CloudNotesError("该页面已有待处理轮次，内容或模型不一致；请先检查本地会话状态")
        return row

    def get_turn(self, account: str, source_id: str, page_index: int) -> dict | None:
        if not self._has("pages"):
            return None
        row = self.connection.execute(
            """SELECT * FROM pages
               WHERE account_key=? AND source_file_id=? AND page_index=?""",
            (account, source_id, page_index),
        ).fetchone()
        return dict(row) if row else None

    def unfinished_turns(self, account: str, source_id: str) -> list[dict]:
        if not self._has("pages"):
            return []
        rows = self.connection.execute(
            """SELECT * FROM pages
               WHERE account_key=? AND source_file_id=?
                 AND status IN ('pending_ai','pending_upload')
               ORDER BY created_at, rowid""",
            (account, source_id),
        ).fetchall()
        return [dict(row) for row in rows]

    def store_reply(
        self, account: str, source_id: str, page_index: int, reply: str
    ) -> None:
        self._require_writable()
        with self.connection:
            self.connection.execute(
                """UPDATE pages SET reply_text=?, status='pending_upload', error=NULL,
                   updated_at=?
                   WHERE account_key=? AND source_file_id=? AND page_index=?
                     AND status='pending_ai'""",
                (reply, _now(), account, source_id, page_index),
            )

    def set_turn_error(
        self, account: str, source_id: str, page_index: int, error: str
    ) -> None:
        self._require_writable()
        with self.connection:
            self.connection.execute(
                """UPDATE pages SET error=?, updated_at=?
                   WHERE account_key=? AND source_file_id=? AND page_index=?""",
                (error[:500], _now(), account, source_id, page_index),
            )

    def mark_turn_complete(
        self, account: str, source_id: str, page_index: int
    ) -> None:
        self._require_writable()
        with self.connection:
            self.connection.execute(
                """UPDATE pages SET status='complete', error=NULL, updated_at=?
                   WHERE account_key=? AND source_file_id=? AND page_index=?
                     AND status='pending_upload'""",
                (_now(), account, source_id, page_index),
            )

    def conversation_history(
        self, account: str, source_id: str, before_created_at: str
    ) -> list[dict]:
        if not self._has("pages"):
            return []
        rows = self.connection.execute(
            """SELECT prompt_text, reply_text, image_path FROM pages
               WHERE account_key=? AND source_file_id=?
                 AND status IN ('pending_upload','complete')
                 AND created_at < ? AND reply_text IS NOT NULL
               ORDER BY created_at, rowid""",
            (account, source_id, before_created_at),
        ).fetchall()
        return [dict(row) for row in rows]

    def replace_output_file_id(
        self, account: str, source_id: str, page_index: int, output_file_id: str
    ) -> None:
        """把某页的输出笔记 id 换成新的。

        用在"云端那条笔记已进回收站、主键仍被占用"的情况：``AddOrUpdate``
        插不进去，只能换一个 fileId 重新建一条（对象 key 由 fileId 派生，
        会随之换成新的一批）。
        """
        self._require_writable()
        with self.connection:
            self.connection.execute(
                """UPDATE pages SET output_file_id=?, updated_at=?
                   WHERE account_key=? AND source_file_id=? AND page_index=?""",
                (output_file_id, _now(), account, source_id, int(page_index)),
            )

    # -------------------------------------------------------- 清理状态

    def _matching_sources(self, needle: str) -> list[tuple[str, str]]:
        """按 source_file_id 子串匹配（大小写不敏感，不用 LIKE 通配符）。"""
        rows = self.connection.execute(
            """SELECT DISTINCT account_key, source_file_id FROM sessions
               WHERE instr(lower(source_file_id), lower(?)) > 0""",
            (needle,),
        ).fetchall()
        pairs = [(str(row[0]), str(row[1])) for row in rows]
        # 也覆盖"只有 pages 没有 sessions"的异常残留
        rows = self.connection.execute(
            """SELECT DISTINCT account_key, source_file_id FROM pages
               WHERE instr(lower(source_file_id), lower(?)) > 0""",
            (needle,),
        ).fetchall()
        for row in rows:
            pair = (str(row[0]), str(row[1]))
            if pair not in pairs:
                pairs.append(pair)
        return pairs

    def _matching_targets(self, needle: str) -> list[tuple[str, str, str]]:
        rows = self.connection.execute(
            """SELECT account_key, source_file_id, target_folder_id FROM sessions
               WHERE instr(lower(target_folder_id), lower(?)) > 0""",
            (needle,),
        ).fetchall()
        return [(str(row[0]), str(row[1]), str(row[2])) for row in rows]

    def _collect_media(self, pairs: list[tuple[str, str]]) -> list[Path]:
        paths: list[Path] = []
        for account, source in pairs:
            rows = self.connection.execute(
                """SELECT image_path FROM pages
                   WHERE account_key=? AND source_file_id=? AND image_path IS NOT NULL""",
                (account, source),
            ).fetchall()
            for row in rows:
                path = Path(str(row[0]))
                if self.media_dir in path.parents:
                    paths.append(path)
        return paths

    def _delete_pairs(
        self,
        pairs: list[tuple[str, str]],
        *,
        purge_media: bool,
        dry_run: bool,
    ) -> dict:
        media = self._collect_media(pairs) if purge_media else []
        if dry_run:
            pages = 0
            for account, source in pairs:
                pages += int(self.connection.execute(
                    """SELECT COUNT(*) FROM pages
                       WHERE account_key=? AND source_file_id=?""",
                    (account, source),
                ).fetchone()[0])
            return {"sessions": len(pairs), "pages": pages, "media": len(media),
                    "sources": [source for _account, source in pairs], "applied": False}

        self._require_writable()
        deleted_pages = 0
        deleted_sessions = 0
        with self.connection:
            for account, source in pairs:
                deleted_pages += self.connection.execute(
                    """DELETE FROM pages WHERE account_key=? AND source_file_id=?""",
                    (account, source),
                ).rowcount
                deleted_sessions += self.connection.execute(
                    """DELETE FROM sessions WHERE account_key=? AND source_file_id=?""",
                    (account, source),
                ).rowcount
        for path in media:
            try:
                path.unlink()
            except OSError:
                log.warning("图片删除失败，已跳过：%s", path)
        return {"sessions": deleted_sessions, "pages": deleted_pages,
                "media": len(media), "sources": [s for _a, s in pairs], "applied": True}

    def clear_all(self, *, purge_media: bool = False, dry_run: bool = False) -> dict:
        """清空全部状态（两表一起删；本库没有外键，不能靠级联）。"""
        if dry_run:
            pages = int(self.connection.execute("SELECT COUNT(*) FROM pages").fetchone()[0])
            sessions = int(self.connection.execute(
                "SELECT COUNT(*) FROM sessions").fetchone()[0])
            rows = self.connection.execute(
                "SELECT DISTINCT account_key, source_file_id FROM pages").fetchall()
            pairs = [(str(row[0]), str(row[1])) for row in rows]
            media = self._collect_media(pairs) if purge_media else []
            return {"sessions": sessions, "pages": pages, "media": len(media),
                    "sources": [s for _a, s in pairs], "applied": False}

        self._require_writable()
        rows = self.connection.execute(
            "SELECT DISTINCT account_key, source_file_id FROM pages").fetchall()
        media = self._collect_media(
            [(str(row[0]), str(row[1])) for row in rows]
        ) if purge_media else []
        with self.connection:
            pages = self.connection.execute("DELETE FROM pages").rowcount
            sessions = self.connection.execute("DELETE FROM sessions").rowcount
        for path in media:
            try:
                path.unlink()
            except OSError:
                log.warning("图片删除失败，已跳过：%s", path)
        return {"sessions": sessions, "pages": pages, "media": len(media),
                "sources": [str(row[1]) for row in rows], "applied": True}

    def remove_source(
        self, needle: str, *, purge_media: bool = False, dry_run: bool = False
    ) -> dict:
        """删除某个源笔记（id 子串）的全部状态。"""
        if not needle.strip():
            raise ValueError("source id 不能为空")
        return self._delete_pairs(
            self._matching_sources(needle.strip()),
            purge_media=purge_media, dry_run=dry_run,
        )

    def remove_target(
        self, needle: str, *, purge_media: bool = False, dry_run: bool = False
    ) -> dict:
        """删除绑定到某个目标目录（id 子串）的所有源笔记状态。"""
        if not needle.strip():
            raise ValueError("target id 不能为空")
        matched = self._matching_targets(needle.strip())
        pairs = [(account, source) for account, source, _t in matched]
        result = self._delete_pairs(
            pairs, purge_media=purge_media, dry_run=dry_run
        )
        # 目标列表必须在删除**之前**取，否则删完就查不到了
        result["targets"] = sorted({target for _a, _s, target in matched})
        return result

    def _require_writable(self) -> None:
        if self.read_only:
            raise RuntimeError("只读同步状态不能写入")

    def close(self) -> None:
        self.connection.close()