"""CSV 解析与精确金额处理。"""
from __future__ import annotations

import csv
import io
import re
from fractions import Fraction

REQUIRED_HEADERS = ("会计月", "科目", "原金额")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
TABLE_NO_RE = re.compile(r"^[A-Za-z0-9_\-]{1,20}$")


class CsvError(ValueError):
    """CSV 内容不合法。"""


def parse_amount(token: str) -> Fraction:
    token = token.strip()
    if not token:
        raise CsvError("原金额为空")
    cleaned = token.replace(",", "").replace("，", "")
    try:
        return Fraction(cleaned)
    except (ValueError, ZeroDivisionError):
        raise CsvError(f"无法解析金额: {token}")


def parse_csv(content: bytes | str) -> list[dict]:
    """解析上传的 CSV，返回 [{month, subject, amount_raw, amount:Fraction}]。

    要求首行包含 会计月、科目、原金额 三列；同月同科目不可重复。
    """
    if isinstance(content, bytes):
        content = content.decode("utf-8-sig", errors="strict")
    reader = csv.reader(io.StringIO(content))
    rows_raw = list(reader)
    if not rows_raw:
        raise CsvError("空文件或缺少表头")

    header = [h.strip() for h in rows_raw[0]]
    missing = [h for h in REQUIRED_HEADERS if h not in header]
    if missing:
        raise CsvError("缺少表头列: " + "、".join(missing))
    idx = {h: header.index(h) for h in REQUIRED_HEADERS}

    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for line_no, raw in enumerate(rows_raw[1:], start=2):
        if not raw or all(not c.strip() for c in raw):
            continue  # 跳过完全空白行
        if len(raw) < len(header):
            raise CsvError(f"第 {line_no} 行列数不足")
        month = raw[idx["会计月"]].strip()
        subject = raw[idx["科目"]].strip()
        amount_raw = raw[idx["原金额"]].strip()
        if not MONTH_RE.match(month):
            raise CsvError(f"第 {line_no} 行会计月格式应为 YYYY-MM: {month}")
        if not subject:
            raise CsvError(f"第 {line_no} 行科目为空")
        key = (month, subject)
        if key in seen:
            raise CsvError(f"第 {line_no} 行同月同科目重复: {month} / {subject}")
        seen.add(key)
        rows.append({
            "month": month,
            "subject": subject,
            "amount_raw": amount_raw,
            "amount": parse_amount(amount_raw),
        })
    if not rows:
        raise CsvError("文件没有数据行")
    return rows


def validate_table_no(table_no: str) -> str:
    table_no = (table_no or "").strip()
    if not TABLE_NO_RE.match(table_no):
        raise CsvError("表号仅允许 1-20 位字母、数字、下划线或连字符")
    return table_no


def fraction_to_decimal(value: Fraction) -> str:
    """精确转十进制字符串，最多保留分母所需位数，去掉多余的 0。"""
    sign = "-" if value < 0 else ""
    value = abs(value)
    whole, rem = divmod(value.numerator, value.denominator)
    if rem == 0:
        return f"{sign}{whole}"
    digits: list[str] = []
    n = rem
    den = value.denominator
    while n:
        n *= 10
        digits.append(str(n // den))
        n %= den
        if len(digits) > 20:  # 安全上限，正常财务分母不会到这里
            break
    return f"{sign}{whole}.{''.join(digits).rstrip('0')}"
