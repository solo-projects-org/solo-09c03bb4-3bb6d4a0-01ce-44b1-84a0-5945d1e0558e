"""SQLite 持久层：科目字典、金额行、核实单位事件、上传与迁移审计。

科目全称在 ``subjects`` 中只保存一份；金额行通过 ``subject_id`` 引用。
旧库的金额行先保留 ``legacy_subject`` 原文，由网页分批迁移到 ``subject_id``；
迁移期间两类行都能被同一套判定/导出逻辑读取。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from flask import Flask, current_app, g


MAX_MIGRATION_BATCH = 500

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subjects (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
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

CREATE TABLE IF NOT EXISTS migration_batches (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    requested      INTEGER NOT NULL,    -- 本批要求迁移的行数（<= 500）
    converted      INTEGER NOT NULL,    -- 实际提交的行数，失败时为 0
    subjects_added INTEGER NOT NULL,    -- 本批新建的科目全称数
    remaining      INTEGER NOT NULL,    -- 提交后仍待迁移的旧行数
    status         TEXT NOT NULL CHECK (status IN ('ok', 'error')),
    message        TEXT,
    created_at     TEXT NOT NULL
);
"""

# 新表：金额行只引用科目编号。legacy_subject 只服务于尚未迁移的旧行；
# 两者恰有一个非空，避免出现既无编号又无原文的悬空行。
AMOUNT_ROWS_SCHEMA = """
CREATE TABLE IF NOT EXISTS amount_rows (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    table_no       TEXT NOT NULL,
    month          TEXT NOT NULL,
    subject_id     INTEGER REFERENCES subjects(id) ON DELETE RESTRICT,
    legacy_subject TEXT,
    amount         TEXT NOT NULL,           -- 原金额，按字符串精确保存
    amount_num     TEXT NOT NULL,           -- Fraction 精确值（numerator/denominator）
    created_at     TEXT NOT NULL,
    CHECK ((subject_id IS NULL) <> (legacy_subject IS NULL))
)
"""

# subject_id 为 NULL 的旧行不受唯一约束影响（SQLite 唯一索引允许多个 NULL），
# 迁移后的行则按 (表号, 会计月, 科目编号) 唯一；索引中只出现整数编号。
NORMAL_INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_rows_table_month_subject
    ON amount_rows(table_no, month, subject_id);
CREATE INDEX IF NOT EXISTS idx_rows_month_subject
    ON amount_rows(month, subject_id);
"""

# 迁移期间兜底旧行的唯一性；全部迁完后丢弃，进一步减少索引占用。
LEGACY_INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_rows_legacy
    ON amount_rows(table_no, month, legacy_subject)
    WHERE legacy_subject IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_rows_legacy_month_subject
    ON amount_rows(month, legacy_subject)
    WHERE legacy_subject IS NOT NULL;
"""

SUBJECT_EXPR = "COALESCE(s.name, r.legacy_subject)"


class MigrationError(RuntimeError):
    """单批迁移无法安全提交（例如新旧行撞同月同科目）。"""


@dataclass
class MigrationResult:
    converted: int
    subjects_added: int
    remaining: int


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        path = current_app.config["DB_PATH"]
        conn = sqlite3.connect(path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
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
        conn = get_db()
        conn.executescript(SCHEMA)
        _ensure_amount_rows_schema(conn)
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('schema_version', '2')"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        conn.commit()


# ---------------------------------------------------------------- schema / 旧库
def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]


def _ensure_amount_rows_schema(conn: sqlite3.Connection) -> None:
    """创建新表；遇到只有 subject 文本列的旧库时原地重建为可混合迁移的表。"""
    cols = _columns(conn, "amount_rows")
    if not cols:
        conn.execute(AMOUNT_ROWS_SCHEMA)
    elif "subject_id" not in cols:
        if "subject" not in cols:
            raise RuntimeError("amount_rows 结构无法识别，拒绝启动以免损坏数据")
        _rebuild_legacy_amount_rows(conn)
    elif "legacy_subject" not in cols:  # 兼容已归一但缺迁移占位列的库
        conn.execute("ALTER TABLE amount_rows ADD COLUMN legacy_subject TEXT")

    conn.executescript(NORMAL_INDEXES)
    if _count_legacy_rows(conn):
        conn.executescript(LEGACY_INDEXES)
    else:
        _drop_legacy_indexes(conn)
    conn.commit()


def _rebuild_legacy_amount_rows(conn: sqlite3.Connection) -> None:
    """把旧版 amount_rows(subject TEXT) 原地转成新结构，数据一行不少。

    旧行原封不动地进入 legacy_subject，尚未做科目归一化；这样旧库一打开就能
    继续查询、换报、核实和下载，而真正把旧行与科目编号关联起来仍由网页分批完成。
    """
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 旧索引随旧表一起消失（RENAME 后索引仍挂在 amount_rows_old 上）。
        conn.execute("ALTER TABLE amount_rows RENAME TO amount_rows_old")
        conn.execute(AMOUNT_ROWS_SCHEMA)
        conn.execute(
            "INSERT INTO amount_rows"
            "(id, table_no, month, subject_id, legacy_subject, amount, amount_num, created_at)"
            " SELECT id, table_no, month, NULL, subject, amount, amount_num, created_at"
            " FROM amount_rows_old"
        )
        conn.execute("DROP TABLE amount_rows_old")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _count_legacy_rows(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS n FROM amount_rows WHERE legacy_subject IS NOT NULL"
    ).fetchone()["n"]


