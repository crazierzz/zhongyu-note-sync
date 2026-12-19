"""Read-only inspection helpers for the local state database.

These power ``zy-note-sync status --sql`` and ``status --tables``. They never
create a database: a missing file is reported instead of being initialised.
"""

from __future__ import annotations

import sqlite3
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TIME_SUFFIX = "_at"
MAX_SQL_ROWS = 200
MAX_CELL_WIDTH = 60
_WRITE_HINT = "（如需写入请加 --allow-write）"


class StateDatabaseError(RuntimeError):
    pass


def local_iso(value: str) -> str:
    """Render a stored UTC timestamp in the current local time zone."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone().isoformat(timespec="seconds")


def open_connection(path: Path, *, allow_write: bool = False) -> sqlite3.Connection:
    if not path.exists():
        raise StateDatabaseError(f"状态库不存在：{path}")
    if allow_write:
        connection = sqlite3.connect(path, timeout=30)
    else:
        connection = sqlite3.connect(
            f"file:{path.resolve().as_posix()}?mode=ro", uri=True, timeout=30
        )
    connection.row_factory = sqlite3.Row
    return connection


def split_statements(sql: str) -> list[str]:
    statements: list[str] = []
    buffer = ""
    for char in sql:
        buffer += char
        if char == ";" and sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            if statement:
                statements.append(statement)
            buffer = ""
    if buffer.strip():
        statements.append(buffer.strip())
    return statements


def _cell(column: str, value: Any) -> Any:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, str) and column.lower().endswith(TIME_SUFFIX):
        return local_iso(value)
    return value


def _convert_rows(columns: list[str], rows: list[sqlite3.Row]) -> list[list[Any]]:
    return [[_cell(columns[index], value) for index, value in enumerate(row)] for row in rows]


def _statement_error(exc: sqlite3.Error, allow_write: bool) -> str:
    message = str(exc)
    if not allow_write and "readonly" in message.lower():
        return f"{message}{_WRITE_HINT}"
    return message


def run_sql(
    path: Path,
    sql: str,
    *,
    allow_write: bool = False,
    max_rows: int = MAX_SQL_ROWS,
) -> dict:
    statements = split_statements(sql)
    if not statements:
        raise StateDatabaseError("--sql 需要非空的 SQL 语句")
    results: list[dict[str, Any]] = []
    connection = open_connection(path, allow_write=allow_write)
    try:
        for statement in statements:
            entry: dict[str, Any] = {"sql": statement, "ok": True}
            try:
                if allow_write:
                    with connection:
                        cursor = connection.execute(statement)
                else:
                    cursor = connection.execute(statement)
                columns = [item[0] for item in (cursor.description or [])]
                raw = cursor.fetchall() if cursor.description else []
                entry["columns"] = columns
                entry["rowCount"] = len(raw)
                entry["changes"] = max(0, cursor.rowcount)
                entry["rows"] = _convert_rows(columns, raw[:max_rows])
                entry["truncated"] = len(raw) > max_rows
                entry["maxRows"] = max_rows
            except sqlite3.Error as exc:
                entry["ok"] = False
                entry["error"] = _statement_error(exc, allow_write)
                entry["columns"] = []
                entry["rowCount"] = 0
                entry["changes"] = 0
                entry["rows"] = []
                entry["truncated"] = False
            results.append(entry)
    finally:
        connection.close()
    return {
        "mode": "sql",
        "stateFile": str(path),
        "allowWrite": allow_write,
        "ok": all(entry["ok"] for entry in results),
        "statements": results,
    }


def describe_database(path: Path, *, row_limit: int = 20) -> dict:
    if not path.exists():
        return {
            "mode": "tables",
            "stateFile": str(path),
            "exists": False,
            "schemaVersion": None,
            "journalMode": None,
            "sizeBytes": 0,
            "rowLimit": row_limit,
            "tables": [],
        }
    connection = open_connection(path)
    try:
        schema_version = int(
            connection.execute("PRAGMA user_version").fetchone()[0]
        )
        journal_mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0])
        names = [
            str(row[0])
            for row in connection.execute(
                """SELECT name FROM sqlite_master
                   WHERE type='table' AND name NOT LIKE 'sqlite_%'
                   ORDER BY name"""
            ).fetchall()
        ]
        tables: list[dict[str, Any]] = []
        for name in names:
            quoted = '"' + name.replace('"', '""') + '"'
            ddl_row = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchone()
            columns = connection.execute(f"PRAGMA table_info({quoted})").fetchall()
            row_count = int(
                connection.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
            )
            cursor = connection.execute(
                f"SELECT * FROM {quoted} LIMIT ?", (max(row_limit, 0),)
            )
            shown_columns = [item[0] for item in (cursor.description or [])]
            rows = cursor.fetchall() if row_limit > 0 else []
            tables.append(
                {
                    "name": name,
                    "sql": str(ddl_row[0]) if ddl_row else "",
                    "rowCount": row_count,
                    "columns": [
                        {
                            "name": str(column["name"]),
                            "type": str(column["type"]),
                            "notNull": bool(column["notnull"]),
                            "primaryKey": bool(column["pk"]),
                        }
                        for column in columns
                    ],
                    "columnsShown": shown_columns,
                    "rows": _convert_rows(shown_columns, rows),
                    "truncated": row_count > len(rows),
                    "rowLimit": row_limit,
                }
            )
    finally:
        connection.close()
    return {
        "mode": "tables",
        "stateFile": str(path),
        "exists": True,
        "schemaVersion": schema_version,
        "journalMode": journal_mode,
        "sizeBytes": path.stat().st_size,
        "rowLimit": row_limit,
        "tables": tables,
    }


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def _cell_text(value: Any) -> str:
    if value is None:
        return "NULL"
    text = (
        str(value)
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )
    if _display_width(text) <= MAX_CELL_WIDTH:
        return text
    kept: list[str] = []
    used = 0
    for char in text:
        step = 2 if unicodedata.east_asian_width(char) in "WF" else 1
        if used + step > MAX_CELL_WIDTH - 1:
            break
        kept.append(char)
        used += step
    return "".join(kept) + "…"


def _format_grid(columns: list[str], rows: list[list[Any]]) -> list[str]:
    if not columns:
        return ["（无结果列）"]
    body = [[_cell_text(value) for value in row] for row in rows]
    widths = [
        max(_display_width(columns[index]), *(_display_width(row[index]) for row in body))
        if body
        else _display_width(columns[index])
        for index in range(len(columns))
    ]
    lines = ["  " + "  ".join(_pad(name, widths[index]) for index, name in enumerate(columns)).rstrip()]
    lines.append("  " + "  ".join("-" * width for width in widths).rstrip())
    for row in body:
        lines.append(
            "  " + "  ".join(_pad(value, widths[index]) for index, value in enumerate(row)).rstrip()
        )
    return lines


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size / (1024 * 1024):.1f} MiB"


def format_sql_result(result: dict) -> str:
    write_note = "可写入" if result["allowWrite"] else "只读"
    lines = [f"状态库：{result['stateFile']}（{write_note}）"]
    for position, entry in enumerate(result["statements"], start=1):
        lines.append("")
        lines.append(f"[{position}] {entry['sql'].strip()}")
        if not entry["ok"]:
            lines.append(f"  错误：{entry['error']}")
            continue
        if entry["truncated"]:
            lines.append(
                f"  返回 {entry['rowCount']} 行（仅显示前 {entry['maxRows']} 行）"
            )
        else:
            lines.append(f"  返回 {entry['rowCount']} 行")
        if entry["changes"]:
            lines.append(f"  影响 {entry['changes']} 行")
        lines.extend(_format_grid(entry["columns"], entry["rows"]))
    return "\n".join(lines)


def format_database(description: dict) -> str:
    if not description["exists"]:
        return (
            f"状态库：{description['stateFile']}（不存在，视为尚无状态）\n\n"
            "没有可显示的表。"
        )
    lines = [
        f"状态库：{description['stateFile']}"
        f"（{_format_size(description['sizeBytes'])}，"
        f"schema v{description['schemaVersion']}，"
        f"journal={description['journalMode']}）",
        f"共 {len(description['tables'])} 张表，每表显示前 {description['rowLimit']} 行",
    ]
    for table in description["tables"]:
        lines.append("")
        lines.append(f"── {table['name']} ──────────────────────────────")
        shown = len(table["rows"])
        if table["rowLimit"] <= 0:
            lines.append(f"行数 {table['rowCount']}（未显示行）")
        elif table["rowCount"] > shown:
            lines.append(f"行数 {table['rowCount']}（仅显示前 {shown} 行）")
        else:
            lines.append(f"行数 {table['rowCount']}")
        columns = "，".join(
            f"{column['name']} {column['type'] or 'ANY'}"
            + (" PK" if column["primaryKey"] else "")
            + (" NOT NULL" if column["notNull"] else "")
            for column in table["columns"]
        )
        lines.append(f"列：{columns or '（无）'}")
        if table["rows"]:
            lines.extend(_format_grid(table["columnsShown"], table["rows"]))
        else:
            lines.append("  （无行）")
    return "\n".join(lines)
