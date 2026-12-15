#!/usr/bin/env python3
"""Pure OOXML data integrity and numeric invariant checks (zero exam metadata).

Pure Python stdlib (zero pip dependencies, zero business data).
Safe to mount read-only into isolated department sandboxes as well as shared by host utilities.

Usage inside sandbox:
    python3 tools/data_checks.py --inputs inputs --outputs outputs
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ooxml_helper  # type: ignore

XLSX_FORMULA_ERRORS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!")
_NUM_TOKEN_RE = re.compile(r"(?<![0-9.])[-−]?\d[\d,]*(?:\.\d+)?(?![0-9.])")


def exact_num_regex(num_str: str) -> re.Pattern:
    """Match a numeric token with independent digit/decimal/sign boundaries."""
    if num_str.startswith("-"):
        return re.compile(rf"(?<![0-9.]){re.escape(num_str)}(?![0-9.])")
    return re.compile(rf"(?<![0-9.\-−]){re.escape(num_str)}(?![0-9.])")


_exact_num_regex = exact_num_regex


def num_in_text(val: Decimal, blob_no_commas: str, tol: Decimal = Decimal("0.01")) -> bool:
    """Return True if `val` (within ±tol, exact integer, or wan-yuan equivalent) appears in text."""
    deltas = (Decimal("0"), tol, -tol) if tol > 0 else (Decimal("0"),)
    for delta in deltas:
        c = val + delta
        if exact_num_regex(f"{c.quantize(Decimal('0.01'))}").search(blob_no_commas):
            return True
        q1 = c.quantize(Decimal("0.1"))
        if c == q1 and exact_num_regex(f"{q1}").search(blob_no_commas):
            return True
        if c == c.to_integral_value() and len(str(int(c))) >= 3 and exact_num_regex(str(int(c))).search(blob_no_commas):
            return True
        wan = (c / Decimal("10000")).quantize(Decimal("0.01"))
        if abs(wan) >= Decimal("1") and exact_num_regex(f"{wan}").search(blob_no_commas):
            return True
    return False


def scan_xlsx_formula_errors(path: Path) -> List[str]:
    """Scan an .xlsx file for Excel formula error literals in cell values or shared strings."""
    errs: List[str] = []
    try:
        sheets = ooxml_helper.read_xlsx(path)
        for sname, rows in sheets.items():
            for r_idx, row in enumerate(rows, start=1):
                for c_idx, val in enumerate(row, start=1):
                    s = str(val or "").strip()
                    if s in XLSX_FORMULA_ERRORS:
                        errs.append(f"{path.name}!{sname} R{r_idx}C{c_idx}={s}")
    except Exception as exc:
        errs.append(f"{path.name}: 读取失败 ({exc})")
    return errs


def _extract_row_decimals(row: List[str]) -> List[Decimal]:
    out: List[Decimal] = []
    for cell in row:
        s = str(cell or "").strip()
        if not s:
            continue
        cleaned = s.replace(",", "").replace("−", "-")
        try:
            out.append(Decimal(cleaned))
        except InvalidOperation:
            pass
    return out


def _check_account_totals(
    all_rows: List[Tuple[str, str, List[str]]],
    required_totals: List[Dict[str, Any]],
) -> List[str]:
    """Verify key account/line totals match expected values within tolerance.

    Each rule dict may contain:
      - account / label: substring identifying matching rows (e.g. '2221.04' or '营业收入')
      - expected: expected Decimal total or line amount
      - tol: optional tolerance (default 0.01)
      - column_hint: optional header substring (e.g. '借方', '贷方', '金额')
    """
    issues: List[str] = []
    if not required_totals:
        return issues

    # Index first 10 rows per (file, sheet) so ERP/SAT exports with 4-6 title rows still resolve real column headers
    sheet_top_rows: Dict[Tuple[str, str], List[List[str]]] = {}
    for fname, sname, row in all_rows:
        key = (fname, sname)
        bucket = sheet_top_rows.setdefault(key, [])
        if len(bucket) < 10:
            bucket.append([str(c).strip() for c in row])

    def _find_col_idx(key: Tuple[str, str], hint: str) -> Optional[int]:
        if not hint:
            return None
        rows = sheet_top_rows.get(key, [])
        # Scan top-down across first 10 rows, skipping metadata key-value labels (e.g. "金额单位：") and long memos
        for hdr_row in rows:
            for idx, h in enumerate(hdr_row):
                if hint in h and len(h) <= 24 and not h.endswith(("：", ":")) and ("单位" not in h or "单位" in hint):
                    return idx
        return None

    for rule in required_totals:
        if not isinstance(rule, dict):
            continue
        needle = str(rule.get("account") or rule.get("label") or "").strip()
        exp_raw = rule.get("expected")
        if not needle or exp_raw is None:
            continue
        try:
            expected = Decimal(str(exp_raw).replace(",", "").strip())
            tol = Decimal(str(rule.get("tol", "0.01")))
        except InvalidOperation:
            continue
        col_hint = str(rule.get("column_hint") or "").strip()

        matched_rows = [
            (fname, sname, row)
            for fname, sname, row in all_rows
            if any(needle.lower() in str(c).lower() for c in row)
        ]
        if not matched_rows:
            issues.append(f"核心科目/项目汇总守恒失败：未找到包含 `{needle}` 的明细行（期望合计 {expected}）")
            continue

        # Strategy 1: Single-row summary/P&L line — allow direct match when only 1 matching row exists
        if len(matched_rows) == 1:
            _, _, only_row = matched_rows[0]
            if any(abs(d - expected) <= tol for d in _extract_row_decimals(only_row)):
                continue

        # Strategy 2: Sum all matching rows using real column header scanned across top 10 rows
        col_sum = Decimal("0")
        used_col = False
        for fname, sname, row in matched_rows:
            target_idx = _find_col_idx((fname, sname), col_hint)
            if target_idx is not None and target_idx < len(row):
                try:
                    col_sum += Decimal(str(row[target_idx]).replace(",", "").replace("−", "-").strip())
                    used_col = True
                except InvalidOperation:
                    pass
            else:
                nums = _extract_row_decimals(row)
                if nums:
                    col_sum += nums[-1]
        if abs(col_sum - expected) > tol:
            hint_note = f"（列 `{col_hint}`）" if used_col else ""
            issues.append(
                f"核心科目/项目 `{needle}`{hint_note} 汇总不守恒：实算 {col_sum} != 锁定值 {expected}（允许误差 ±{tol}）"
            )
    return issues


def check_role_outputs(inputs_dir: Path, outputs_dir: Path) -> Dict[str, Any]:
    """Validate outputs/ against locked_invariants in inputs/**/dept_facts.json."""
    facts_files = list(inputs_dir.rglob("dept_facts.json"))
    facts: Dict[str, Any] = {}
    if facts_files:
        facts = json.loads(facts_files[0].read_text(encoding="utf-8"))
    inv = facts.get("locked_invariants") if isinstance(facts.get("locked_invariants"), dict) else {}
    max_rows_cap = int(inv.get("max_data_rows", 80))

    biz_files = [
        p for p in sorted(outputs_dir.iterdir())
        if p.is_file()
        and not p.name.startswith("~$")
        and not p.name.startswith(".")
        and p.suffix.lower() in (".xlsx", ".docx", ".csv", ".tsv", ".txt")
    ]
    issues: List[str] = []
    if not biz_files:
        issues.append("outputs/ 下未找到任何 .xlsx/.docx 业务单据")

    allowed_sheets = inv.get("allowed_sheets")
    forbidden_sheets = [str(x).strip() for x in (inv.get("forbidden_sheets") or []) if str(x).strip()]

    texts: List[str] = []
    all_xlsx_rows: List[Tuple[str, str, List[str]]] = []

    for bf in biz_files:
        suf = bf.suffix.lower()
        if suf == ".xlsx":
            sheets = ooxml_helper.read_xlsx(bf)
            for sname, rows in sheets.items():
                if len(rows) > max_rows_cap:
                    issues.append(f"`{bf.name}` Sheet `{sname}` 行数 {len(rows)} 超出上限 {max_rows_cap}")
                # Check allowed_sheets (list or {file_substr: [sheets]})
                if isinstance(allowed_sheets, list) and allowed_sheets:
                    if sname not in allowed_sheets:
                        issues.append(f"`{bf.name}` 存在未授权 Sheet `{sname}`（仅允许 {allowed_sheets}）")
                elif isinstance(allowed_sheets, dict):
                    for fsub, allow_list in allowed_sheets.items():
                        if fsub in bf.name and isinstance(allow_list, list) and allow_list and sname not in allow_list:
                            issues.append(f"`{bf.name}` 存在未授权 Sheet `{sname}`（仅允许 {allow_list}）")
                for fbad in forbidden_sheets:
                    if fbad in sname:
                        issues.append(f"`{bf.name}` 触犯禁止私建的汇总/冗余 Sheet：`{sname}`")
                for r in rows:
                    all_xlsx_rows.append((bf.name, sname, r))
                    texts.extend(str(c) for c in r if c != "")
            for ferr in scan_xlsx_formula_errors(bf):
                issues.append(f"公式错误：{ferr}")
        elif suf == ".docx":
            d = ooxml_helper.read_docx(bf)
            texts.append(d["full_text"])
            for t in d["tables"]:
                for r in t:
                    texts.extend(r)
        else:
            texts.append(bf.read_text(encoding="utf-8", errors="ignore"))

    blob = "\n".join(texts)
    blob_nc = blob.replace(",", "")
    blob_low = blob.lower()

    for n in inv.get("must_contain_numbers", []) or []:
        try:
            dn = Decimal(str(n).replace(",", "").strip())
            if not num_in_text(dn, blob_nc):
                issues.append(f"缺失锁定金额/数值：`{n}`")
        except Exception:
            if str(n) not in blob_nc:
                issues.append(f"缺失锁定数值：`{n}`")

    for tok in inv.get("must_contain_tokens", []) or []:
        st = str(tok).strip()
        if st and st.lower() not in blob_low:
            issues.append(f"缺失锁定科目/编号：`{st}`")

    forbid_list = list(inv.get("forbid_tokens", []) or []) + list(inv.get("forbidden_accounts", []) or [])
    for bad in forbid_list:
        sb = str(bad).strip()
        if sb and sb.lower() in blob_low:
            issues.append(f"触犯禁用科目/口径：`{sb}`")

    if inv.get("forbid_running_balance") is True:
        for kw in ("期初余额", "期末余额", "滚动余额", "账户余额"):
            if kw in blob:
                issues.append(f"非银行流水单据不得自造 `{kw}` 列")

    req_totals = inv.get("required_account_totals") or []
    if isinstance(req_totals, list) and req_totals:
        issues.extend(_check_account_totals(all_xlsx_rows, req_totals))

    return {"passed": len(issues) == 0, "file_count": len(biz_files), "issues": issues}


def main() -> int:
    ap = argparse.ArgumentParser(description="Check department outputs against dept_facts.json locked_invariants")
    ap.add_argument("--inputs", type=Path, default=Path("inputs"))
    ap.add_argument("--outputs", type=Path, default=Path("outputs"))
    args = ap.parse_args()
    res = check_role_outputs(args.inputs, args.outputs)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["passed"] else 2


if __name__ == "__main__":
    sys.exit(main())
