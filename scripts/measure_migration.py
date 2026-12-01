"""迁移前后占用对比：用科目重复较多的旧库生成报告（JSON）。"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
from fractions import Fraction

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app import db as db_module  # noqa: E402

SUBJECTS = [
    "库存现金", "应收账款", "应付账款", "预收账款", "其他应收款",
    "存货—原材料", "存货—库存商品", "固定资产原价", "累计折旧",
    "短期借款", "长期借款", "实收资本（或股本）", "资本公积",
    "营业收入", "营业成本", "税金及附加", "销售费用", "管理费用",
    "研发费用", "财务费用", "其中：利息费用", "营业外收入",
    "营业外支出", "所得税费用", "归属于母公司所有者的净利润",
    "少数股东损益", "经营活动产生的现金流量净额",
    "投资活动产生的现金流量净额", "筹资活动产生的现金流量净额",
    "期末现金及现金等价物余额",
]
TABLES = [f"T{i:02d}" for i in range(1, 31)]
MONTHS = [f"2026-{m:02d}" for m in range(1, 13)]

OLD_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE amount_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT, table_no TEXT NOT NULL,
    month TEXT NOT NULL, subject TEXT NOT NULL, amount TEXT NOT NULL,
    amount_num TEXT NOT NULL, created_at TEXT NOT NULL,
    UNIQUE(table_no, month, subject));
CREATE TABLE verification_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, table_no TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('set', 'revoke')), unit TEXT,
    note TEXT, created_at TEXT NOT NULL);
CREATE TABLE upload_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, table_no TEXT NOT NULL,
    rows INTEGER NOT NULL, status TEXT NOT NULL, message TEXT,
    created_at TEXT NOT NULL);
CREATE INDEX idx_rows_key ON amount_rows(month, subject);
CREATE INDEX idx_rows_table ON amount_rows(table_no);
CREATE INDEX idx_verif_table ON verification_events(table_no, id);
"""


def build_old_db(path: str, tables: int, months: int, subjects: int) -> int:
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    n = 0
    for ti in range(tables):
        table_no = TABLES[ti]
        for mi in range(months):
            for si in range(subjects):
                amount = str(100 * (mi + 1) + si)
                conn.execute(
                    "INSERT INTO amount_rows(table_no, month, subject, amount,"
                    " amount_num, created_at) VALUES (?, ?, ?, ?, ?,"
                    " '2026-01-01 00:00:00')",
                    (table_no, MONTHS[mi], SUBJECTS[si], amount,
                     str(Fraction(amount))),
                )
                n += 1
    conn.commit()
    conn.close()
    return n


def measure(path: str) -> dict:
    conn = sqlite3.connect(path)
    out = {"file_bytes": os.path.getsize(path)}
    for table in ("amount_rows", "subjects"):
        try:
            out[table + "_bytes"] = conn.execute(
                "SELECT COALESCE(SUM(pgsize), 0) FROM dbstat WHERE name = ?",
                (table,)).fetchone()[0]
            out[table + "_rows"] = conn.execute(
                f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        except sqlite3.OperationalError:
            out[table + "_bytes"] = 0
    out["index_bytes"] = conn.execute(
        "SELECT COALESCE(SUM(pgsize), 0) FROM dbstat WHERE name IN"
        " ('idx_rows_key','idx_rows_table','idx_rows_month_subject',"
        "  'uq_rows_table_month_subject','uq_rows_legacy',"
        "  'idx_rows_legacy_month_subject')").fetchone()[0]
    out["total_bytes"] = conn.execute(
        "SELECT COALESCE(SUM(pgsize), 0) FROM dbstat").fetchone()[0]
    out["distinct_subject_text"] = conn.execute(
        "SELECT COUNT(DISTINCT COALESCE(s.name, r.legacy_subject))"
        " FROM amount_rows r LEFT JOIN subjects s ON s.id = r.subject_id"
    ).fetchone()[0] if _has(conn, "subjects") else conn.execute(
        "SELECT COUNT(DISTINCT subject) FROM amount_rows").fetchone()[0]
    out["subject_text_chars"] = conn.execute(
        "SELECT COALESCE(SUM(LENGTH(COALESCE(s.name, r.legacy_subject))), 0)"
        " FROM amount_rows r LEFT JOIN subjects s ON s.id = r.subject_id"
    ).fetchone()[0] if _has(conn, "subjects") else conn.execute(
        "SELECT COALESCE(SUM(LENGTH(subject)), 0) FROM amount_rows"
    ).fetchone()[0]
    if _has(conn, "subjects"):
        out["subject_dict_bytes"] = conn.execute(
            "SELECT COALESCE(SUM(LENGTH(name)), 0) FROM subjects").fetchone()[0]
    conn.close()
    return out


def _has(conn, table):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone())


def detail_rows(path):
    conn = sqlite3.connect(path)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(amount_rows)")]
    if "subject_id" in cols:
        sql = ("SELECT r.table_no, r.month, COALESCE(s.name, r.legacy_subject),"
               " r.amount FROM amount_rows r"
               " LEFT JOIN subjects s ON s.id = r.subject_id")
    else:
        sql = "SELECT table_no, month, subject, amount FROM amount_rows"
    rows = sorted(conn.execute(sql).fetchall())
    conn.close()
    return rows


def main() -> int:
    tables = int(sys.argv[1]) if len(sys.argv) > 1 else 6
    months = int(sys.argv[2]) if len(sys.argv) > 2 else 12
    subjects = int(sys.argv[3]) if len(sys.argv) > 3 else 15
    work = tempfile.mkdtemp(prefix="finance-migrate-bench-")
    old_path = os.path.join(work, "old.db")
    new_path = os.path.join(work, "new.db")
    total = build_old_db(old_path, tables, months, subjects)
    old_detail = detail_rows(old_path)
    shutil.copyfile(old_path, new_path)

    app = create_app({"DB_PATH": new_path, "TESTING": True})
    client = app.test_client()
    batches = 0
    while True:
        with app.app_context():
            legacy = db_module.migration_stats(db_module.get_db())["legacy_rows"]
        if not legacy:
            break
        rv = client.post("/migrate", data={"limit": "500"},
                         follow_redirects=True)
        if rv.status_code != 200 or "本批迁移完成" not in rv.data.decode():
            print("迁移失败", rv.status_code)
            return 1
        batches += 1
    new_detail = detail_rows(new_path)
    with app.app_context():
        before_compact = db_module.storage_stats(db_module.get_db())
    if client.post("/migrate/compact", follow_redirects=True).status_code != 200:
        print("整理失败")
        return 1
    with app.app_context():
        after_compact = db_module.storage_stats(db_module.get_db())
    new_measures = measure(new_path)
    report = {
        "rows": total,
        "batches": batches,
        "detail_rows_identical": old_detail == new_detail,
        "old_distinct_subject_rows": len({r[2] for r in old_detail}),
        "old": measure(old_path),
        "new_before_compact": before_compact,
        "new_after_compact": after_compact,
        "new_measure_after_compact": new_measures,
        "new_file_after_compact": os.path.getsize(new_path),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
