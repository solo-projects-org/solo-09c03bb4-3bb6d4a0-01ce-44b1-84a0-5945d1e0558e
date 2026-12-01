"""播种示范数据：把 samples/ 下的样例 CSV 灌入空库。

用法：
    python -m app.seed [samples_dir]           # 新结构，金额行直接用科目编号
    python -m app.seed --legacy [samples_dir]  # 旧结构，模拟待迁移的旧库

仅在 amount_rows 为空时执行，避免覆盖已有数据。
"""
from __future__ import annotations

import os
import sqlite3
import sys

from . import create_app
from .csv_utils import parse_csv
from .db import get_db, log_upload, replace_table

SEED_FILES = [
    ("T01", "T01_balance_sheet.csv"),
    ("T02", "T02_cash_flow.csv"),
    ("T03", "T03_10k_caliber.csv"),
    ("T09", "T09_isolated.csv"),
]

LEGACY_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE amount_rows (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    table_no   TEXT NOT NULL,
    month      TEXT NOT NULL,
    subject    TEXT NOT NULL,
    amount     TEXT NOT NULL,
    amount_num TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(table_no, month, subject)
);
CREATE TABLE verification_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    table_no TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('set', 'revoke')),
    unit TEXT, note TEXT, created_at TEXT NOT NULL
);
CREATE TABLE upload_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, table_no TEXT NOT NULL,
    rows INTEGER NOT NULL, status TEXT NOT NULL, message TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_rows_key ON amount_rows(month, subject);
CREATE INDEX idx_rows_table ON amount_rows(table_no);
CREATE INDEX idx_verif_table ON verification_events(table_no, id);
"""


def _read_samples(samples_dir: str):
    for table_no, fname in SEED_FILES:
        with open(os.path.join(samples_dir, fname), "rb") as fh:
            yield table_no, fname, parse_csv(fh.read())


def seed(samples_dir: str) -> None:
    app = create_app()
    with app.app_context():
        conn = get_db()
        if conn.execute("SELECT COUNT(*) AS n FROM amount_rows").fetchone()["n"]:
            print("数据库已有数据，跳过播种。")
            return
        for table_no, fname, rows in _read_samples(samples_dir):
            replace_table(conn, table_no, rows)
            log_upload(conn, table_no, len(rows), "ok", f"播种初始化，{len(rows)} 行")
            print(f"已播种 {table_no} <- {fname}（{len(rows)} 行）")
        conn.commit()


def seed_legacy(samples_dir: str, db_path: str) -> None:
    """直接写一份旧版 schema 的库，用于演示网页分批迁移。

    必须绕过 create_app：应用一启动就会把旧表升级为兼容结构。
    """
    conn = sqlite3.connect(db_path)
    try:
        existing = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='amount_rows'"
        ).fetchone()
        if existing:
            print("数据库已有数据，跳过播种。")
            return
        conn.executescript(LEGACY_SCHEMA)
        ts = "2026-01-01 00:00:00"
        for table_no, fname, rows in _read_samples(samples_dir):
            conn.executemany(
                "INSERT INTO amount_rows"
                "(table_no, month, subject, amount, amount_num, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [(table_no, r["month"], r["subject"], r["amount_raw"],
                  str(r["amount"]), ts) for r in rows],
            )
            conn.execute(
                "INSERT INTO upload_log(table_no, rows, status, message, created_at)"
                " VALUES (?, ?, 'ok', '旧库播种初始化', ?)",
                (table_no, len(rows), ts),
            )
            print(f"已播种旧结构 {table_no} <- {fname}（{len(rows)} 行）")
        conn.commit()
    finally:
        conn.close()


def _default_samples_dir() -> str:
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples")


if __name__ == "__main__":
    args = sys.argv[1:]
    legacy = "--legacy" in args
    args = [a for a in args if a != "--legacy"]
    base = args[0] if args else _default_samples_dir()
    if legacy:
        db_path = os.environ.get(
            "FIN_DB_PATH",
            os.path.join(os.path.dirname(base), "data", "finance.db"))
        if os.path.dirname(db_path):
            os.makedirs(os.path.dirname(db_path), exist_ok=True)
        seed_legacy(base, db_path)
    else:
        seed(base)
