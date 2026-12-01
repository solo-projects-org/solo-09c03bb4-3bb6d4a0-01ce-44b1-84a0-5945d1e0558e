"""Web 层功能测试（Flask test client + 临时 SQLite）。"""
import io
import sqlite3

import pytest

from app import create_app
from app.csv_utils import fraction_to_decimal
from fractions import Fraction


T01 = ("会计月,科目,原金额\n"
       "2026-01,库存现金,5000\n"
       "2026-01,应收账款,120000\n"
       "2026-02,库存现金,6200\n"
       "2026-02,应付账款,0\n")
T02 = ("会计月,科目,原金额\n"
       "2026-01,库存现金,5\n"
       "2026-01,应收账款,120\n"
       "2026-02,库存现金,6.2\n"
       "2026-02,应付账款,0\n")
T09 = "会计月,科目,原金额\n2026-01,研发支出,33.6\n"
BAD_MONTH = "会计月,科目,原金额\n2026/01,库存现金,5000\n"
DUP_KEY = "会计月,科目,原金额\n2026-01,库存现金,5000\n2026-01,库存现金,1\n"


@pytest.fixture()
def app(tmp_path):
    app = create_app({"DB_PATH": str(tmp_path / "test.db"),
                      "TESTING": True})
    yield app


@pytest.fixture()
def client(app):
    return app.test_client()


