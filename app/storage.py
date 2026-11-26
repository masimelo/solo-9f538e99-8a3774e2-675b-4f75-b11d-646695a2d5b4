"""SQLite 持久化：A/B 分区、安装会话、逐页进度、启动事件。"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS partitions (
    slot       TEXT PRIMARY KEY,
    data       BLOB NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id                  TEXT PRIMARY KEY,
    target_slot         TEXT NOT NULL,
    base_slot           TEXT NOT NULL,
    page_size           INTEGER NOT NULL,
    page_count          INTEGER NOT NULL,
    target_sha256       TEXT NOT NULL,
    target_blob         BLOB NOT NULL,
    max_transfer_bytes  INTEGER NOT NULL,
    max_base_reads      INTEGER NOT NULL,
    status              TEXT NOT NULL,
    total_transfer_bytes INTEGER NOT NULL,
    total_base_reads    INTEGER NOT NULL,
    transferred_bytes   INTEGER NOT NULL DEFAULT 0,
    base_reads          INTEGER NOT NULL DEFAULT 0,
    verify_ok           INTEGER,
    verify_detail       TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plan_pages (
    session_id  TEXT NOT NULL REFERENCES sessions(id),
    idx         INTEGER NOT NULL,
    method      TEXT NOT NULL,              -- same | raw | xor_zlib
    payload     BLOB,
    payload_len INTEGER NOT NULL DEFAULT 0,
    cost_bytes  INTEGER NOT NULL,
    cost_reads  INTEGER NOT NULL,
    raw_option_bytes INTEGER,
    xor_option_bytes INTEGER,
    status      TEXT NOT NULL,              -- reused | pending | written
    restored_sha12 TEXT,
    updated_at  TEXT,
    PRIMARY KEY (session_id, idx)
);

CREATE TABLE IF NOT EXISTS boot_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    event_type  TEXT NOT NULL,              -- boot | confirm | init
    selected_slot TEXT,
    boot_role   TEXT,                       -- confirmed | trial | rollback
    reason      TEXT,
    summary_json TEXT NOT NULL
);

-- 取证索引：正文在独立取证卷，以下表只存元数据（索引不计卷容量）
CREATE TABLE IF NOT EXISTS evidence (
    id                TEXT PRIMARY KEY,
    boot_event_id     INTEGER,
    boot_role         TEXT NOT NULL,
    selected_slot     TEXT NOT NULL,
    status            TEXT NOT NULL,        -- writing|paused|complete|failed|deleted
    page_count        INTEGER NOT NULL,
    image_sha256      TEXT NOT NULL,
    written_pages     INTEGER NOT NULL DEFAULT 0,
    failure_reason    TEXT,
    error_code        TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    deleted_at        TEXT
);

CREATE TABLE IF NOT EXISTS evidence_pages (
    evidence_id       TEXT NOT NULL REFERENCES evidence(id),
    idx               INTEGER NOT NULL,
    page_sha256       TEXT NOT NULL,
    encoding          TEXT NOT NULL,        -- raw | zlib
    blob_key          TEXT,                 -- 原始页 SHA-256；NULL 表示未落盘
    stored_bytes      INTEGER NOT NULL DEFAULT 0,
    stored_at         TEXT,
    updated_at        TEXT,
    PRIMARY KEY (evidence_id, idx)
);

CREATE TABLE IF NOT EXISTS evidence_blobs (
    key          TEXT NOT NULL,
    encoding     TEXT NOT NULL,
    rel_path     TEXT NOT NULL,
    stored_bytes INTEGER NOT NULL,
    refcount     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key, encoding)
);

CREATE INDEX IF NOT EXISTS idx_evidence_boot_event
    ON evidence(boot_event_id);
"""

DEFAULT_DB_PATH = "data/gateway.db"


def resolve_db_path() -> str:
    return (
        os.environ.get("GATEWAY_DB_PATH")
        or os.environ.get("DB_PATH")
        or DEFAULT_DB_PATH
    )


class Store:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = str(path or resolve_db_path())
        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """事务上下文：正常退出提交，异常回滚，最终关闭连接。"""
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.tx() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """为早期库补齐新增列（幂等）。"""
        additions = {
            "evidence_pages": {"updated_at": "TEXT"},
        }
        for table, columns in additions.items():
            existing = {
                r["name"]
                for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for name, decl in columns.items():
                if name not in existing:
                    conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {decl}"  # noqa: S608
                    )


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None:
        conn.execute("DELETE FROM meta WHERE key=?", (key,))
    else:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
