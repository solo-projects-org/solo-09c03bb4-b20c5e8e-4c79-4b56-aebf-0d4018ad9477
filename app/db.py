"""SQLite 连接、建表与基础预设数据。"""
from __future__ import annotations

import os
import sqlite3
from datetime import date

SCHEMA = """
CREATE TABLE IF NOT EXISTS workshop (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS team (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    workshop_id INTEGER NOT NULL REFERENCES workshop(id)
);

-- 一笔补录一条；撤回后 status=WITHDRAWN，记录号保留以保证重送幂等
CREATE TABLE IF NOT EXISTS inspection (
    record_no  TEXT PRIMARY KEY,
    month      TEXT NOT NULL,
    team_id    INTEGER NOT NULL REFERENCES team(id),
    switch_no  TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'ACTIVE',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inspection_month_team
    ON inspection(month, team_id);
CREATE INDEX IF NOT EXISTS idx_inspection_switch
    ON inspection(month, switch_no);

-- 道岔在“车间 × 月”维度下被多少笔 ACTIVE 巡检引用
CREATE TABLE IF NOT EXISTS switch_ref (
    month       TEXT NOT NULL,
    workshop_id INTEGER NOT NULL REFERENCES workshop(id),
    switch_no   TEXT NOT NULL,
    ref_count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (month, workshop_id, switch_no)
);

-- 各车间已算好的去重台数（网页直接读这里，不重扫 inspection）
CREATE TABLE IF NOT EXISTS workshop_count (
    month             TEXT NOT NULL,
    workshop_id       INTEGER NOT NULL REFERENCES workshop(id),
    distinct_switches INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (month, workshop_id)
);

-- 巡检改动流水：每笔改动与“当时归属下”的台数快照一起入账
CREATE TABLE IF NOT EXISTS inspection_ledger (
    seq                  INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type           TEXT NOT NULL,           -- ADD / WITHDRAW
    record_no            TEXT NOT NULL,
    month                TEXT NOT NULL,
    team_id              INTEGER NOT NULL,
    workshop_id          INTEGER NOT NULL,
    switch_no            TEXT,
    result               TEXT NOT NULL,           -- BOOKED / DUPLICATE / NOT_FOUND / ALREADY_WITHDRAWN
    workshop_count_after INTEGER NOT NULL,
    detail               TEXT,
    pending_transfer_id  INTEGER,
    event_time           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_month ON inspection_ledger(month);

-- 工班划转：准备 PENDING -> 生效 EFFECTIVE / 失败 FAILED
CREATE TABLE IF NOT EXISTS transfer (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    month            TEXT NOT NULL,
    team_id          INTEGER NOT NULL,
    from_workshop_id INTEGER NOT NULL,
    to_workshop_id   INTEGER NOT NULL,
    status           TEXT NOT NULL,
    prepare_seq      INTEGER NOT NULL,
    apply_seq        INTEGER,
    detail           TEXT,
    created_at       TEXT NOT NULL,
    applied_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_transfer_team ON transfer(team_id, status);

-- 全局元数据（ledger_seq 作为写事务的乐观水位）
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# 预设车间与工班
PRESET_WORKSHOPS = ["一车间", "二车间", "三车间"]
PRESET_TEAMS = [
    ("一工班", "一车间"),
    ("二工班", "一车间"),
    ("三工班", "二车间"),
    ("四工班", "二车间"),
    ("五工班", "三车间"),
    ("六工班", "三车间"),
]


def current_month() -> str:
    override = os.environ.get("INSPECTION_MONTH", "").strip()
    if override:
        return override
    return date.today().strftime("%Y-%m")


def get_db_path() -> str:
    return os.environ.get("INSPECTION_DB", "data/inspection.db")


def connect(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or get_db_path()
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """建表并写入预设车间/工班（幂等）。"""
    conn.executescript(SCHEMA)
    for name in PRESET_WORKSHOPS:
        conn.execute("INSERT OR IGNORE INTO workshop(name) VALUES (?)", (name,))
    for team_name, workshop_name in PRESET_TEAMS:
        conn.execute(
            """
            INSERT OR IGNORE INTO team(name, workshop_id)
            SELECT ?, w.id FROM workshop w WHERE w.name = ?
            """,
            (team_name, workshop_name),
        )
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES ('ledger_seq', '0')"
    )
    conn.commit()


def ensure_month_rows(conn: sqlite3.Connection, month: str) -> None:
    """保证每个车间在当月都有一行 workshop_count（缺省 0 台）。"""
    conn.execute(
        """
        INSERT OR IGNORE INTO workshop_count(month, workshop_id, distinct_switches)
        SELECT ?, id, 0 FROM workshop
        """,
        (month,),
    )
