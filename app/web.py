"""Flask 路由：上传换报、单位核实、判定总览、元值 CSV 下载。"""
from __future__ import annotations

import csv
import io
from fractions import Fraction

from flask import (Blueprint, Response, abort, flash, redirect, render_template,
                   request, url_for)

from . import db as db_module
from .csv_utils import (CsvError, fraction_to_decimal, parse_csv,
                        validate_table_no)
from .engine import UNITS, evaluate, convert_to_yuan
bp = Blueprint("web", __name__)


def _eval():
    conn = db_module.get_db()
    return evaluate(db_module.fetch_all_rows(conn),
                    db_module.current_verifications(conn))


# ---------------------------------------------------------------- 总览
@bp.route("/")
def index():
    conn = db_module.get_db()
    result = _eval()
    table_counts = {
        r["table_no"]: r["n"] for r in conn.execute(
            "SELECT table_no, COUNT(*) AS n FROM amount_rows GROUP BY table_no"
        ).fetchall()
    }
    return render_template(
        "index.html",
        result=result,
        table_counts=table_counts,
        verified=db_module.current_verifications(conn),
        uploads=db_module.upload_history(conn)[:10],
    )


# ---------------------------------------------------------------- 上传 / 换报
@bp.route("/upload", methods=["GET", "POST"])
def upload():
    if request.method == "GET":
        conn = db_module.get_db()
        return render_template(
            "upload.html",
            tables=db_module.list_tables(conn),
        )

    conn = db_module.get_db()
    try:
        table_no = validate_table_no(request.form.get("table_no", ""))
        file = request.files.get("csv_file")
        if file is None or not file.filename:
            raise CsvError("请选择 CSV 文件")
        content = file.read()
        rows = parse_csv(content)
    except (CsvError, UnicodeDecodeError) as exc:
        msg = f"提交失败，沿用原数据：{exc}"
        flash(msg, "error")
        # 审计日志：失败也留痕（独立事务，不影响主数据）
        try:
            tn = (request.form.get("table_no") or "").strip()
            db_module.log_upload(conn, tn or "(非法表号)", 0, "error", str(exc))
            conn.commit()
        except Exception:
            conn.rollback()
        return redirect(url_for("web.upload"))

    try:
        with conn:  # 原子事务：任何异常整体回滚，保留旧表数据
            old_count = conn.execute(
                "SELECT COUNT(*) AS n FROM amount_rows WHERE table_no = ?",
                (table_no,),
            ).fetchone()["n"]
            db_module.replace_table(conn, table_no, rows)
            db_module.log_upload(
                conn, table_no, len(rows), "ok",
                ("整张换报" if old_count else "首次上传") + f"，{len(rows)} 行",
            )
    except Exception as exc:  # pragma: no cover - 兜底
        conn.rollback()
        flash(f"提交失败，沿用原数据：{exc}", "error")
        return redirect(url_for("web.upload"))

    flash(f"表 {table_no} 换报成功，共 {len(rows)} 行，已按现行数据重新判定。", "ok")
    return redirect(url_for("web.table_detail", table_no=table_no))


# ---------------------------------------------------------------- 单位核实
@bp.route("/verify", methods=["GET", "POST"])
def verify():
    conn = db_module.get_db()
    if request.method == "GET":
        return render_template(
            "verify.html",
            tables=db_module.list_tables(conn),
            verified=db_module.current_verifications(conn),
            history=db_module.verification_history(conn)[:30],
            units=UNITS,
        )

    table_no = (request.form.get("table_no") or "").strip()
    action = request.form.get("action", "")
    unit = (request.form.get("unit") or "").strip()
    note = (request.form.get("note") or "").strip() or None
    existing = set(db_module.list_tables(conn))
    if table_no not in existing:
        flash("提交失败：表号不存在，请先上传该表。", "error")
        return redirect(url_for("web.verify"))
    try:
        if action == "set":
            if unit not in UNITS:
                raise CsvError("单位必须是 元 / 千元 / 万元 之一")
            with conn:
                db_module.add_verification(conn, table_no, "set", unit, note)
            flash(f"已登记核实单位：{table_no} 全表统一使用「{unit}」，已重新判定。", "ok")
        elif action == "revoke":
            with conn:
                db_module.add_verification(conn, table_no, "revoke", None, note)
            flash(f"已撤销 {table_no} 的核实单位，已重新判定。", "ok")
        else:
            raise CsvError("未知操作")
    except CsvError as exc:
        flash(f"提交失败，沿用原核实记录：{exc}", "error")
    return redirect(url_for("web.verify"))


