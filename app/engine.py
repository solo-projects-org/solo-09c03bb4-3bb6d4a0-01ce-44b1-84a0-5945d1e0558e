"""金额单位校核判定引擎。

规则
----
1. 同一企业、同一会计口径下，每张表统一使用 元 / 千元 / 万元 中的一种。
2. 两张表存在同月同科目记录时，换算后的元值必须相等：
       amount_a * unit_a = amount_b * unit_b
   两边均为 0 的记录不构成单位约束（不传递单位）。
3. 一张表的所有关联表构成一个表组（同月同科目关系图的连通分量）。
4. 表组内单位只有唯一一种可行取值时，才能放行元值 CSV 下载，并列出依据；
   - 无解（约束矛盾 / 核实单位与换算约束冲突）：整组停供，列出冲突依据；
   - 多解（单位无法唯一确定）：整组暂不供数，列出可行组合，等待人工核实。
5. 独立表（与任何表都没有同月同科目关系）：已核实单位即唯一，可下载；
   未核实时三种单位都可行，暂不供数。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Iterable

from .csv_utils import fraction_to_decimal

UNIT_FACTORS: dict[str, int] = {"元": 1, "千元": 1000, "万元": 10000}
UNITS = tuple(UNIT_FACTORS.keys())


@dataclass
class Row:
    table_no: str
    month: str
    subject: str
    amount: Fraction


@dataclass
class Edge:
    table_a: str
    table_b: str
    month: str
    subject: str
    amount_a: Fraction
    amount_b: Fraction
    ratio: Fraction          # unit_a / unit_b = amount_b / amount_a
    both_zero: bool = False
    conflict: bool = False   # 零/非零、符号相反对不上的硬冲突边


@dataclass
class Group:
    group_no: int
    tables: list[str]
    status: str              # determined / undetermined / conflict
    units: dict[str, str] = field(default_factory=dict)
    basis: list[str] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    feasible: list[dict[str, str]] = field(default_factory=list)


@dataclass
class EvalResult:
    groups: list[Group]
    table_group: dict[str, int]
    table_status: dict[str, str]
    table_units: dict[str, str]
    table_basis: dict[str, list[str]]


def _rows_from_db(raw_rows: Iterable) -> list[Row]:
    rows = []
    for r in raw_rows:
        rows.append(Row(
            table_no=r["table_no"], month=r["month"], subject=r["subject"],
            amount=Fraction(r["amount_num"]),
        ))
    return rows


def _fmt_pair_key(month: str, subject: str) -> str:
    return f"{month} / {subject}"


def evaluate(raw_rows: Iterable, verified: dict[str, str]) -> EvalResult:
    rows = _rows_from_db(raw_rows)
    tables = sorted({r.table_no for r in rows})

    # 1) 同月同科目建边 -----------------------------------------------------
    index: dict[tuple[str, str], list[Row]] = {}
    for r in rows:
        index.setdefault((r.month, r.subject), []).append(r)

    edges: list[Edge] = []
    edge_map: dict[tuple[str, str], Edge] = {}
    pair_problems: list[str] = []
    conflict_pairs: set[tuple[str, str]] = set()

    for (month, subject), grp in sorted(index.items()):
        by_table = {r.table_no: r for r in grp}
        tlist = sorted(by_table)
        for i in range(len(tlist)):
            for j in range(i + 1, len(tlist)):
                ta, tb = tlist[i], tlist[j]
                ra, rb = by_table[ta], by_table[tb]
                key = (ta, tb)
                if ra.amount == 0 and rb.amount == 0:
                    # 两边均为零：不传递单位
                    edges.append(Edge(ta, tb, month, subject,
                                      ra.amount, rb.amount, Fraction(0),
                                      both_zero=True))
                    continue
                if ra.amount == 0 or rb.amount == 0:
                    conflict_pairs.add(key)
                    pair_problems.append(
                        f"{_fmt_pair_key(month, subject)}：{ta} 原金额 "
                        f"{fraction_to_decimal(ra.amount)} 与 {tb} 原金额 "
                        f"{fraction_to_decimal(rb.amount)} 一边为零、一边非零，"
                        "任何单位换算都不可能相等"
                    )
                    edges.append(Edge(ta, tb, month, subject, ra.amount,
                                      rb.amount, Fraction(0), conflict=True))
                    continue
                if ra.amount * rb.amount < 0:
                    conflict_pairs.add(key)
                    pair_problems.append(
                        f"{_fmt_pair_key(month, subject)}：{ta} 原金额 "
                        f"{fraction_to_decimal(ra.amount)} 与 {tb} 原金额 "
                        f"{fraction_to_decimal(rb.amount)} 符号相反，"
                        "正数单位换算无法相等"
                    )
                    edges.append(Edge(ta, tb, month, subject, ra.amount,
                                      rb.amount, Fraction(0), conflict=True))
                    continue
                ratio = rb.amount / ra.amount          # unit_a / unit_b
                if key in edge_map:
                    if edge_map[key].ratio != ratio:
                        conflict_pairs.add(key)
                        old = edge_map[key]
                        pair_problems.append(
                            f"{_fmt_pair_key(old.month, old.subject)} 与 "
                            f"{_fmt_pair_key(month, subject)} 对 {ta}/{tb} "
                            f"推出的单位比不一致：{_ratio_str(old.ratio)} vs "
                            f"{_ratio_str(ratio)}"
                        )
                    else:
                        # 同样的约束再次出现，保留一条边即可，零边另计
                        pass
                    continue
                e = Edge(ta, tb, month, subject, ra.amount, rb.amount, ratio)
                edge_map[key] = e
                edges.append(e)

    # 2) 并查集建表组（含全部表，孤立表自成一组） ---------------------------
    parent = {t: t for t in tables}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        parent[find(a)] = find(b)

    for e in edges:
        union(e.table_a, e.table_b)

    comp: dict[str, list[str]] = {}
    for t in tables:
        comp.setdefault(find(t), []).append(t)

    adj: dict[str, list[Edge]] = {t: [] for t in tables}
    for e in edges:
        if not e.both_zero and not e.conflict:
            adj[e.table_a].append(e)
            adj[e.table_b].append(e)

    groups: list[Group] = []
    table_group: dict[str, int] = {}
    table_status: dict[str, str] = {}
    table_units: dict[str, str] = {}
    table_basis: dict[str, list[str]] = {}

    for gi, (_, members) in enumerate(sorted(comp.items(),
                                             key=lambda kv: sorted(kv[1])[0]), start=1):
        members = sorted(members)
        for t in members:
            table_group[t] = gi

        comp_edges = [e for e in edges
                      if e.table_a in members and e.table_b in members]
        group = Group(group_no=gi, tables=members, status="undetermined",
                      edges=comp_edges)

        # 结构性矛盾（零/非零、符号、比率不一致）
        structural_bad = any(
            (e.table_a, e.table_b) in conflict_pairs for e in comp_edges
        )
        if structural_bad:
            group.status = "conflict"
            group.basis = [p for p in pair_problems
                           if any(t in p for t in members)]
            _record(group, table_status, table_units, table_basis)
            groups.append(group)
            continue

        # 3) 比率传播：枚举根表的三种单位 -----------------------------------
        root = members[0]
        structural: list[dict[str, Fraction]] = []
        propagation_conflict = False
        conflict_msg = ""
        for root_unit in UNITS:
            fac: dict[str, Fraction] = {root: Fraction(UNIT_FACTORS[root_unit])}
            ok = True
            queue = [root]
            head = 0
            while head < len(queue):
                cur = queue[head]
                head += 1
                for e in adj[cur]:
                    other = e.table_b if e.table_a == cur else e.table_a
                    # unit_a / unit_b = ratio
                    # 当前为 A：factor_other = factor_cur / ratio
                    # 当前为 B：factor_other = factor_cur * ratio
                    if e.table_a == cur:
                        nxt = fac[cur] / e.ratio
                    else:
                        nxt = fac[cur] * e.ratio
                    if other in fac:
                        if fac[other] != nxt:
                            propagation_conflict = True
                            conflict_msg = (
                                f"{_fmt_pair_key(e.month, e.subject)}："
                                f"{e.table_a} 与 {e.table_b} 的换算约束在传播中"
                                f"矛盾（要求 {e.table_a}/{e.table_b} 单位比 = "
                                f"{_ratio_str(e.ratio)}，与既有取值冲突）"
                            )
                            ok = False
                            break
                    else:
                        fac[other] = nxt
                        queue.append(other)
                if not ok:
                    break
            if not ok:
                break
            allowed = {Fraction(v) for v in UNIT_FACTORS.values()}
            if all(f in allowed for f in fac.values()):
                structural.append({t: fac[t] for t in members})

        if propagation_conflict:
            group.status = "conflict"
            group.basis = [conflict_msg]
            _record(group, table_status, table_units, table_basis)
            groups.append(group)
            continue

        factor_to_unit = {Fraction(v): k for k, v in UNIT_FACTORS.items()}
        feasible: list[dict[str, str]] = [
            {t: factor_to_unit[f[t]] for t in members} for f in structural
        ]

        # 4) 应用人工核实单位 ------------------------------------------------
        ver_bad = [
            f"人工核实 {t} 的单位为「{verified[t]}」，但换算约束下该单位不可行"
            for t in members if t in verified and not any(
                cand[t] == verified[t] for cand in feasible)
        ]
        if ver_bad:
            group.status = "conflict"
            group.basis = ver_bad + [
                "约束允许的组合: " + _format_candidates(feasible, members)
            ]
            _record(group, table_status, table_units, table_basis)
            groups.append(group)
            continue

        feasible = [c for c in feasible
                    if all(c[t] == verified[t] for t in members if t in verified)]

        if len(feasible) == 1:
            cand = feasible[0]
            group.status = "determined"
            group.units = cand
            group.basis = _build_basis(members, cand, verified, adj, root)
        else:
            group.status = "undetermined"
            group.feasible = feasible
            verified_hint = [
                f"已核实：{t} = {verified[t]}"
                for t in members if t in verified
            ]
            if len(members) == 1:
                t = members[0]
                group.basis = verified_hint or [
                    f"{t} 与其他表没有同月同科目的关联（独立表），"
                    "元、千元、万元三种取值均可能，需人工核实单位"
                ]
            else:
                group.basis = verified_hint + [
                    "现有同月同科目换算约束不足以唯一确定单位，"
                    f"仍有 {len(feasible)} 种可行组合: "
                    + _format_candidates(feasible, members),
                    "请对其中任一表补录核实单位后再判定。",
                ]
        _record(group, table_status, table_units, table_basis)
        groups.append(group)

    return EvalResult(groups=groups, table_group=table_group,
                      table_status=table_status, table_units=table_units,
                      table_basis=table_basis)


def _record(group: Group, table_status: dict, table_units: dict,
            table_basis: dict) -> None:
    for t in group.tables:
        table_status[t] = group.status
        if group.status == "determined":
            table_units[t] = group.units[t]
        table_basis[t] = group.basis


def _build_basis(members: list[str], cand: dict[str, str],
                 verified: dict[str, str], adj: dict[str, Edge],
                 root: str) -> list[str]:
    basis: list[str] = []
    anchor = next((t for t in members if t in verified), None)
    if anchor is not None:
        basis.append(f"人工核实：{anchor} 全表统一使用「{cand[anchor]}」")
    # BFS 由锚点（或根表）出发，逐条说明换算约束如何推出其余表的单位
    start = anchor or root
    seen = {start}
    queue = [start]
    head = 0
    while head < len(queue):
        cur = queue[head]
        head += 1
        for e in sorted(adj[cur], key=lambda x: (x.month, x.subject)):
            other = e.table_b if e.table_a == cur else e.table_a
            if other in seen:
                continue
            seen.add(other)
            queue.append(other)
            basis.append(
                f"{_fmt_pair_key(e.month, e.subject)}：{e.table_a} 原金额 "
                f"{fraction_to_decimal(e.amount_a)}、{e.table_b} 原金额 "
                f"{fraction_to_decimal(e.amount_b)}，由元值相等推出单位比 "
                f"{e.table_a}/{e.table_b} = {_ratio_str(e.ratio)}，"
                f"故 {other} = {cand[other]}"
            )
    for t in members:
        if t not in verified:
            continue
        line = f"人工核实与换算约束一致：{t} = {cand[t]}"
        if line not in basis:
            basis.append(line)
    if anchor is None:
        basis.append("换算约束在 元/千元/万元 范围内仅剩一种可行组合，单位唯一确定")
    return basis


def _ratio_str(ratio: Fraction) -> str:
    return fraction_to_decimal(ratio)


def _format_candidates(candidates: list[dict[str, str]],
                       members: list[str]) -> str:
    if not candidates:
        return "无"
    parts = [
        "{" + "，".join(f"{t}: {c[t]}" for t in members) + "}"
        for c in candidates
    ]
    return "；".join(parts)


def convert_to_yuan(amount: Fraction, unit: str) -> Fraction:
    return amount * UNIT_FACTORS[unit]