def _drop_legacy_indexes(conn: sqlite3.Connection) -> None:
    conn.execute("DROP INDEX IF EXISTS uq_rows_legacy")
    conn.execute("DROP INDEX IF EXISTS idx_rows_legacy_month_subject")


# ---------------------------------------------------------------- 数据访问
def _get_or_create_subject(conn: sqlite3.Connection, name: str, ts: str) -> tuple[int, bool]:
    row = conn.execute("SELECT id FROM subjects WHERE name = ?", (name,)).fetchone()
    if row is not None:
        return int(row["id"]), False
    cur = conn.execute(
        "INSERT INTO subjects(name, created_at) VALUES (?, ?)", (name, ts)
    )
    return int(cur.lastrowid), True


def _prune_unused_subjects(conn: sqlite3.Connection) -> None:
    conn.execute(
        "DELETE FROM subjects WHERE id NOT IN ("
        " SELECT subject_id FROM amount_rows WHERE subject_id IS NOT NULL)"
    )


def replace_table(conn: sqlite3.Connection, table_no: str, rows: list[dict]) -> None:
    """整张换报：在一个事务内先清后插，失败回滚则沿用原数据。

    新写入的行直接使用科目编号；被本次换报淘汰的旧行一并删除，因此之后
    继续分批迁移时不会再遇到这些行。
    """
    ts = now_str()
    conn.execute("DELETE FROM amount_rows WHERE table_no = ?", (table_no,))
    subject_ids: dict[str, int] = {}
    for r in rows:
        name = r["subject"]
        if name not in subject_ids:
            subject_ids[name], _ = _get_or_create_subject(conn, name, ts)
    conn.executemany(
        "INSERT INTO amount_rows"
        "(table_no, month, subject_id, legacy_subject, amount, amount_num, created_at)"
        " VALUES (?, ?, ?, NULL, ?, ?, ?)",
        [(table_no, r["month"], subject_ids[r["subject"]], r["amount_raw"],
          str(r["amount"]), ts) for r in rows],
    )
    # 已不再被任何金额行引用的科目全称立即回收，避免换报后留下无主文本。
    _prune_unused_subjects(conn)


def log_upload(conn: sqlite3.Connection, table_no: str, rows: int,
               status: str, message: str) -> None:
    conn.execute(
        "INSERT INTO upload_log(table_no, rows, status, message, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (table_no, rows, status, message, now_str()),
    )


def fetch_all_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """新旧行合并读取；subject 始终返回完整科目名，不改变调用方接口。"""
    return conn.execute(
        f"SELECT r.table_no, r.month, {SUBJECT_EXPR} AS subject,"
        " r.amount, r.amount_num"
        " FROM amount_rows r LEFT JOIN subjects s ON s.id = r.subject_id"
        " ORDER BY r.table_no, r.month, subject"
    ).fetchall()