# ---------------------------------------------------------------- 科目归一化迁移
@bp.route("/migrate", methods=["GET", "POST"])
def migrate():
    conn = db_module.get_db()
    if request.method == "GET":
        return render_template(
            "migrate.html",
            stats=db_module.migration_stats(conn),
            storage=db_module.storage_stats(conn),
            batches=db_module.migration_history(conn),
            max_batch=db_module.MAX_MIGRATION_BATCH,
        )

    raw = (request.form.get("limit") or "").strip()
    try:
        limit = int(raw)
    except ValueError:
        flash("提交失败，沿用原有数据：单批行数必须是整数。", "error")
        return redirect(url_for("web.migrate"))
    if not 1 <= limit <= db_module.MAX_MIGRATION_BATCH:
        flash(
            f"提交失败，沿用原有数据：单批行数须在 1-{db_module.MAX_MIGRATION_BATCH} 之间。",
            "error",
        )
        return redirect(url_for("web.migrate"))

    try:
        result = db_module.migrate_legacy_batch(conn, limit)
    except Exception as exc:
        conn.rollback()
        flash(f"本批迁移失败，已回滚；仍按上次已提交的报表与核实记录供数：{exc}",
              "error")
        return redirect(url_for("web.migrate"))

    if result.converted == 0:
        flash("没有待迁移的旧金额行。", "ok")
    else:
        flash(
            f"本批迁移完成：旧金额行 {result.converted} 条改用科目编号，"
            f"新增科目全称 {result.subjects_added} 个，"
            f"剩余待迁移 {result.remaining} 条。",
            "ok",
        )
    return redirect(url_for("web.migrate"))


@bp.route("/migrate/compact", methods=["POST"])
def compact():
    conn = db_module.get_db()
    try:
        db_module.compact_database(conn)
    except Exception as exc:
        conn.rollback()
        flash(f"数据库整理失败，原有数据不变：{exc}", "error")
        return redirect(url_for("web.migrate"))
    flash("数据库整理完成，已回收迁移过程中留下的空闲页。", "ok")
    return redirect(url_for("web.migrate"))


# ---------------------------------------------------------------- 表详情
@bp.route("/tables/<table_no>")
def table_detail(table_no):
    conn = db_module.get_db()
    if table_no not in db_module.list_tables(conn):
        abort(404)
    result = _eval()
    rows = db_module.fetch_table_rows(conn, table_no)
    group = result.groups[result.table_group[table_no] - 1]
    unit = result.table_units.get(table_no)
    return render_template(
        "table.html",
        table_no=table_no,
        rows=rows,
        group=group,
        status=result.table_status[table_no],
        unit=unit,
        basis=result.table_basis[table_no],
        verified=db_module.current_verifications(conn).get(table_no),
        fraction_to_decimal=fraction_to_decimal,
        Fraction=Fraction,
    )


# ---------------------------------------------------------------- 下载（按现行数据重新判定）
@bp.route("/download/<table_no>")
def download(table_no):
    conn = db_module.get_db()
    if table_no not in db_module.list_tables(conn):
        abort(404)
    result = _eval()
    status = result.table_status.get(table_no)
    if status != "determined":
        flash(
            f"表 {table_no} 当前为「{_status_label(status)}」状态，单位未唯一确定，"
            "不予供数。请先处理表组依据中的问题或补录核实单位。",
            "error",
        )
        return redirect(url_for("web.table_detail", table_no=table_no))

    unit = result.table_units[table_no]
    factor = {"元": 1, "千元": 1000, "万元": 10000}[unit]
    rows = db_module.fetch_table_rows(conn, table_no)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["会计月", "科目", "原金额", "原表单位", "元值"])
    for r in rows:
        amount = Fraction(r["amount_num"])
        writer.writerow([
            r["month"], r["subject"], r["amount"], unit,
            fraction_to_decimal(convert_to_yuan(amount, unit)),
        ])
    data = buf.getvalue().encode("utf-8-sig")
    fname = f"{table_no}_yuan.csv"
    return Response(
        data,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 f"attachment; filename*=UTF-8''{fname}"},
    )


def _status_label(status: str) -> str:
    return {"determined": "可下载", "undetermined": "待核实",
            "conflict": "无解停供"}.get(status, status)
