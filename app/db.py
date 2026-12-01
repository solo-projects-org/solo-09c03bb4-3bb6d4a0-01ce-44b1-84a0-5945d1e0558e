"""SQLite 持久层：表数据、核实单位事件、上传审计。"""
from __future__ import annotations

import sqlite3
from datetime import datetime

from flask import Flask, current_app, g


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS amount_rows (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    table_no   TEXT NOT NULL,
    month      TEXT NOT NULL,
    subject    TEXT NOT NULL,
    amount     TEXT NOT NULL,           -- 原金额，按字符串精确保存
    amount_num TEXT NOT NULL,           -- Fraction 精确值（numerator/denominator）
    created_at TEXT NOT NULL,
    UNIQUE(table_no, month, subject)
);

CREATE TABLE IF NOT EXISTS verification_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    table_no   TEXT NOT NULL,
    action     TEXT NOT NULL CHECK (action IN ('set', 'revoke')),
    unit       TEXT,                    -- set 时为 元/千元/万元，revoke 时为空
    note       TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS upload_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    table_no   TEXT NOT NULL,
    rows       INTEGER NOT NULL,
    status     TEXT NOT NULL,           -- ok / error
    message    TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rows_key ON amount_rows(month, subject);
CREATE INDEX IF NOT EXISTS idx_rows_table ON amount_rows(table_no);
CREATE INDEX IF NOT EXISTS idx_verif_table ON verification_events(table_no, id);
"""


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        path = current_app.config["DB_PATH"]
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        g.db = conn
    return g.db


def close_db(_exc=None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_app(app: Flask) -> None:
    app.teardown_appcontext(close_db)
    with app.app_context():
        import os
        os.makedirs(os.path.dirname(app.config["DB_PATH"]), exist_ok=True)
        get_db().executescript(SCHEMA)


# ---------------------------------------------------------------- 数据访问
def replace_table(conn: sqlite3.Connection, table_no: str, rows: list[dict]) -> None:
    """整张换报：在一个事务内先清后插，失败回滚则沿用原数据。"""
    ts = now_str()
    conn.execute("DELETE FROM amount_rows WHERE table_no = ?", (table_no,))
    conn.executemany(
        "INSERT INTO amount_rows(table_no, month, subject, amount, amount_num, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        [(table_no, r["month"], r["subject"], r["amount_raw"],
          str(r["amount"]), ts) for r in rows],
    )


def log_upload(conn: sqlite3.Connection, table_no: str, rows: int,
               status: str, message: str) -> None:
    conn.execute(
        "INSERT INTO upload_log(table_no, rows, status, message, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (table_no, rows, status, message, now_str()),
    )


def fetch_all_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT table_no, month, subject, amount, amount_num"
        " FROM amount_rows ORDER BY table_no, month, subject"
    ).fetchall()


def fetch_table_rows(conn: sqlite3.Connection, table_no: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT month, subject, amount, amount_num FROM amount_rows"
        " WHERE table_no = ? ORDER BY month, subject", (table_no,)
    ).fetchall()


def add_verification(conn: sqlite3.Connection, table_no: str, action: str,
                     unit: str | None, note: str | None) -> None:
    conn.execute(
        "INSERT INTO verification_events(table_no, action, unit, note, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (table_no, action, unit, note, now_str()),
    )


def current_verifications(conn: sqlite3.Connection) -> dict[str, str]:
    """重放事件流，得到每张表当前生效的核实单位（撤销后不出现）。"""
    result: dict[str, str] = {}
    events = conn.execute(
        "SELECT table_no, action, unit FROM verification_events ORDER BY id"
    ).fetchall()
    for ev in events:
        if ev["action"] == "set":
            result[ev["table_no"]] = ev["unit"]
        else:
            result.pop(ev["table_no"], None)
    return result


def verification_history(conn: sqlite3.Connection, table_no: str | None = None):
    if table_no:
        return conn.execute(
            "SELECT * FROM verification_events WHERE table_no = ? ORDER BY id DESC",
            (table_no,),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM verification_events ORDER BY id DESC"
    ).fetchall()


def upload_history(conn: sqlite3.Connection):
    return conn.execute(
        "SELECT * FROM upload_log ORDER BY id DESC LIMIT 50"
    ).fetchall()


def list_tables(conn: sqlite3.Connection) -> list[str]:
    return [r["table_no"] for r in conn.execute(
        "SELECT DISTINCT table_no FROM amount_rows ORDER BY table_no"
    ).fetchall()]