def upload(client, table_no, text):
    return client.post(
        "/upload",
        data={"table_no": table_no,
              "csv_file": (io.BytesIO(text.encode("utf-8")), "f.csv")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )


def test_pages_render_empty(client):
    for path in ("/", "/upload", "/verify"):
        rv = client.get(path)
        assert rv.status_code == 200


def test_full_flow_upload_determine_verify_download(client, app):
    assert upload(client, "T01", T01).status_code == 200
    assert upload(client, "T02", T02).status_code == 200
    rv = client.get("/")
    assert rv.status_code == 200
    # 金额比 1000，单位组合在 元/千元/万元 内唯一 => 直接可下载
    rv = client.get("/download/T01", follow_redirects=False)
    assert rv.status_code == 200

    # 人工核实 T01=元，与约束一致，判定不变
    rv = client.post("/verify", data={
        "table_no": "T01", "action": "set", "unit": "元",
        "note": "查档案",
    }, follow_redirects=True)
    assert rv.status_code == 200

    rv = client.get("/download/T01")
    assert rv.status_code == 200
    body = rv.data.decode("utf-8-sig")
    assert "原表单位" in body and "元值" in body
    # 5000 元 => 元值 5000
    assert "2026-01,库存现金,5000,元,5000" in body
    assert "120000,元,120000" in body

    rv = client.get("/download/T02")
    body2 = rv.data.decode("utf-8-sig")
    # 5 千元 => 5000 元
    assert "2026-01,库存现金,5,千元,5000" in body2
    # 两边均为零的记录照常输出，但不参与单位判定
    assert "2026-02,应付账款,0,千元,0" in body2


def test_undetermined_group_needs_verification(client):
    # 两张表同月同科目金额完全相同 => 单位比 1，三种组合都可行
    a = "会计月,科目,原金额\n2026-01,x,100\n"
    b = "会计月,科目,原金额\n2026-01,x,100\n"
    upload(client, "TA", a)
    upload(client, "TB", b)
    assert client.get("/download/TA").status_code == 302
    client.post("/verify", data={"table_no": "TA", "action": "set",
                                 "unit": "万元"}, follow_redirects=True)
    rv = client.get("/download/TB")
    assert rv.status_code == 200
    assert "100,万元,1000000" in rv.data.decode("utf-8-sig")


def test_replace_table_and_failure_keeps_old_data(client, app):
    upload(client, "T01", T01)
    # 非法月份 => 拒绝，沿用原数据
    rv = upload(client, "T01", BAD_MONTH)
    assert "提交失败" in rv.data.decode()
    with app.app_context():
        conn = sqlite3.connect(app.config["DB_PATH"])
        n = conn.execute("SELECT COUNT(*) FROM amount_rows WHERE table_no='T01'").fetchone()[0]
        assert n == 4  # 旧的 4 行仍在
        conn.close()

    # 同月同科目重复 => 拒绝
    rv = upload(client, "T01", DUP_KEY)
    assert "同月同科目重复" in rv.data.decode()

    # 合法换报 => 新数据生效
    new_csv = "会计月,科目,原金额\n2026-03,库存现金,7\n"
    upload(client, "T01", new_csv)
    with app.app_context():
        conn = sqlite3.connect(app.config["DB_PATH"])
        rows = conn.execute(
            "SELECT r.month, s.name FROM amount_rows r"
            " JOIN subjects s ON s.id = r.subject_id"
            " WHERE r.table_no='T01'").fetchall()
        assert rows == [("2026-03", "库存现金")]
        conn.close()


def test_verify_correct_revoke_and_bad_unit(client):
    upload(client, "T09", T09)
    # 未核实独立表：下载拦截
    assert client.get("/download/T09").status_code == 302
    # 非法单位
    rv = client.post("/verify", data={
        "table_no": "T09", "action": "set", "unit": "亿元"},
        follow_redirects=True)
    assert "提交失败" in rv.data.decode()
    # 正确核实
    client.post("/verify", data={
        "table_no": "T09", "action": "set", "unit": "千元"},
        follow_redirects=True)
    rv = client.get("/download/T09")
    assert rv.status_code == 200
    assert "33.6,千元,33600" in rv.data.decode("utf-8-sig")
    # 撤销 => 回到待核实，下载再次被拦
    client.post("/verify", data={
        "table_no": "T09", "action": "revoke"}, follow_redirects=True)
    assert client.get("/download/T09").status_code == 302


def test_conflict_group_blocks_all_but_independent_group_supplies(client):
    # T01/T02 同组、可唯一（核实后）
    upload(client, "T01", T01)
    upload(client, "T02", T02)
    client.post("/verify", data={"table_no": "T01", "action": "set",
                                 "unit": "元"}, follow_redirects=True)
    # T09 独立，核实后供数
    upload(client, "T09", T09)
    client.post("/verify", data={"table_no": "T09", "action": "set",
                                 "unit": "千元"}, follow_redirects=True)
    assert client.get("/download/T01").status_code == 200
    assert client.get("/download/T09").status_code == 200

    # 换报 T01 制造零/非零冲突 => 整组停供
    bad = ("会计月,科目,原金额\n"
           "2026-01,库存现金,5000\n"
           "2026-01,应收账款,120000\n"
           "2026-02,库存现金,6200\n"
           "2026-02,应付账款,999\n")
    upload(client, "T01", bad)
    assert client.get("/download/T01").status_code == 302
    assert client.get("/download/T02").status_code == 302  # 同组连坐
    assert client.get("/download/T09").status_code == 200  # 独立组照常
    rv = client.get("/")
    assert "无解" in rv.data.decode()


def test_bad_table_no_rejected(client):
    rv = upload(client, "坏表号", T09)
    assert "提交失败" in rv.data.decode()


def test_missing_header_rejected(client):
    rv = upload(client, "T01", "月份,科目,金额\n2026-01,x,1\n")
    assert "缺少表头列" in rv.data.decode()


def test_verify_nonexistent_table_rejected(client):
    rv = client.post("/verify", data={
        "table_no": "NOPE", "action": "set", "unit": "元"},
        follow_redirects=True)
    assert "表号不存在" in rv.data.decode()


def test_404_for_unknown_table(client):
    assert client.get("/tables/NOPE").status_code == 404
    assert client.get("/download/NOPE").status_code == 404


def test_fraction_decimal_conversion():
    assert fraction_to_decimal(Fraction("1/8")) == "0.125"
    assert fraction_to_decimal(Fraction("-3.20")) == "-3.2"
    assert fraction_to_decimal(Fraction(0)) == "0"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
