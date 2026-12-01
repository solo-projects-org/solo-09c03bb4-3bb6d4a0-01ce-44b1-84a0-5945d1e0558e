"""播种示范数据：把 samples/ 下的样例 CSV 灌入空库。

用法：python -m app.seed [samples_dir]
仅在 amount_rows 为空时执行，避免覆盖已有数据。
"""
from __future__ import annotations

import os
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


def seed(samples_dir: str) -> None:
    app = create_app()
    with app.app_context():
        conn = get_db()
        if conn.execute("SELECT COUNT(*) AS n FROM amount_rows").fetchone()["n"]:
            print("数据库已有数据，跳过播种。")
            return
        for table_no, fname in SEED_FILES:
            path = os.path.join(samples_dir, fname)
            with open(path, "rb") as fh:
                rows = parse_csv(fh.read())
            replace_table(conn, table_no, rows)
            log_upload(conn, table_no, len(rows), "ok", f"播种初始化，{len(rows)} 行")
            print(f"已播种 {table_no} <- {fname}（{len(rows)} 行）")
        conn.commit()


if __name__ == "__main__":
    base = sys.argv[1] if len(sys.argv) > 1 else \
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "samples")
    seed(base)
