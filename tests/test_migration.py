"""旧库打开、分批迁移、混合读取与回滚测试。"""
import io
import sqlite3
from fractions import Fraction

import pytest

from app import create_app
from app import db as db_module


OLD_SCHEMA = """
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
    unit TEXT,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE upload_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    table_no TEXT NOT NULL,
    rows INTEGER NOT NULL,
    status TEXT NOT NULL,
    message TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_rows_key ON amount_rows(month, subject);
CREATE INDEX idx_rows_table ON amount_rows(table_no);
CREATE INDEX idx_verif_table ON verification_events(table_no, id);
"""

# 旧版 26 行样例：T01/T02/T03 联动，T09 独立。
LEGACY_ROWS = [
    ("T01", "2026-01", "库存现金", "5000"), ("T01", "2026-01", "应收账款", "120000"),
    ("T01", "2026-02", "库存现金", "6200"), ("T01", "2026-02", "应付账款", "0"),
    ("T02", "2026-01", "库存现金", "5"), ("T02", "2026-01", "应收账款", "120"),
    ("T02", "2026-02", "库存现金", "6.2"), ("T02", "2026-02", "应付账款", "0"),
    ("T03", "2026-01", "库存现金", "0.5"), ("T03", "2026-01", "应收账款", "12"),
    ("T03", "2026-02", "库存现金", "0.62"), ("T09", "2026-01", "研发支出", "33.6"),
]


def make_legacy_db(path, rows=LEGACY_ROWS, verified=None):
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    for table_no, month, subject, amount in rows:
        conn.execute(
            "INSERT INTO amount_rows"
            "(table_no, month, subject, amount, amount_num, created_at)"
            " VALUES (?, ?, ?, ?, ?, '2026-01-01 00:00:00')",
            (table_no, month, subject, amount, str(Fraction(amount))),
        )
    for table_no, unit in (verified or {}).items():
        conn.execute(
            "INSERT INTO verification_events(table_no, action, unit, note, created_at)"
            " VALUES (?, 'set', ?, NULL, '2026-01-01 00:00:00')",
            (table_no, unit),
        )
    conn.commit()
    conn.close()


@pytest.fixture()
def legacy_app(tmp_path):
    path = tmp_path / "legacy.db"
    make_legacy_db(str(path), verified={"T09": "千元"})
    app = create_app({"DB_PATH": str(path), "TESTING": True})
    app.config["LEGACY_PATH"] = str(path)
    return app


def _raw(conn, sql, args=()):
    return conn.execute(sql, args).fetchone()


def test_legacy_db_opens_and_serves_without_migration(legacy_app):
    client = legacy_app.test_client()
    assert client.get("/").status_code == 200
    assert client.get("/migrate").status_code == 200
    # 旧库未迁移也能换报、核实、下载
    assert client.get("/download/T01").status_code == 200
    assert client.get("/download/T09").status_code == 200
    with legacy_app.app_context():
        stats = db_module.migration_stats(db_module.get_db())
    assert stats == {"total_rows": 12, "legacy_rows": 12,
                     "normalized_rows": 0, "subjects": 0}


def test_batch_migration_is_500capped_and_resumable(tmp_path):
    path = tmp_path / "many-legacy.db"
    # 构造 700 行旧数据、科目大量重复
    rows = [("T10", f"2026-{i % 12 + 1:02d}", f"科目{i}", str(i + 1))
            for i in range(700)]
    make_legacy_db(str(path), rows=rows)
    app = create_app({"DB_PATH": str(path), "TESTING": True})
    client = app.test_client()

    # 超上限被拒绝，数据不变
    rv = client.post("/migrate", data={"limit": "501"}, follow_redirects=True)
    assert "提交失败" in rv.data.decode()
    with app.app_context():
        assert db_module.migration_stats(db_module.get_db())["legacy_rows"] == 700

    # 第一批 500 行
    rv = client.post("/migrate", data={"limit": "500"}, follow_redirects=True)
    assert "本批迁移完成" in rv.data.decode()
    with app.app_context():
        stats = db_module.migration_stats(db_module.get_db())
    assert stats["legacy_rows"] == 200
    assert stats["normalized_rows"] == 500
    assert stats["subjects"] == 500

    # 模拟重启：新建 app 打开同库，继续迁移剩余 200 行
    app2 = create_app({"DB_PATH": str(path), "TESTING": True})
    client2 = app2.test_client()
    rv = client2.post("/migrate", data={"limit": "500"}, follow_redirects=True)
    assert "剩余待迁移 0" in rv.data.decode()
    with app2.app_context():
        stats = db_module.migration_stats(db_module.get_db())
        assert stats["legacy_rows"] == 0
        assert stats["total_rows"] == 700
        conn = db_module.get_db()
        # 每个科目全称只存一份
        dup = _raw(conn, "SELECT COUNT(*) FROM (SELECT name FROM subjects"
                        " GROUP BY name HAVING COUNT(*) > 1)")
        assert dup[0] == 0
        # 旧行专用索引已删除
        indexes = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        assert "uq_rows_legacy" not in indexes
        assert "idx_rows_legacy_month_subject" not in indexes
        # 索引里只有科目编号
        assert "uq_rows_table_month_subject" in indexes