def fetch_table_rows(conn: sqlite3.Connection, table_no: str) -> list[sqlite3.Row]:
    return conn.execute(
        f"SELECT r.month, {SUBJECT_EXPR} AS subject, r.amount, r.amount_num"
        " FROM amount_rows r LEFT JOIN subjects s ON s.id = r.subject_id"
        " WHERE r.table_no = ? ORDER BY r.month, subject", (table_no,)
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


# ---------------------------------------------------------------- 科目归一化迁移
def migration_stats(conn: sqlite3.Connection) -> dict[str, int]:
    row = conn.execute(
        "SELECT COUNT(*) AS total,"
        " COALESCE(SUM(CASE WHEN legacy_subject IS NOT NULL THEN 1 ELSE 0 END), 0)"
        " AS legacy FROM amount_rows"
    ).fetchone()
    subjects = conn.execute("SELECT COUNT(*) AS n FROM subjects").fetchone()["n"]
    return {
        "total_rows": int(row["total"]),
        "legacy_rows": int(row["legacy"]),
        "normalized_rows": int(row["total"]) - int(row["legacy"]),
        "subjects": int(subjects),
    }


def migration_history(conn: sqlite3.Connection, limit: int = 30):
    return conn.execute(
        "SELECT * FROM migration_batches ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()


def storage_stats(conn: sqlite3.Connection) -> dict[str, int]:
    """数据库文件与金额/科目相关对象的占用（字节）。

    dbstat 在未启用时返回 0；文件大小始终可用。
    """
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    page_count = conn.execute("PRAGMA page_count").fetchone()[0]
    stats = {"file_bytes": int(page_size * page_count),
             "rows_bytes": 0, "subject_bytes": 0, "index_bytes": 0}
    try:
        by_name = {
            r["name"]: int(r["bytes"])
            for r in conn.execute(
                "SELECT name, SUM(pgsize) AS bytes FROM dbstat GROUP BY name"
            ).fetchall()
        }
    except sqlite3.OperationalError:
        return stats
    row_objects = {"amount_rows"}
    subject_objects = {"subjects", "sqlite_autoindex_subjects_1"}
    index_objects = {
        "uq_rows_table_month_subject", "idx_rows_month_subject",
        "uq_rows_legacy", "idx_rows_legacy_month_subject",
        "idx_rows_key", "idx_rows_table",
        "sqlite_autoindex_amount_rows_1", "sqlite_autoindex_amount_rows_2",
    }
    stats["rows_bytes"] = sum(v for k, v in by_name.items() if k in row_objects)
    stats["subject_bytes"] = sum(v for k, v in by_name.items()
                                 if k in subject_objects)
    stats["index_bytes"] = sum(v for k, v in by_name.items()
                               if k in index_objects)
    return stats


def compact_database(conn: sqlite3.Connection) -> None:
    """全部旧行迁移后整理数据库文件，回收 UPDATE 留下的空闲页。

    VACUUM 不能在事务内执行，且会重写整个库；只在没有待迁移旧行时允许，
    调用方负责把失败反馈给用户（库内容不会因此改变）。
    """
    if _count_legacy_rows(conn):
        raise MigrationError("仍有待迁移的旧金额行，暂不整理数据库")
    if conn.in_transaction:
        conn.commit()
    # WAL 模式下 VACUUM 的重写内容先落在 WAL 里，截断检查点后文件才真正缩小。
    conn.execute("VACUUM")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _log_migration(conn: sqlite3.Connection, requested: int, converted: int,
                   subjects_added: int, remaining: int, status: str,
                   message: str | None) -> None:
    conn.execute(
        "INSERT INTO migration_batches"
        "(requested, converted, subjects_added, remaining, status, message, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (requested, converted, subjects_added, remaining, status, message, now_str()),
    )


def migrate_legacy_batch(conn: sqlite3.Connection,
                         limit: int = MAX_MIGRATION_BATCH) -> MigrationResult:
    """把至多 ``limit``（硬上限 500）条旧行的科目文本换成科目编号。

    整批在一个写事务内完成：任一行冲突或写入失败都会整批回滚，页面上仍按
    上一次已提交的报表和核实记录供数。提交后未迁移行数自然减少，重启后
    继续从剩余行迁移即可，无需另存进度游标。
    """
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise ValueError("单批行数必须是整数")
    if limit < 1:
        raise ValueError("单批行数必须大于 0")
    if limit > MAX_MIGRATION_BATCH:
        raise ValueError(f"单批最多迁移 {MAX_MIGRATION_BATCH} 条旧金额行")

    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    converted = 0
    subjects_added = 0
    try:
        batch = conn.execute(
            "SELECT id, table_no, month, legacy_subject FROM amount_rows"
            " WHERE legacy_subject IS NOT NULL ORDER BY id LIMIT ?", (limit,)
        ).fetchall()
        if not batch:
            conn.rollback()
            return MigrationResult(0, 0, 0)

        subject_ids: dict[str, int] = {}
        for r in batch:
            name = r["legacy_subject"]
            sid = subject_ids.get(name)
            if sid is None:
                sid, created = _get_or_create_subject(conn, name, now_str())
                subject_ids[name] = sid
                if created:
                    subjects_added += 1
            clash = conn.execute(
                "SELECT id FROM amount_rows WHERE table_no = ? AND month = ?"
                " AND subject_id = ? LIMIT 1",
                (r["table_no"], r["month"], sid),
            ).fetchone()
            if clash is not None:
                raise MigrationError(
                    f"旧行 #{r['id']}（{r['table_no']} / {r['month']} / "
                    f"{name}）与已归一化的同月同科目行冲突，本批已回滚"
                )
            cur = conn.execute(
                "UPDATE amount_rows SET subject_id = ?, legacy_subject = NULL"
                " WHERE id = ? AND legacy_subject IS NOT NULL",
                (sid, r["id"]),
            )
            if cur.rowcount != 1:
                raise MigrationError(
                    f"旧行 #{r['id']} 已不存在或已被迁移，本批已回滚"
                )
            converted += 1

        remaining = _count_legacy_rows(conn)
        if remaining == 0:
            _drop_legacy_indexes(conn)
        _log_migration(
            conn, limit, converted, subjects_added, remaining, "ok",
            f"本批迁移 {converted} 行，新增科目 {subjects_added} 个",
        )
        conn.commit()
        return MigrationResult(converted, subjects_added, remaining)
    except Exception as exc:
        conn.rollback()
        # 失败审计用独立事务写入；即使它失败也不能覆盖原始异常或改动业务数据。
        try:
            remaining = _count_legacy_rows(conn)
            _log_migration(conn, limit, 0, 0, remaining, "error", str(exc)[:500])
            conn.commit()
        except Exception:
            conn.rollback()
        raise
