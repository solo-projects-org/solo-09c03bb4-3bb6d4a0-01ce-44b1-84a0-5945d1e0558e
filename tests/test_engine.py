"""判定引擎单元测试。"""
from fractions import Fraction as F

import pytest

from app.engine import UNIT_FACTORS, evaluate


def row(t, m, s, v):
    # 从十进制字符串构造，避免 6.2 之类二进制浮点误差
    return {"table_no": t, "month": m, "subject": s,
            "amount": F(str(v)), "amount_num": str(F(str(v)))}


def test_three_table_chain_is_uniquely_determined():
    # T01(元) / T02(千元) / T03(万元)，元值全部相等
    rows = [
        row("T01", "2026-01", "现金", 5000),
        row("T01", "2026-02", "现金", 6200),
        row("T02", "2026-01", "现金", 5),
        row("T02", "2026-02", "现金", 6.2),
        row("T03", "2026-01", "现金", 0.5),
        row("T03", "2026-02", "现金", 0.62),
    ]
    res = evaluate(rows, {})
    assert len(res.groups) == 1
    g = res.groups[0]
    assert g.status == "determined"
    assert g.units == {"T01": "元", "T02": "千元", "T03": "万元"}
    # 依据中应包含两条换算约束 + 唯一性结论
    assert any("唯一" in b for b in g.basis)


def test_isolated_table_is_undetermined_without_verification():
    rows = [row("T09", "2026-01", "研发", 33.6),
            row("T09", "2026-02", "研发", 41.2)]
    res = evaluate(rows, {})
    g = res.groups[0]
    assert g.status == "undetermined"
    assert len(g.feasible) == 3
    assert "T09" not in res.table_units


def test_isolated_table_verified_becomes_determined():
    rows = [row("T09", "2026-01", "研发", 33.6)]
    res = evaluate(rows, {"T09": "千元"})
    g = res.groups[0]
    assert g.status == "determined"
    assert g.units["T09"] == "千元"
    assert any("人工核实" in b for b in g.basis)


def test_two_table_ratio_1000_is_uniquely_determined():
    # 金额比 1000 => 单位比 0.001，在 {元,千元,万元} 内只有 (元,千元) 一种
    rows = [row("A", "2026-01", "x", 5000),
            row("B", "2026-01", "x", 5)]
    res = evaluate(rows, {})
    g = res.groups[0]
    assert g.status == "determined"
    assert g.units == {"A": "元", "B": "千元"}
    # 人工更正核实单位为冲突值 => 无解
    res2 = evaluate(rows, {"A": "万元"})
    assert res2.groups[0].status == "conflict"


def test_two_table_equal_amounts_allow_three_solutions():
    # 金额相等 => 单位比 1：元/元、千元/千元、万元/万元 三种都可行
    rows = [row("A", "2026-01", "x", 100),
            row("B", "2026-01", "x", 100)]
    res = evaluate(rows, {})
    g = res.groups[0]
    assert g.status == "undetermined"
    assert len(g.feasible) == 3
    # 补录一个核实单位后应唯一
    res2 = evaluate(rows, {"A": "千元"})
    assert res2.groups[0].status == "determined"
    assert res2.table_units == {"A": "千元", "B": "千元"}


def test_both_zero_pair_does_not_transmit_unit():
    rows = [
        row("A", "2026-01", "z", 0),
        row("B", "2026-01", "z", 0),
        row("A", "2026-02", "x", 5000),
        row("B", "2026-02", "x", 5),
    ]
    res = evaluate(rows, {})
    g = res.groups[0]
    zero_edges = [e for e in g.edges if e.both_zero]
    assert len(zero_edges) == 1
    # 两张表仍通过非零关联同组；金额比 1000 => 单位唯一，零值关联不改变结论
    assert g.status == "determined"
    assert g.units == {"A": "元", "B": "千元"}


def test_zero_vs_nonzero_is_hard_conflict():
    rows = [row("A", "2026-01", "x", 100),
            row("B", "2026-01", "x", 0)]
    res = evaluate(rows, {})
    g = res.groups[0]
    assert g.status == "conflict"
    assert any("一边为零" in b for b in g.basis)
    assert res.table_status == {"A": "conflict", "B": "conflict"}


def test_inconsistent_ratios_across_months_is_conflict():
    rows = [
        row("A", "2026-01", "x", 5000), row("B", "2026-01", "x", 5),
        row("A", "2026-02", "x", 7000), row("B", "2026-02", "x", 7.7),
    ]
    res = evaluate(rows, {})
    g = res.groups[0]
    assert g.status == "conflict"
    assert any("单位比不一致" in b for b in g.basis)


def test_verified_unit_conflicting_with_constraint_is_conflict():
    # A/B 是 1000 倍关系，人工说 A=万元 则 B 需十万元，不在允许单位内
    rows = [row("A", "2026-01", "x", 5000),
            row("B", "2026-01", "x", 5)]
    res = evaluate(rows, {"A": "万元"})
    g = res.groups[0]
    assert g.status == "conflict"
    assert any("人工核实" in b for b in g.basis)


def test_correct_verification_on_chain_confirms_determined():
    rows = [
        row("T01", "2026-01", "现金", 5000),
        row("T02", "2026-01", "现金", 5),
        row("T03", "2026-01", "现金", 0.5),
    ]
    res = evaluate(rows, {"T02": "千元"})
    g = res.groups[0]
    assert g.status == "determined"
    assert g.units == {"T01": "元", "T02": "千元", "T03": "万元"}


def test_opposite_signs_are_conflict():
    rows = [row("A", "2026-01", "x", 100),
            row("B", "2026-01", "x", -1)]
    res = evaluate(rows, {})
    assert res.groups[0].status == "conflict"


def test_independent_groups_are_judged_separately():
    # 组1：唯一可定；组2：无解 —— 独立组照常供数
    rows = [
        row("A", "2026-01", "x", 5000), row("B", "2026-01", "x", 5),
        row("C", "2026-01", "y", 100),  row("D", "2026-01", "y", 0),
    ]
    res = evaluate(rows, {"A": "元"})
    status = {g.tables[0]: g.status for g in res.groups}
    assert status["A"] == "determined"
    assert status["C"] == "conflict"
    assert res.table_units.get("A") == "元"
    assert "C" not in res.table_units


def test_unit_factors_consistency():
    assert UNIT_FACTORS["万元"] == 10000


def test_three_way_pair_same_month():
    # 同一月同科目三张表，两两建边
    rows = [
        row("A", "2026-01", "x", 5000),
        row("B", "2026-01", "x", 5),
        row("C", "2026-01", "x", 0.5),
    ]
    res = evaluate(rows, {})
    g = res.groups[0]
    assert g.status == "determined"
    assert g.units == {"A": "元", "B": "千元", "C": "万元"}


def test_negative_amounts_equivalent():
    # 同号负数：-5000 元 = -5 千元，可行
    rows = [row("A", "2026-01", "x", -5000),
            row("B", "2026-01", "x", -5)]
    res = evaluate(rows, {"A": "元"})
    assert res.groups[0].status == "determined"
    assert res.table_units["B"] == "千元"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