def test_new_and_legacy_rows_are_checked_together(legacy_app):
    client = legacy_app.test_client()
    # 只迁移 3 行，T01 仍混有新旧行
    client.post("/migrate", data={"limit": "3"}, follow_redirects=True)
    # 迁移期间核实仍可用
    rv = client.post("/verify", data={
        "table_no": "T09", "action": "set", "unit": "万元"},
        follow_redirects=True)
    assert "已登记核实单位" in rv.data.decode()
    assert client.get("/download/T09").status_code == 200
    # T02 整张换报 -> 新行使用科目编号，与 T01 的旧行同月同科目
    t02 = ("会计月,科目,原金额\n"
           "2026-01,库存现金,5\n2026-01,应收账款,120\n"
           "2026-02,库存现金,6.2\n2026-02,应付账款,0\n")
    client.post("/upload", data={
        "table_no": "T02",
        "csv_file": (io.BytesIO(t02.encode()), "t02.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)
    rv = client.get("/download/T01")
    assert rv.status_code == 200
    body = rv.data.decode("utf-8-sig")
    assert "2026-01,库存现金,5000,元,5000" in body
    rv = client.get("/download/T02")
    assert "2026-01,库存现金,5,千元,5000" in rv.data.decode("utf-8-sig")
    rv = client.get("/")
    assert "无解" not in rv.data.decode()


def test_reupload_prevents_replaced_legacy_rows_from_returning(legacy_app):
    client = legacy_app.test_client()
    # T01 有 4 条旧行待迁移
    new_csv = "会计月,科目,原金额\n2026-05,库存现金,1\n"
    client.post("/upload", data={
        "table_no": "T01",
        "csv_file": (io.BytesIO(new_csv.encode()), "t01.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)
    # 全部迁移后，被换报淘汰的旧 T01 行不得复活
    client.post("/migrate", data={"limit": "500"}, follow_redirects=True)
    with legacy_app.app_context():
        conn = db_module.get_db()
        rows = conn.execute(
            "SELECT r.month, s.name FROM amount_rows r"
            " JOIN subjects s ON s.id = r.subject_id WHERE r.table_no='T01'"
        ).fetchall()
        assert [tuple(r) for r in rows] == [("2026-05", "库存现金")]
        assert _raw(conn, "SELECT COUNT(*) FROM amount_rows"
                          " WHERE legacy_subject IS NOT NULL")[0] == 0
        assert _raw(conn, "SELECT COUNT(*) FROM amount_rows"
                          " WHERE table_no='T01'")[0] == 1


def test_failed_batch_rolls_back_and_keeps_serving(legacy_app, monkeypatch):
    client = legacy_app.test_client()
    before = client.get("/download/T01").data
    calls = {"n": 0}
    original = db_module._get_or_create_subject

    def flaky(conn, name, ts):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("模拟写入失败")
        return original(conn, name, ts)

    monkeypatch.setattr(db_module, "_get_or_create_subject", flaky)
    rv = client.post("/migrate", data={"limit": "500"}, follow_redirects=True)
    assert "本批迁移失败" in rv.data.decode()

    with legacy_app.app_context():
        conn = db_module.get_db()
        stats = db_module.migration_stats(conn)
        assert stats["legacy_rows"] == 12  # 整批回滚
        assert stats["subjects"] == 0
        history = db_module.migration_history(conn)
        assert history[0]["status"] == "error"
        assert history[0]["converted"] == 0
    # 仍按上次已提交的报表供数
    assert client.get("/download/T01").data == before
    assert client.get("/download/T09").status_code == 200


def test_details_and_csv_unchanged_by_migration(legacy_app):
    client = legacy_app.test_client()
    detail_before = client.get("/tables/T01").data.decode()
    csv_before = {t: client.get(f"/download/{t}").data
                  for t in ("T01", "T02", "T03", "T09")}

    client.post("/migrate", data={"limit": "2"}, follow_redirects=True)  # 部分迁移
    client.post("/migrate", data={"limit": "500"}, follow_redirects=True)  # 全部迁移

    # 旧行的原文金额仍按原格式展示 / 导出，不丢行不重行
    assert client.get("/tables/T01").data.decode() == detail_before
    for table_no, before in csv_before.items():
        rv = client.get(f"/download/{table_no}")
        assert rv.status_code == 200
        assert rv.data == before
        lines = rv.data.decode("utf-8-sig").strip().splitlines()
        assert len(lines) == 1 + len([r for r in LEGACY_ROWS if r[0] == table_no])


def test_compaction_requires_all_rows_migrated(legacy_app):
    client = legacy_app.test_client()
    rv = client.post("/migrate/compact", follow_redirects=True)
    assert "数据库整理失败" in rv.data.decode()
    client.post("/migrate", data={"limit": "500"}, follow_redirects=True)
    with legacy_app.app_context():
        db_module.get_db().commit()
    rv = client.post("/migrate/compact", follow_redirects=True)
    assert "数据库整理完成" in rv.data.decode()
    assert client.get("/download/T01").status_code == 200


def test_invalid_batch_size_is_rejected(legacy_app):
    client = legacy_app.test_client()
    for bad in ("0", "-1", "abc", "1.5", ""):
        rv = client.post("/migrate", data={"limit": bad}, follow_redirects=True)
        assert rv.status_code == 200
        assert "提交失败" in rv.data.decode(), bad
    with legacy_app.app_context():
        assert db_module.migration_stats(db_module.get_db())["legacy_rows"] == 12


def test_duplicate_subject_names_share_one_dictionary_entry(legacy_app):
    client = legacy_app.test_client()
    client.post("/migrate", data={"limit": "500"}, follow_redirects=True)
    # 换报新表时再次出现同一科目全称/更长的名称
    csv = "会计月,科目,原金额\n2026-06,库存现金,1\n2026-06,研发支出合计,2\n"
    client.post("/upload", data={
        "table_no": "T20",
        "csv_file": (io.BytesIO(csv.encode()), "t20.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)
    with legacy_app.app_context():
        conn = db_module.get_db()
        names = [r["name"] for r in conn.execute("SELECT name FROM subjects ORDER BY name")]
        assert len(names) == len(set(names))
        assert names.count("库存现金") == 1
        assert "研发支出" in names and "研发支出合计" in names
        # 所有金额行都指向真实存在的科目编号
        orphans = conn.execute(
            "SELECT COUNT(*) FROM amount_rows r LEFT JOIN subjects s"
            " ON s.id = r.subject_id WHERE r.subject_id IS NULL"
            " OR (r.subject_id IS NOT NULL AND s.id IS NULL)").fetchone()[0]
        assert orphans == 0


def test_removing_subject_by_reupload_reclaims_dictionary_row(legacy_app):
    client = legacy_app.test_client()
    client.post("/migrate", data={"limit": "500"}, follow_redirects=True)
    with legacy_app.app_context():
        conn = db_module.get_db()
        assert conn.execute(
            "SELECT COUNT(*) FROM subjects WHERE name='研发支出'").fetchone()[0] == 1
    # 换报 T09 后不再出现“研发支出”，字典行应被回收
    csv = "会计月,科目,原金额\n2026-07,管理费用,9\n"
    client.post("/upload", data={
        "table_no": "T09",
        "csv_file": (io.BytesIO(csv.encode()), "t09.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)
    with legacy_app.app_context():
        conn = db_module.get_db()
        assert conn.execute(
            "SELECT COUNT(*) FROM subjects WHERE name='研发支出'").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM subjects WHERE name='管理费用'").fetchone()[0] == 1
