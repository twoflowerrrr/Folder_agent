#!/usr/bin/env python3
"""Read-only 14-point deterministic verification harness (Karpathy prepare.py equivalent).

Pure Python 3.9+ stdlib (zero pip dependencies). Cold-reads OOXML (.xlsx / .docx)
directly from disk to prevent in-memory self-verification bugs.

v0.5.0 Hardening:
  - Factory-parametrized spoiler config (`--factory`, zero hardcoded `finance_bench` path).
  - Gate 14 (`14_prompt_locked_zero_coaching`): enforces lean prompt/known-conditions/output
    char budgets and blocks meta-coaching / conflict-count / tax-rule spoilers in `1.题目` & `2.产物要求`.
  - Official SOP `N ∈ [0..5]` quality dimension support (`expected_task_points = 100 - 4N`),
    fixed `R` major-point header regex (supporting `（大点满分XX分）` and `（XX分｜模板A）`),
    and optional `deliverable_mode` (`excel_and_word` / `word_only` / `md_csv`).
  - Dual-path `rubric_ir.json` lookup (`problem_dir/` and `题目标准答案/rubric_ir.json`),
    mandatory in `--strict-new` mode to actively block Rubric Hacking (`> 4` pts on citations/disclaimers).
  - 4-column key-number synchronization check (`PREC-2026-0008`) & `extract_blind_prompt_markdown()`
    for zero-leak blind-solver staging.
  - CLI `--score-ir` mode exposing deterministic `Decimal` + `<= 20` leverage-cap scoring.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

RSI_ROOT = Path(__file__).resolve().parent

for _dc_cand in (RSI_ROOT / "agents" / "_shared" / "tools", RSI_ROOT):
    if (_dc_cand / "data_checks.py").is_file() and str(_dc_cand) not in sys.path:
        sys.path.insert(0, str(_dc_cand))
        break
try:
    import data_checks as _data_checks  # type: ignore
except ImportError:
    _data_checks = None

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

ERR_TOKENS = ("#REF!", "#NAME?", "#VALUE!", "#DIV/0!", "#N/A", "#NUM!")

# Single source of truth for ledger row thickness & global sheet ceiling
LEDGER_MIN_ROWS = 8          # Routine business ledger min rows (aligned with 03_dept_sim 8-18 target)
LEDGER_ROUTINE_MAX_ROWS = 18 # Recommended routine ledger upper bound
DEFAULT_MAX_DATA_ROWS = 80   # Global per-sheet ceiling (accommodates 60-row official SAT forms like A100000)
EIGHT_SECTIONS = (
    "一、业务背景",
    "二、任务目标",
    "三、已知条件",
    "四、资料",
    "五、交付",
    "六、字段",
    "七、运行环境",
    "八、文件生成",
)
SIX_RUBRIC_ITEMS = (
    "核心规则",
    "容差",
    "逻辑/过程/子结果",
    "等价判断",
    "判断理由",
    "本小点满分",
)
SIX_RUBRIC_ARCHIVAL_PATTERNS = {
    "核心规则": r"核心规则[：:]",
    "容差": r"容差[：:]",
    "逻辑/过程/子结果": r"(?:逻辑/过程/子结果|过程)[：:]",
    "等价判断": r"(?:等价判断|等价)[：:]",
    "判断理由": r"(?:判断理由|理由)[：:]",
    "本小点满分": r"(?:本小点满分|(?<!大点)(?<!本题)(?<!全题)(?<!任务)(?<!质量)(?<!本R)满分)[：:]\s*\d+(?:\.\d+)?\s*分",
}


def _load_factory_config(factory_id: str = "finance_bench") -> Dict[str, Any]:
    p = RSI_ROOT / "factories" / factory_id / "factory_config.json"
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {}


def _load_spoiler_cfg(factory_id: str = "finance_bench", spoiler_file: Optional[Path] = None) -> Dict[str, Any]:
    if spoiler_file is not None and Path(spoiler_file).is_file():
        return json.loads(Path(spoiler_file).read_text(encoding="utf-8"))
    p = RSI_ROOT / "factories" / factory_id / "anchors" / "spoiler_patterns.json"
    if p.is_file():
        return json.loads(p.read_text(encoding="utf-8"))
    return {
        "input_spoiler_keywords": [],
        "context_sensitive_input_spoilers": [],
        "bracket_spoiler_patterns": [],
        "forbidden_precomputed_headers": [],
        "forbidden_directory_spoilers": [],
        "forbidden_sheet_names": [],
        "prompt_coaching_spoilers": [],
        "prompt_budget": {
            "max_prompt_chars_no_ws": 1200,
            "max_known_conditions_chars_no_ws": 320,
            "max_output_req_chars_no_ws": 550,
        },
    }


# ---------------------------------------------------------------------------
# 1. Disk-level OOXML Excel Gate
# ---------------------------------------------------------------------------

def _load_shared_strings(zf: zipfile.ZipFile) -> List[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    return ["".join(t.text or "" for t in si.iter(f"{{{NS_MAIN}}}t")) for si in root.findall(f"{{{NS_MAIN}}}si")]


def _sheet_map(zf: zipfile.ZipFile) -> List[Tuple[str, str]]:
    wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
    rels: Dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in zf.namelist():
        rel_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rel_root:
            rid, target = rel.attrib.get("Id"), rel.attrib.get("Target", "")
            if rid and target:
                clean = target.lstrip("/")
                rels[rid] = clean if clean.startswith("xl/") else f"xl/{clean}"
    sheets: List[Tuple[str, str]] = []
    for idx, sheet in enumerate(wb_root.findall(f".//{{{NS_MAIN}}}sheet"), start=1):
        name = sheet.attrib.get("name", f"Sheet{idx}")
        target = rels.get(sheet.attrib.get(f"{{{NS_REL}}}id"), f"xl/worksheets/sheet{idx}.xml")
        if target in zf.namelist():
            sheets.append((name, target))
    return sheets


def inspect_xlsx(path: Path) -> Dict[str, Any]:
    formula_count = 0
    missing_cache: List[Dict[str, str]] = []
    formula_errors: List[Dict[str, str]] = []
    sheet_summaries: List[Dict[str, Any]] = []
    all_texts: List[str] = []
    formula_cached_numbers: List[Decimal] = []

    with zipfile.ZipFile(path, "r") as zf:
        shared = _load_shared_strings(zf)
        for sheet_name, xml_path in _sheet_map(zf):
            root = ET.fromstring(zf.read(xml_path))
            s_formulas, s_rows, header_texts = 0, 0, []
            for row_el in root.findall(f".//{{{NS_MAIN}}}sheetData/{{{NS_MAIN}}}row"):
                r_str = row_el.attrib.get("r", "0")
                row_idx = int(r_str) if r_str.isdigit() else 0
                has_nonempty = False
                for c_el in row_el.findall(f"{{{NS_MAIN}}}c"):
                    coord = c_el.attrib.get("r", "")
                    ctype = c_el.attrib.get("t", "")
                    f_el = c_el.find(f"{{{NS_MAIN}}}f")
                    v_el = c_el.find(f"{{{NS_MAIN}}}v")
                    is_el = c_el.find(f"{{{NS_MAIN}}}is")

                    val_str: Optional[str] = None
                    if ctype == "s" and v_el is not None and v_el.text is not None:
                        idx = int(v_el.text)
                        if 0 <= idx < len(shared):
                            val_str = shared[idx]
                    elif ctype == "inlineStr" and is_el is not None:
                        val_str = "".join(t.text or "" for t in is_el.iter(f"{{{NS_MAIN}}}t"))
                    elif v_el is not None and v_el.text is not None:
                        val_str = v_el.text

                    if val_str is not None and val_str.strip():
                        has_nonempty = True
                        all_texts.append(val_str)
                        if row_idx <= 4:
                            header_texts.append(val_str.strip())

                    if ctype == "e" or (val_str and any(tok in val_str for tok in ERR_TOKENS)):
                        formula_errors.append({
                            "sheet": sheet_name, "cell": coord,
                            "formula": (f_el.text or "") if f_el is not None else "",
                            "value": val_str or "",
                        })

                    if f_el is not None:
                        has_f = bool((f_el.text and f_el.text.strip()) or f_el.attrib.get("t") == "shared")
                        if has_f:
                            formula_count += 1
                            s_formulas += 1
                            is_valid_empty_str = (v_el is not None and ctype == "str")
                            if v_el is None or (not is_valid_empty_str and (v_el.text is None or not v_el.text.strip())):
                                missing_cache.append({
                                    "sheet": sheet_name, "cell": coord,
                                    "formula": (f_el.text or "[shared]").strip(),
                                })
                            elif v_el.text and ctype not in ("s", "str", "b", "e"):
                                try:
                                    d_val = Decimal(v_el.text.strip())
                                    if abs(d_val) >= Decimal("10"):
                                        formula_cached_numbers.append(d_val)
                                except Exception:
                                    pass
                if has_nonempty:
                    s_rows += 1
            sheet_summaries.append({
                "sheet": sheet_name, "nonempty_rows": s_rows,
                "formula_count": s_formulas, "top_headers": header_texts[:30],
            })

    return {
        "path": str(path),
        "sheet_summaries": sheet_summaries,
        "formula_count": formula_count,
        "missing_cache_count": len(missing_cache),
        "missing_cache_sample": missing_cache[:10],
        "formula_error_count": len(formula_errors),
        "formula_errors": formula_errors[:10],
        "all_texts": all_texts,
        "formula_cached_numbers": formula_cached_numbers,
    }


def verify_golden_excel(path: Path, expected_manifest_path: Optional[Path] = None) -> Dict[str, Any]:
    info = inspect_xlsx(path)
    manifest_match, manifest_expected = None, None
    if expected_manifest_path is None:
        cand = path.parent / "_公式清单.json"
        if cand.exists():
            expected_manifest_path = cand
    if expected_manifest_path and expected_manifest_path.exists():
        raw = json.loads(expected_manifest_path.read_text(encoding="utf-8"))
        if isinstance(raw, int):
            manifest_expected = raw
        elif isinstance(raw, list):
            manifest_expected = len(raw)
        elif isinstance(raw, dict):
            manifest_expected = int(raw.get("count", len(raw.get("formulas", raw))))
        manifest_match = info["formula_count"] == manifest_expected

    passed = (
        info["formula_count"] > 0
        and info["missing_cache_count"] == 0
        and info["formula_error_count"] == 0
        and (manifest_match is not False)
    )
    return {
        "passed": passed,
        "path": info["path"],
        "formula_count": info["formula_count"],
        "manifest_expected": manifest_expected,
        "manifest_match": manifest_match,
        "missing_cache_count": info["missing_cache_count"],
        "missing_cache_sample": info["missing_cache_sample"],
        "formula_error_count": info["formula_error_count"],
        "formula_errors": info["formula_errors"],
        "sheets": info["sheet_summaries"],
        "formula_cached_numbers": info["formula_cached_numbers"],
    }


# ---------------------------------------------------------------------------
# 2. Disk-level OOXML Word (.docx) Problem, Anti-Spoon-Feeding & SOP Rubric Gate
# ---------------------------------------------------------------------------

def read_docx_tables_and_text(path: Path) -> Dict[str, Any]:
    with zipfile.ZipFile(path, "r") as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    tables: List[List[List[str]]] = []
    for tbl in root.findall(f".//{{{NS_W}}}tbl"):
        t_rows: List[List[str]] = []
        for tr in tbl.findall(f"{{{NS_W}}}tr"):
            r_cells: List[str] = []
            for tc in tr.findall(f"{{{NS_W}}}tc"):
                paras = [
                    "".join(t.text or "" for t in p.findall(f".//{{{NS_W}}}t"))
                    for p in tc.findall(f".//{{{NS_W}}}p")
                ]
                r_cells.append("\n".join(x for x in paras if x).strip())
            t_rows.append(r_cells)
        tables.append(t_rows)
    all_paras = [
        "".join(t.text or "" for t in p.findall(f".//{{{NS_W}}}t")).strip()
        for p in root.findall(f".//{{{NS_W}}}p")
    ]
    return {"tables": tables, "full_text": "\n".join(x for x in all_paras if x)}


def _find_field(rows: List[List[str]], keywords: Tuple[str, ...]) -> str:
    for r in rows:
        if len(r) >= 2:
            key = r[0].strip()
            if any(kw in key for kw in keywords):
                # Guard against matching `输入附件` or `标准答案` inaccurately when searching `题目`
                if keywords == ("1.题目", "1、题目", "题目") and ("输入" in key or "答案" in key):
                    continue
                return r[1].strip()
    return ""


def extract_blind_prompt_markdown(problem_dir: Path) -> str:
    """Extract ONLY public `1.题目`, `输入附件`, and `2.产物要求` directly from `<题号>-标准出题表.docx`."""
    docx_candidates = [p for p in sorted(problem_dir.glob("*.docx")) if not p.name.startswith("~$")]
    problem_docx = next(
        (p for p in docx_candidates if "题目" in p.name or "出题表" in p.name),
        docx_candidates[0] if docx_candidates else None,
    )
    if problem_docx is None or not problem_docx.is_file():
        return ""
    parsed = read_docx_tables_and_text(problem_docx)
    if not parsed["tables"]:
        return ""
    main_tbl = max(parsed["tables"], key=len)
    prompt_text = _find_field(main_tbl, ("1.题目", "1、题目", "题目"))
    attach_text = _find_field(main_tbl, ("输入附件", "输入材料"))
    output_req_text = _find_field(main_tbl, ("2.产物要求", "2、产物要求", "产物要求"))
    parts = [
        "# 工作任务说明",
        "",
        "## 1. 题目",
        prompt_text,
    ]
    if attach_text:
        parts.extend(["", "## 输入附件", attach_text])
    if output_req_text:
        parts.extend(["", "## 2. 产物要求", output_req_text])
    return "\n".join(parts).strip() + "\n"


def _exact_num_regex(num_str: str) -> re.Pattern:
    """Match a standalone numeric literal without matching substrings of larger/negated numbers."""
    if _data_checks is not None:
        return _data_checks.exact_num_regex(num_str)
    if num_str.startswith("-"):
        return re.compile(rf"(?<![0-9.]){re.escape(num_str)}(?![0-9.])")
    return re.compile(rf"(?<![0-9.\-−]){re.escape(num_str)}(?![0-9.])")


def _number_matches_text(val: Decimal, text_no_commas: str) -> bool:
    q2 = f"{val.quantize(Decimal('0.01'))}"
    if _exact_num_regex(q2).search(text_no_commas):
        return True
    q1 = val.quantize(Decimal("0.1"))
    if val == q1 and _exact_num_regex(f"{q1}").search(text_no_commas):
        return True
    if val == val.to_integral_value():
        q0 = str(int(val))
        if len(q0) >= 3 and _exact_num_regex(q0).search(text_no_commas):
            return True
    # Also check 万元 conversion (÷ 10,000)
    wan = (val / Decimal("10000")).quantize(Decimal("0.01"))
    if abs(wan) >= Decimal("1") and _exact_num_regex(f"{wan}").search(text_no_commas):
        return True
    return False


def verify_problem_docx(
    path: Path,
    *,
    max_rubric_chars: int = 2500,
    spoiler_cfg: Optional[Dict[str, Any]] = None,
    strict_new: bool = False,
    golden_excel_numbers: Optional[List[Decimal]] = None,
) -> Dict[str, Any]:
    cfg = spoiler_cfg or _load_spoiler_cfg()
    parsed = read_docx_tables_and_text(path)
    tables = parsed["tables"]
    if not tables:
        return {"passed": False, "path": str(path), "error": "未找到标准出题表格（2列9行）"}

    main_tbl = max(tables, key=len)
    col_counts = sorted({len(r) for r in main_tbl})
    prompt_text = _find_field(main_tbl, ("1.题目", "1、题目", "题目"))
    output_req_text = _find_field(main_tbl, ("2.产物要求", "2、产物要求", "产物要求"))
    rubric_text = _find_field(main_tbl, ("3.评分细则", "3、评分细则", "评分细则"))
    solution_text = _find_field(main_tbl, ("4.题解过程", "4、题解过程", "题解过程"))
    answer_text = _find_field(main_tbl, ("标准答案",))
    self_check_text = _find_field(main_tbl, ("自检说明",))

    missing_sections = [s for s in EIGHT_SECTIONS if s not in prompt_text]
    rubric_chars = len(re.sub(r"\s+", "", rubric_text))

    # Official SOP Quality Dimension N (0..5): task points = 100 - 4N
    m_ndim = re.search(r"(?:质量维度\s*)?N\s*[=＝:：]\s*([0-5])", rubric_text)
    quality_n = int(m_ndim.group(1)) if m_ndim else 0
    expected_task_points = Decimal(100 - 4 * quality_n)

    # Gate 14: Prompt Anti-Spoon-Feeding Budget & Zero-Coaching Scan
    p_budget = cfg.get("prompt_budget", {})
    max_p_chars = int(p_budget.get("max_prompt_chars_no_ws", 1200))
    max_k_chars = int(p_budget.get("max_known_conditions_chars_no_ws", 320))
    max_o_chars = int(p_budget.get("max_output_req_chars_no_ws", 550))

    prompt_chars_no_ws = len(re.sub(r"\s+", "", prompt_text))
    output_req_chars_no_ws = len(re.sub(r"\s+", "", output_req_text))
    m_kc = re.search(r"三、已知条件[^\n：:]*[：:\s]*([\s\S]*?)(?:四、资料|\Z)", prompt_text)
    kc_text = m_kc.group(1) if m_kc else ""
    kc_chars_no_ws = len(re.sub(r"\s+", "", kc_text))

    public_prompt_blob = prompt_text + "\n" + output_req_text
    coaching_hits = [w for w in cfg.get("prompt_coaching_spoilers", []) if w in public_prompt_blob]

    # Six Rubric Items & Points Sum
    if strict_new:
        six_counts = {item: len(re.findall(re.escape(item), rubric_text)) for item in SIX_RUBRIC_ITEMS}
        sub_pts = [Decimal(x) for x in re.findall(r"本小点满分[：:]\s*(\d+(?:\.\d+)?)\s*分", rubric_text)]
    else:
        six_counts = {
            item: len(re.findall(SIX_RUBRIC_ARCHIVAL_PATTERNS[item], rubric_text))
            for item in SIX_RUBRIC_ITEMS
        }
        sub_pts = [Decimal(x) for x in re.findall(r"本小点满分[：:]\s*(\d+(?:\.\d+)?)\s*分", rubric_text)]
        if not sub_pts:
            sub_pts = [
                Decimal(x)
                for x in re.findall(
                    r"(?<!大点)(?<!本题)(?<!全题)(?<!任务)(?<!质量)(?<!本R)满分[：:]\s*(\d+(?:\.\d+)?)\s*分",
                    rubric_text,
                )
            ]

    sub_sum = sum(sub_pts, Decimal("0"))
    r_header_re = re.compile(
        r"(?:^|\n)\s*(R\d+)(?!\.\d)[^\n]{0,64}?[（(](?:大点满分[：:\s]*)?(\d+(?:\.\d+)?)\s*分(?=[）)｜|，,;；\s]|\n)"
    )
    r_iter = list(r_header_re.finditer(rubric_text))
    r_pts = [Decimal(m.group(2)) for m in r_iter]
    r_sum = sum(r_pts, Decimal("0"))

    # Verify each major R-point's sub-item sum equals its declared major points
    subitem_sum_mismatches: List[str] = []
    if r_iter:
        for idx_r, m_r in enumerate(r_iter):
            start_pos = m_r.end()
            end_pos = r_iter[idx_r + 1].start() if idx_r + 1 < len(r_iter) else len(rubric_text)
            seg = rubric_text[start_pos:end_pos]
            seg_subs = [Decimal(x) for x in re.findall(r"本小点满分[：:]\s*(\d+(?:\.\d+)?)\s*分", seg)]
            if not seg_subs and not strict_new:
                seg_subs = [
                    Decimal(x)
                    for x in re.findall(
                        r"(?<!大点)(?<!本题)(?<!全题)(?<!任务)(?<!质量)(?<!本R)满分[：:]\s*(\d+(?:\.\d+)?)\s*分",
                        seg,
                    )
                ]
            if seg_subs:
                declared = Decimal(m_r.group(2))
                actual = sum(seg_subs, Decimal("0"))
                if actual != declared:
                    subitem_sum_mismatches.append(f"{m_r.group(1)} 标称 {declared} 分 != 小点之和 {actual} 分")

    quality_dim_clause_ok = True
    if quality_n > 0:
        quality_dim_clause_ok = ("质量" in rubric_text) and (str(4 * quality_n) in rubric_text or "4分" in rubric_text)

    m_refs = sorted(set(re.findall(r"(?<![A-Za-z0-9])M0?\d+(?!\d)", rubric_text)))

    # 4-Column Key Number Synchronization (`PREC-2026-0008`)
    four_col_sync_ok = True
    four_col_missing: List[str] = []
    if strict_new and golden_excel_numbers:
        rub_clean = rubric_text.replace(",", "")
        sol_clean = solution_text.replace(",", "")
        ans_clean = (answer_text + "\n" + self_check_text).replace(",", "")
        shared_with_rubric = [n for n in golden_excel_numbers if _number_matches_text(n, rub_clean)]
        if shared_with_rubric:
            in_sol = any(_number_matches_text(n, sol_clean) for n in shared_with_rubric)
            in_ans = any(_number_matches_text(n, ans_clean) for n in shared_with_rubric)
            if not (in_sol and in_ans):
                four_col_sync_ok = False
                sample_str = ", ".join(str(n.quantize(Decimal("0.01"))) for n in shared_with_rubric[:3])
                if not in_sol:
                    four_col_missing.append(f"4.题解过程未同步底稿/细则核心终值（如 {sample_str}）")
                if not in_ans:
                    four_col_missing.append(f"标准答案/自检说明栏未同步底稿/细则核心终值（如 {sample_str}）")

    checks = {
        "table_2_cols": col_counts == [2],
        "table_min_9_rows": len(main_tbl) >= 9,
        "prompt_nonempty": bool(prompt_text),
        "eight_sections_complete": len(missing_sections) == 0,
        "output_req_nonempty": bool(output_req_text),
        "prompt_within_budget": (
            prompt_chars_no_ws <= max_p_chars
            and kc_chars_no_ws <= max_k_chars
            and output_req_chars_no_ws <= max_o_chars
        ),
        "zero_prompt_coaching_spoilers": len(coaching_hits) == 0,
        "rubric_nonempty": bool(rubric_text),
        "rubric_within_budget": rubric_chars <= max_rubric_chars,
        "six_rubric_items_present": all(c > 0 for c in six_counts.values()),
        "sub_points_sum_100": len(sub_pts) > 0 and sub_sum == expected_task_points and len(subitem_sum_mismatches) == 0,
        "r_points_sum_100": (not strict_new and len(r_pts) == 0) or (len(r_pts) > 0 and r_sum == expected_task_points),
        "quality_dim_clause_ok": quality_dim_clause_ok,
        "has_global_d1_d2": ("D1" in rubric_text) and ("D2" in rubric_text),
        "has_anti_cascade_clause": ("连坐" in rubric_text) or ("自洽" in rubric_text),
        "solution_and_answer_nonempty": bool(solution_text) and bool(answer_text) and four_col_sync_ok,
    }
    return {
        "passed": all(checks.values()),
        "path": str(path),
        "row_count": len(main_tbl),
        "col_counts": col_counts,
        "quality_dimension_n": quality_n,
        "expected_task_points": float(expected_task_points),
        "subitem_sum_mismatches": subitem_sum_mismatches,
        "missing_eight_sections": missing_sections,
        "prompt_chars_no_ws": prompt_chars_no_ws,
        "known_conditions_chars_no_ws": kc_chars_no_ws,
        "output_req_chars_no_ws": output_req_chars_no_ws,
        "prompt_coaching_hits": coaching_hits,
        "rubric_chars_no_ws": rubric_chars,
        "rubric_budget": max_rubric_chars,
        "six_item_counts": six_counts,
        "sub_points_count": len(sub_pts),
        "sub_points_sum": float(sub_sum),
        "r_points_count": len(r_pts),
        "r_points_sum": float(r_sum),
        "four_col_missing_key_numbers": four_col_missing,
        "m_citations": m_refs,
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# 3. Physical Isolation, Spoiler, Precomputed Header & XML Residual Gate
# ---------------------------------------------------------------------------

def _normalize_m_id(raw_m: str) -> str:
    m = re.match(r"M0*(\d+)", raw_m)
    return f"M{int(m.group(1))}" if m else raw_m


def verify_inputs_and_isolation(
    problem_dir: Path,
    input_dir: Optional[Path],
    answer_dir: Optional[Path],
    m_citations: Optional[List[str]] = None,
    old_numbers: Optional[List[str]] = None,
    *,
    spoiler_cfg: Optional[Dict[str, Any]] = None,
    strict_new: bool = False,
) -> Dict[str, Any]:
    cfg = spoiler_cfg or _load_spoiler_cfg()
    isolation_issues: List[str] = []
    spoiler_hits: List[Dict[str, str]] = []
    header_hits: List[Dict[str, str]] = []
    sheet_name_hits: List[Dict[str, str]] = []
    thickness_warnings: List[Dict[str, Any]] = []
    old_num_residuals: List[Dict[str, str]] = []
    present_m_ids: Set[str] = set()

    if not input_dir or not input_dir.exists():
        isolation_issues.append("缺失输入资料目录（题目输入资料/）")
    if not answer_dir or not answer_dir.exists():
        isolation_issues.append("缺失标准答案目录（题目标准答案/）")

    if input_dir and input_dir.exists():
        input_files = [
            p for p in input_dir.rglob("*")
            if p.is_file() and not p.name.startswith("~$") and not p.name.startswith(".")
        ]
        by_stem: Dict[str, set] = {}
        for p in input_files:
            by_stem.setdefault(p.stem, set()).add(p.suffix.lower())
            if "标准答案" in p.name or "评分细则" in p.name or "rubric_ir" in p.name.lower():
                isolation_issues.append(f"物理隔离违规：输入目录发现疑似答案/细则文件 `{p.name}`")
            if strict_new and p.name in ("prompt_only.md", "task_prompt.md", "package_meta.json", "package_manifest.json"):
                isolation_issues.append(f"目录纯净度违规：`题目输入资料/` 内不得混放内部元数据或题干副本 `{p.name}`")
            for m in re.findall(r"(?<![A-Za-z0-9])M0?\d+(?!\d)", p.name):
                present_m_ids.add(_normalize_m_id(m))

        for stem, exts in by_stem.items():
            if ".xlsx" in exts and ".pdf" in exts:
                isolation_issues.append(f"输入目录同时存在同名 xlsx 与 pdf 冲突副本：`{stem}`")

        ctx_rules = cfg.get("context_sensitive_input_spoilers", [])
        for p in input_files:
            suf = p.suffix.lower()
            texts: List[str] = []
            if suf == ".xlsx":
                xinfo = inspect_xlsx(p)
                texts = xinfo["all_texts"]
                for s in xinfo["sheet_summaries"]:
                    if any(bad in s["sheet"] for bad in cfg.get("forbidden_sheet_names", [])):
                        sheet_name_hits.append({"file": p.name, "sheet": s["sheet"]})
                    for h in s["top_headers"]:
                        for bad_h in cfg.get("forbidden_precomputed_headers", []):
                            if bad_h in h:
                                header_hits.append({"file": p.name, "sheet": s["sheet"], "header": h, "matched": bad_h})
                max_rows = max((s["nonempty_rows"] for s in xinfo["sheet_summaries"]), default=0)
                if max_rows < LEDGER_MIN_ROWS:
                    thickness_warnings.append({"file": p.name, "max_rows": max_rows})
            elif suf == ".docx":
                dinfo = read_docx_tables_and_text(p)
                texts = [dinfo["full_text"]]
                if "目录" in p.name:
                    for bad_dir in cfg.get("forbidden_directory_spoilers", []):
                        if bad_dir in dinfo["full_text"]:
                            spoiler_hits.append({"file": p.name, "type": "directory_spoiler", "matched": bad_dir})
            elif suf in (".txt", ".md", ".csv", ".tsv"):
                texts = [p.read_text(encoding="utf-8", errors="ignore")]

            joined = "\n".join(texts)
            for kw in cfg.get("input_spoiler_keywords", []):
                if kw in joined:
                    spoiler_hits.append({"file": p.name, "type": "keyword", "matched": kw})
            for rule in ctx_rules:
                kw = rule.get("keyword", "")
                allow_tokens = rule.get("allow_if_filename_contains", [])
                if kw and kw in joined and not any(tok in p.name for tok in allow_tokens):
                    spoiler_hits.append({"file": p.name, "type": "context_keyword", "matched": kw})
            for pat in cfg.get("bracket_spoiler_patterns", []):
                if re.search(pat, joined):
                    spoiler_hits.append({"file": p.name, "type": "bracket_spoiler", "matched": pat})

    missing_citations = [
        mc for mc in (m_citations or [])
        if _normalize_m_id(mc) not in present_m_ids
    ]

    if old_numbers:
        for p in problem_dir.rglob("*"):
            if not p.is_file() or "_原版归档" in p.parts or p.name.startswith("~$"):
                continue
            if p.suffix.lower() in (".docx", ".xlsx"):
                with zipfile.ZipFile(p, "r") as zf:
                    blob = "\n".join(zf.read(n).decode("utf-8", errors="ignore") for n in zf.namelist() if n.endswith(".xml"))
                for old_n in old_numbers:
                    if old_n in blob:
                        old_num_residuals.append({"file": str(p.relative_to(problem_dir)), "residual": old_n})

    passed = not (isolation_issues or spoiler_hits or header_hits or sheet_name_hits or missing_citations or old_num_residuals)
    return {
        "passed": passed,
        "isolation_issues": isolation_issues,
        "spoiler_hits": spoiler_hits,
        "precomputed_header_hits": header_hits,
        "forbidden_sheet_hits": sheet_name_hits,
        "present_m_files": sorted(present_m_ids),
        "missing_m_citations": missing_citations,
        "old_number_residuals": old_num_residuals,
        "thickness_warnings": thickness_warnings,
    }


# ---------------------------------------------------------------------------
# 4. Deterministic Python Decimal Scorer & Leverage Cap (<= 20)
# ---------------------------------------------------------------------------

def score_submission(
    rubric_ir: Dict[str, Any],
    item_outcomes: Dict[str, Dict[str, Any]],
    *,
    global_penalties: Optional[Dict[str, float]] = None,
    quality_scores: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    max_lev = Decimal(str(rubric_ir.get("single_issue_leverage_cap", 20)))
    issue_deductions: Dict[str, Decimal] = {}
    earned_sum, possible_sum = Decimal("0"), Decimal("0")

    for item in rubric_ir.get("items", []):
        iid, pts = item["id"], Decimal(str(item["points"]))
        tpl, tag = item.get("template", "A"), item.get("issue_tag")
        possible_sum += pts
        out = item_outcomes.get(iid, {})
        if tpl == "A":
            earned = Decimal("0") if not out.get("core_correct", False) else max(Decimal("0"), pts - Decimal(str(out.get("deduction", 0))))
        else:
            earned = min(pts, max(Decimal("0"), Decimal(str(out.get("earned", 0)))))

        raw_loss = pts - earned
        if tag and raw_loss > 0:
            prev = issue_deductions.get(tag, Decimal("0"))
            allowed = max(Decimal("0"), max_lev - prev)
            capped = min(raw_loss, allowed)
            earned = pts - capped
            issue_deductions[tag] = prev + capped
        earned_sum += earned

    # Official SOP Quality Dimensions (N > 0 => 4N points so task + 4N == 100)
    q_dims = rubric_ir.get("quality_dimensions") or rubric_ir.get("quality_items") or []
    n_param = int(rubric_ir.get("n_param", 0) or 0)
    quality_possible = Decimal("0")
    quality_earned = Decimal("0")
    if isinstance(q_dims, list) and q_dims:
        for qd in q_dims:
            if not isinstance(qd, dict):
                continue
            qid = str(qd.get("id") or qd.get("name") or "")
            qpts = Decimal(str(qd.get("points", 4)))
            quality_possible += qpts
            if quality_scores and qid in quality_scores:
                q_val = Decimal(str(quality_scores[qid]))
                quality_earned += min(qpts, max(Decimal("0"), q_val))
            elif qid and qid in item_outcomes:
                q_val = Decimal(str(item_outcomes[qid].get("earned", 0)))
                quality_earned += min(qpts, max(Decimal("0"), q_val))
    elif n_param > 0:
        quality_possible = Decimal(4 * n_param)
        if quality_scores:
            raw_q = sum((Decimal(str(v)) for v in quality_scores.values()), Decimal("0"))
            quality_earned = min(quality_possible, max(Decimal("0"), raw_q))

    possible_sum += quality_possible
    earned_sum += quality_earned

    pen = sum((Decimal(str(v)) for v in (global_penalties or {}).values()), Decimal("0"))
    return {
        "total_possible": float(possible_sum),
        "task_earned": float(earned_sum - quality_earned),
        "quality_possible": float(quality_possible),
        "quality_earned": float(quality_earned),
        "final_score": float(max(Decimal("0"), earned_sum - pen)),
        "issue_deductions": {k: float(v) for k, v in issue_deductions.items()},
        "leverage_cap_respected": all(v <= max_lev for v in issue_deductions.values()),
    }


def check_rubric_ir_health(rubric_ir: Dict[str, Any], expected_task_points: Decimal = Decimal("100")) -> Dict[str, Any]:
    items = rubric_ir.get("items", [])
    if not isinstance(items, list) or not items:
        return {"passed": False, "total_points": 0.0, "issues": ["`rubric_ir.json` 缺少有效的 `items` 列表"]}
    total = sum((Decimal(str(i.get("points", 0))) for i in items if isinstance(i, dict)), Decimal("0"))
    issues: List[str] = []
    if total != expected_task_points:
        issues.append(f"rubric_ir 总分 {total} != 预期任务满分 {expected_task_points}")
    expected_quality_pts = Decimal("100") - expected_task_points
    if expected_quality_pts > Decimal("0"):
        q_dims = rubric_ir.get("quality_dimensions") or rubric_ir.get("quality_items") or []
        n_param = int(rubric_ir.get("n_param", 0) or 0)
        q_sum = (
            sum((Decimal(str(q.get("points", 4))) for q in q_dims if isinstance(q, dict)), Decimal("0"))
            if isinstance(q_dims, list) and q_dims
            else Decimal(4 * n_param)
        )
        if q_sum != expected_quality_pts:
            issues.append(
                f"出题表声明了质量维度（预期质量分 {expected_quality_pts}），但 rubric_ir.json 声明的 n_param/quality_dimensions 质量分合计为 {q_sum}（须与任务分合计 100）"
            )
    cap = Decimal(str(rubric_ir.get("single_issue_leverage_cap", 20)))
    if cap > Decimal("20"):
        issues.append(f"single_issue_leverage_cap={cap} 超出 20 分硬上限")
    for i in items:
        if not isinstance(i, dict):
            continue
        if i.get("is_disclaimer_or_citation_only") and Decimal(str(i.get("points", 0))) > Decimal("4"):
            issues.append(f"Rubric Hacking：{i.get('id')} 话术/文号扣分 {i.get('points')} > 4")
    # Guard against over-fragmented issue_tags bypassing the 20-pt single-issue leverage cap
    a_items = [i for i in items if isinstance(i, dict) and i.get("template", "A") == "A"]
    if len(a_items) >= 4:
        a_tags = [str(i.get("issue_tag") or "").strip() for i in a_items]
        if any(not t for t in a_tags):
            issues.append("rubric_ir 存在缺少 `issue_tag` 的模板 A 小点，无法执行 20 分杠杆上限校验")
        else:
            big_ids = {
                str(i.get("big_point_id") or str(i.get("id", "")).split(".", 1)[0])
                for i in a_items
            }
            unique_a_tags = set(a_tags)
            if len(unique_a_tags) == len(a_items) and len(a_items) > len(big_ids) + 2:
                issues.append(
                    f"issue_tag 粒度过细（{len(a_items)} 个模板A小点使用了 {len(unique_a_tags)} 个互不相同的标签）："
                    "同根因小点必须共用同一 `friction_<n>` 标签，防止绕过 20 分单事项杠杆上限"
                )
    # SOP 副本2 + 截图修正：小点分值尽量保持 10 分左右（6-18 硬边界，推荐 8-12）+ 等价判断反敷衍
    if len(items) >= 4:
        bad_pts = [
            f"{i.get('id')}({i.get('points')}分)"
            for i in items
            if isinstance(i, dict) and (Decimal(str(i.get("points", 0))) < Decimal("6") or Decimal(str(i.get("points", 0))) > Decimal("18"))
        ]
        if bad_pts:
            issues.append(
                f"小点分值过碎或过粗（{', '.join(bad_pts)}）：按最新SOP要求小点尽量保持10分左右（推荐8-12分，硬边界6-18分），"
                "请把零散得分点归为一类后按重要性赋分"
            )
    lazy_eq_placeholders = {"同上", "结论一致", "略", "无", "合计一致", "方向一致", "概念对应", "分项或合计"}
    lazy_eq_ids: List[str] = []
    for i in items:
        if not isinstance(i, dict):
            continue
        sf = i.get("six_fields")
        if isinstance(sf, dict) and "等价判断" in sf:
            eq_clean = re.sub(r"\s+", "", str(sf.get("等价判断", ""))).strip("。.;；")
            if len(eq_clean) < 10 or eq_clean in lazy_eq_placeholders:
                lazy_eq_ids.append(str(i.get("id", "?")))
    if lazy_eq_ids:
        issues.append(
            f"等价判断过于敷衍（{', '.join(lazy_eq_ids[:6])}）：须写明参数含义、底层运算/判断逻辑、成立条件与接受/不接受边界（禁写‘同上’或不足10字）"
        )
    return {"passed": len(issues) == 0, "total_points": float(total), "issues": issues}


# ---------------------------------------------------------------------------
# 4.5. Post-03 Department Consistency Gate & Pre-06 Multi-Sample Auto-Prescorer
# ---------------------------------------------------------------------------

_STATUTE_YEAR_IGNORE = frozenset({
    "2008", "2009", "2010", "2013", "2014", "2015", "2016", "2017",
    "2018", "2019", "2020", "2021", "2022", "2023", "2024", "2025",
    "2026", "2027", "2028", "2029", "2030", "100000", "108000", "108020", "1313",
})


def _number_matches_with_tol(val: Decimal, text_no_commas: str, tol: Decimal = Decimal("0.01")) -> bool:
    for delta in (Decimal("0"), tol, -tol):
        cand = val + delta
        if _number_matches_text(cand, text_no_commas):
            return True
    return False


def verify_dept_consistency(
    cfo_dir: Path,
    dept_dir: Path,
    *,
    factory_id: str = "finance_bench",
    roles: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Deterministic post-`03_dept_sim` gate catching `[D]` cross-file drift immediately.

    Enforces:
      1. Every role directory has generated deliverables (`.xlsx`/`.docx`/`.csv`, or mock `M_<role>.json`).
      2. Zero spoilers, forbidden helper sheets, or precomputed answer columns at `03` stage.
      3. `dept_slices/<role>/dept_facts.json` -> `locked_invariants`:
         - `must_contain_numbers`: exact Decimal presence across the role's generated files
         - `must_contain_tokens`: mandatory account codes / IDs / contract numbers
         - `forbid_tokens`: banned account codes / off-scope phrases (e.g. `6602.06`)
         - `max_data_rows`: per-sheet row ceiling (defaults to `DEFAULT_MAX_DATA_ROWS = 80` to accommodate official SAT forms)
         - `forbid_running_balance`: blocks non-bank tables from inventing conflicting balance columns
      4. Primary taxpayer 18-char USCC consistency against `entity_dict.json` (when present).
    """
    cfo_dir = cfo_dir.resolve()
    dept_dir = dept_dir.resolve()
    fcfg = _load_factory_config(factory_id)
    rt_cfg = fcfg.get("row_thickness", {}) if isinstance(fcfg.get("row_thickness"), dict) else {}
    default_max_rows = int(rt_cfg.get("default_max_data_rows", DEFAULT_MAX_DATA_ROWS))
    cfg = _load_spoiler_cfg(factory_id)
    ctx_rules = cfg.get("context_sensitive_input_spoilers", [])

    primary_usccs: Set[str] = set()
    ent_path = cfo_dir / "entity_dict.json"
    if ent_path.is_file():
        try:
            ent_blob = ent_path.read_text(encoding="utf-8")
            for u in re.findall(r"\b[159Y][1239]\d{6}[0-9A-HJ-NPQRTUWXY]{10}\b", ent_blob):
                primary_usccs.add(u)
        except OSError:
            pass

    if not roles:
        gt_path = cfo_dir / "ground_truth.json"
        if gt_path.is_file():
            try:
                gt = json.loads(gt_path.read_text(encoding="utf-8"))
                if isinstance(gt.get("roles"), list) and gt["roles"]:
                    roles = [str(r) for r in gt["roles"]]
            except json.JSONDecodeError:
                pass
    if not roles and dept_dir.is_dir():
        roles = [p.name for p in sorted(dept_dir.iterdir()) if p.is_dir() and not p.name.startswith(".")]
    roles = roles or []

    role_issues: Dict[str, List[str]] = {}
    role_metrics: Dict[str, Dict[str, Any]] = {}

    for role in roles:
        r_dir = dept_dir / role
        issues: List[str] = []
        if not r_dir.is_dir():
            role_issues[role] = [f"岗位输出目录缺失：`{role}`"]
            continue

        facts: Dict[str, Any] = {}
        facts_path = cfo_dir / "dept_slices" / role / "dept_facts.json"
        if facts_path.is_file():
            try:
                facts = json.loads(facts_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                issues.append("上游 dept_facts.json 非合法 JSON")
        inv = facts.get("locked_invariants") if isinstance(facts.get("locked_invariants"), dict) else {}

        biz_files = [
            p for p in sorted(r_dir.iterdir())
            if p.is_file()
            and not p.name.startswith("~$")
            and not p.name.startswith(".")
            and p.suffix.lower() in (".xlsx", ".docx", ".csv", ".tsv", ".txt")
        ]
        mock_marker = r_dir / f"M_{role}.json"
        if not biz_files and not mock_marker.is_file():
            issues.append(f"岗位 `{role}` 未产出任何业务单据（.xlsx/.docx）")
            role_issues[role] = issues
            continue

        max_rows_cap = int(inv.get("max_data_rows", default_max_rows))
        all_role_texts: List[str] = []
        observed_max_rows = 0

        for bf in biz_files:
            suf = bf.suffix.lower()
            f_texts: List[str] = []
            if suf == ".xlsx":
                try:
                    xinfo = inspect_xlsx(bf)
                except Exception as exc:
                    issues.append(f"`{bf.name}` OOXML 损坏或无法解析：{exc}")
                    continue
                f_texts = xinfo["all_texts"]
                if xinfo["formula_error_count"] > 0:
                    issues.append(f"`{bf.name}` 存在公式错误值：{xinfo['formula_errors'][:3]}")
                for s in xinfo["sheet_summaries"]:
                    observed_max_rows = max(observed_max_rows, s["nonempty_rows"])
                    if s["nonempty_rows"] > max_rows_cap:
                        issues.append(
                            f"`{bf.name}` 工作表 `{s['sheet']}` 行数 {s['nonempty_rows']} 超出上限 {max_rows_cap}（禁止凑噪音行）"
                        )
                    if any(bad in s["sheet"] for bad in cfg.get("forbidden_sheet_names", [])):
                        issues.append(f"`{bf.name}` 含禁用帮扶工作表名 `{s['sheet']}`")
                    for h in s["top_headers"]:
                        for bad_h in cfg.get("forbidden_precomputed_headers", []):
                            if bad_h in h:
                                issues.append(f"`{bf.name}` 表头 `{h}` 含预计算剧透列 `{bad_h}`")
            elif suf == ".docx":
                try:
                    dinfo = read_docx_tables_and_text(bf)
                    f_texts = [dinfo["full_text"]]
                except Exception as exc:
                    issues.append(f"`{bf.name}` Word OOXML 损坏：{exc}")
                    continue
            else:
                f_texts = [bf.read_text(encoding="utf-8", errors="ignore")]

            f_joined = "\n".join(f_texts)
            all_role_texts.append(f_joined)

            for kw in cfg.get("input_spoiler_keywords", []):
                if kw in f_joined:
                    issues.append(f"`{bf.name}` 含禁用剧透词 `{kw}`")
            for rule in ctx_rules:
                kw = rule.get("keyword", "")
                allow_tokens = rule.get("allow_if_filename_contains", [])
                if kw and kw in f_joined and not any(tok in bf.name for tok in allow_tokens):
                    issues.append(f"`{bf.name}` 含上下文剧透词 `{kw}`")
            for pat in cfg.get("bracket_spoiler_patterns", []):
                if re.search(pat, f_joined):
                    issues.append(f"`{bf.name}` 含括号破题提示 `{pat}`")

        if biz_files:
            role_blob = "\n".join(all_role_texts)
            role_blob_no_commas = role_blob.replace(",", "")
            role_blob_low = role_blob.lower()

            for req_num in inv.get("must_contain_numbers", []) or []:
                try:
                    d_num = Decimal(str(req_num).replace(",", "").strip())
                    if not _number_matches_with_tol(d_num, role_blob_no_commas):
                        issues.append(f"缺失 `locked_invariants.must_contain_numbers` 锁定金额/数值：`{req_num}`")
                except Exception:
                    if str(req_num) not in role_blob_no_commas:
                        issues.append(f"缺失锁定数值：`{req_num}`")

            for req_tok in inv.get("must_contain_tokens", []) or []:
                s_tok = str(req_tok).strip()
                if s_tok and s_tok.lower() not in role_blob_low:
                    issues.append(f"缺失 `locked_invariants.must_contain_tokens` 锁定科目/标识：`{s_tok}`")

            for bad_tok in list(inv.get("forbid_tokens", []) or []) + list(inv.get("forbidden_accounts", []) or []):
                s_bad = str(bad_tok).strip()
                if s_bad and s_bad.lower() in role_blob_low:
                    issues.append(f"触犯 `locked_invariants.forbid_tokens/forbidden_accounts` 禁用科目/口径：`{s_bad}`")

            if inv.get("forbid_running_balance") is True:
                for bal_kw in ("期初余额", "期末余额", "滚动余额", "账户余额"):
                    if bal_kw in role_blob:
                        issues.append(f"非银行流水单据越界自造 `{bal_kw}` 字段（易与银行对账单冲突）")

            if _data_checks is not None and (
                inv.get("required_account_totals") or inv.get("allowed_sheets") or inv.get("forbidden_sheets")
            ):
                dc_res = _data_checks.check_role_outputs(cfo_dir / "dept_slices" / role, r_dir)
                for dc_iss in dc_res.get("issues", []):
                    if dc_iss not in issues and any(k in dc_iss for k in ("汇总不守恒", "汇总守恒失败", "未授权 Sheet", "禁止私建")):
                        issues.append(dc_iss)

            if inv.get("strict_uscc_only") is True and primary_usccs:
                found_usccs = set(re.findall(r"\b[159Y][1239]\d{6}[0-9A-HJ-NPQRTUWXY]{10}\b", role_blob))
                unexpected = found_usccs - primary_usccs
                if unexpected:
                    issues.append(f"检测到未在 entity_dict.json 登记的统一社会信用代码：{sorted(unexpected)}")

        role_metrics[role] = {
            "business_file_count": len(biz_files),
            "files": [p.name for p in biz_files],
            "max_sheet_rows": observed_max_rows,
            "invariants_checked": sorted(inv.keys()),
            "passed": len(issues) == 0,
        }
        if issues:
            role_issues[role] = issues

    failed_roles = sorted(role_issues.keys())
    return {
        "overall_passed": len(failed_roles) == 0,
        "checked_roles": roles,
        "failed_roles": failed_roles,
        "role_issues": role_issues,
        "role_metrics": role_metrics,
    }


def _extract_rubric_target_numbers(item: Dict[str, Any]) -> List[Decimal]:
    """Extract distinctive key numeric targets from a `rubric_ir.json` item for automated pre-scoring."""
    if isinstance(item.get("target_numbers"), list) and item["target_numbers"]:
        explicit: List[Decimal] = []
        for raw in item["target_numbers"]:
            try:
                explicit.append(Decimal(str(raw).replace(",", "").strip()))
            except Exception:
                pass
        return explicit
    if item.get("qualitative_only") is True:
        return []
    sf = item.get("six_fields") if isinstance(item.get("six_fields"), dict) else {}
    logic_txt = str(sf.get("逻辑/过程/子结果", "")) + "\n" + str(sf.get("核心规则", ""))
    if not logic_txt.strip():
        logic_txt = str(item.get("rubric_text", ""))
    # Remove M-references (M1..M20), R-references (R1.1), statute numbers (`第4条`, `2018年第9号`, `5年期`)
    cleaned = re.sub(r"\b[MR]0?\d+(?:\.\d+)?\b", " ", logic_txt)
    cleaned = re.sub(r"20\d{2}\s*年(?:第\s*\d+\s*号)?", " ", cleaned)
    cleaned = re.sub(r"第\s*\d+\s*[条款式项行号]", " ", cleaned)
    cleaned = re.sub(r"\d+\s*年期", " ", cleaned)
    cleaned = re.sub(r"±\s*\d+(?:\.\d+)?", " ", cleaned)
    cleaned = cleaned.replace(",", "")

    targets: List[Decimal] = []
    seen: Set[str] = set()
    for raw in re.findall(r"-?\d+(?:\.\d+)?", cleaned):
        if raw.lstrip("-") in _STATUTE_YEAR_IGNORE:
            continue
        try:
            val = Decimal(raw)
        except Exception:
            continue
        # Focus on meaningful monetary/day quantities (>= 50 or explicit 2-decimal figures != 0.01)
        has_two_dec = "." in raw and len(raw.split(".", 1)[1]) == 2
        if abs(val) < Decimal("50") and not (has_two_dec and abs(val) >= Decimal("1")):
            continue
        key = str(val.normalize())
        if key not in seen:
            seen.add(key)
            targets.append(val)
    return targets


def _inspect_single_blind_sample(sample_dir: Path, rubric_ir: Dict[str, Any]) -> Dict[str, Any]:
    files = [
        p for p in sorted(sample_dir.rglob("*"))
        if p.is_file() and not p.name.startswith("~$") and not p.name.startswith(".")
    ]
    texts: List[str] = []
    total_formulas = 0
    total_formula_errors = 0
    total_missing_cache = 0
    xlsx_count = 0
    docx_count = 0

    for f in files:
        suf = f.suffix.lower()
        if suf == ".xlsx":
            xlsx_count += 1
            try:
                xi = inspect_xlsx(f)
                texts.extend(xi["all_texts"])
                total_formulas += xi["formula_count"]
                total_formula_errors += xi["formula_error_count"]
                total_missing_cache += xi["missing_cache_count"]
            except Exception:
                pass
        elif suf == ".docx":
            docx_count += 1
            try:
                di = read_docx_tables_and_text(f)
                texts.append(di["full_text"])
                for tbl in di["tables"]:
                    for row in tbl:
                        texts.extend(row)
            except Exception:
                pass
        elif suf in (".json", ".md", ".txt", ".csv"):
            texts.append(f.read_text(encoding="utf-8", errors="ignore"))

    blob_no_commas = "\n".join(texts).replace(",", "")
    has_deliverables = (xlsx_count + docx_count) > 0 or bool(blob_no_commas.strip())

    auto_outcomes: Dict[str, Dict[str, Any]] = {}
    item_details: List[Dict[str, Any]] = []

    for item in rubric_ir.get("items", []):
        iid = item["id"]
        pts = Decimal(str(item["points"]))
        tpl = item.get("template", "A")
        is_qualitative = bool(item.get("qualitative_only"))
        targets = _extract_rubric_target_numbers(item)
        matched = [str(t) for t in targets if _number_matches_with_tol(t, blob_no_commas)]
        missed = [str(t) for t in targets if not _number_matches_with_tol(t, blob_no_commas)]

        # Check explicit trap_numbers (wrong/distractor figures that must trigger host review)
        matched_traps: List[str] = []
        for tr_raw in item.get("trap_numbers") or []:
            try:
                tr_dec = Decimal(str(tr_raw).replace(",", "").strip())
                if _number_matches_with_tol(tr_dec, blob_no_commas):
                    matched_traps.append(str(tr_raw))
            except Exception:
                if str(tr_raw) in blob_no_commas:
                    matched_traps.append(str(tr_raw))

        rub_blob = str(item.get("rubric_text", "")) + "\n" + json.dumps(item.get("six_fields", {}), ensure_ascii=False)
        has_trap_clause = any(kw in rub_blob for kw in ("不得分", "不得按", "仅敏感性", "仅作敏感性", "不能享受"))
        needs_review = has_trap_clause or bool(matched_traps)

        # Qualitative-only or zero-target items NEVER get silent auto-full-credit
        if is_qualitative or not targets:
            ratio = 0.0
            needs_review = True
            est_earned = Decimal("0")
            if tpl == "B":
                auto_outcomes[iid] = {"earned": 0.0}
            else:
                auto_outcomes[iid] = {"core_correct": False, "deduction": float(pts)}
        else:
            ratio = len(matched) / len(targets)
            if tpl == "B":
                # Non-cascading structural check: reward formula-driven self-consistent tables
                if not has_deliverables:
                    est_earned = Decimal("0")
                elif total_formula_errors == 0 and (ratio == 1.0 or (ratio >= 0.75 and not matched_traps)):
                    est_earned = pts
                    if matched_traps:
                        needs_review = True
                elif total_formulas > 0 and total_formula_errors == 0:
                    est_earned = (pts * Decimal("0.65")).quantize(Decimal("0.5"))
                    needs_review = True
                else:
                    est_earned = (pts * Decimal(str(round(ratio, 2)))).quantize(Decimal("0.5"))
                    needs_review = True
                auto_outcomes[iid] = {"earned": float(est_earned)}
            else:
                if ratio >= 0.85 and not matched_traps:
                    auto_outcomes[iid] = {"core_correct": True, "deduction": 0.0}
                    est_earned = pts
                elif ratio >= 0.40:
                    ded = float((pts * Decimal(str(1.0 - ratio))).quantize(Decimal("0.5")))
                    auto_outcomes[iid] = {"core_correct": True, "deduction": ded}
                    est_earned = max(Decimal("0"), pts - Decimal(str(ded)))
                    needs_review = True
                else:
                    auto_outcomes[iid] = {"core_correct": False, "deduction": float(pts)}
                    est_earned = Decimal("0")
                    needs_review = True

        item_details.append({
            "id": iid,
            "template": tpl,
            "max_points": float(pts),
            "estimated_points": float(est_earned),
            "target_hit_ratio": round(ratio, 4),
            "matched_targets": matched,
            "missed_targets": missed,
            "matched_traps": matched_traps,
            "qualitative_only": is_qualitative or (not targets),
            "needs_host_review": needs_review,
        })

    global_pen: Dict[str, float] = {}
    if xlsx_count > 0 and (total_formulas == 0 or total_formula_errors > 0):
        global_pen["D2_formula_defect"] = 5.0

    # Estimate quality dimension scores when N > 0 (flagged for host review)
    est_quality_scores: Optional[Dict[str, float]] = None
    q_dims = rubric_ir.get("quality_dimensions") or rubric_ir.get("quality_items") or []
    n_param = int(rubric_ir.get("n_param", 0) or 0)
    if (isinstance(q_dims, list) and q_dims) or n_param > 0:
        est_quality_scores = {}
        if isinstance(q_dims, list) and q_dims:
            for qd in q_dims:
                if isinstance(qd, dict):
                    qid = str(qd.get("id") or qd.get("name") or "")
                    qpts = float(qd.get("points", 4))
                    est_quality_scores[qid] = qpts if (has_deliverables and total_formula_errors == 0) else 0.0
        else:
            for idx_q in range(1, n_param + 1):
                est_quality_scores[f"Q{idx_q}"] = 4.0 if (has_deliverables and total_formula_errors == 0) else 0.0

    scored = score_submission(rubric_ir, auto_outcomes, global_penalties=global_pen, quality_scores=est_quality_scores)
    return {
        "sample_id": sample_dir.name,
        "sample_dir": str(sample_dir),
        "file_count": len(files),
        "xlsx_count": xlsx_count,
        "docx_count": docx_count,
        "formula_count": total_formulas,
        "formula_error_count": total_formula_errors,
        "missing_cache_count": total_missing_cache,
        "estimated_score": scored["final_score"],
        "issue_deductions": scored["issue_deductions"],
        "leverage_cap_respected": scored["leverage_cap_respected"],
        "auto_outcomes_seed": auto_outcomes,
        "items": item_details,
    }


def prescore_blind_submissions(teacher_dir: Path, blind_dir: Path) -> Dict[str, Any]:
    """Deterministically pre-score 1..K blind submissions against `rubric_ir.json` for `06_adjudicator`."""
    teacher_dir = teacher_dir.resolve()
    blind_dir = blind_dir.resolve()
    ir_candidates = [teacher_dir / "rubric_ir.json", teacher_dir / "题目标准答案" / "rubric_ir.json"]
    ir_path = next((p for p in ir_candidates if p.is_file()), None)
    if ir_path is None:
        return {"available": False, "reason": "rubric_ir.json not found"}

    try:
        rubric_ir = json.loads(ir_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {"available": False, "reason": f"invalid rubric_ir.json: {exc}"}

    samples_root = blind_dir / "samples"
    sample_dirs: List[Path] = []
    if samples_root.is_dir():
        sample_dirs = [p for p in sorted(samples_root.iterdir()) if p.is_dir() and not p.name.startswith(".")]
    if not sample_dirs:
        sub = blind_dir / "blind_submission"
        sample_dirs = [sub if sub.is_dir() else blind_dir]

    sample_reports = [_inspect_single_blind_sample(sd, rubric_ir) for sd in sample_dirs]
    scores = [float(r["estimated_score"]) for r in sample_reports]
    sorted_scores = sorted(scores)
    n = len(sorted_scores)
    mean_sc = round(sum(scores) / n, 2) if n else 0.0
    median_sc = (
        sorted_scores[n // 2]
        if n % 2 == 1
        else round((sorted_scores[n // 2 - 1] + sorted_scores[n // 2]) / 2.0, 2)
    ) if n else 0.0

    consensus_pass: List[str] = []
    suspect_data_bugs: List[str] = []
    review_focus: List[str] = []

    for idx, item in enumerate(rubric_ir.get("items", [])):
        iid = item["id"]
        per_sample_pts = [sr["items"][idx]["estimated_points"] for sr in sample_reports]
        max_p = float(item["points"])
        all_full = (
            all(p == max_p and not sr["items"][idx]["needs_host_review"] for p, sr in zip(per_sample_pts, sample_reports))
            and all(sr["formula_error_count"] == 0 for sr in sample_reports)
        )
        all_zero_with_formulas = (
            all(p == 0.0 for p in per_sample_pts)
            and not any(sr["items"][idx].get("qualitative_only") for sr in sample_reports)
            and any(sr["formula_count"] > 0 and sr["formula_error_count"] == 0 for sr in sample_reports)
        )
        if all_full:
            consensus_pass.append(iid)
        elif all_zero_with_formulas:
            suspect_data_bugs.append(iid)
            review_focus.append(iid)
        else:
            review_focus.append(iid)

    return {
        "available": True,
        "problem_id": rubric_ir.get("problem_id"),
        "sample_count": n,
        "sample_scores": scores,
        "mean_estimated_score": mean_sc,
        "median_estimated_score": median_sc,
        "min_estimated_score": min(scores) if scores else 0.0,
        "max_estimated_score": max(scores) if scores else 0.0,
        "score_spread": round((max(scores) - min(scores)), 2) if scores else 0.0,
        "consensus_full_credit_items": consensus_pass,
        "suspect_data_bug_items": suspect_data_bugs,
        "disputed_items_for_host_review": review_focus,
        "adjudicator_guidance": (
            "consensus_full_credit_items 已在所有裸考样本中100%命中目标数值且零公式报错，可快速抽检放行；"
            "suspect_data_bug_items 在所有有效公式答卷中均得0分，必须优先回读原始M1-Mn排查[D]类底层数据冲突。"
        ),
        "samples": sample_reports,
    }


# ---------------------------------------------------------------------------
# 5. Master 14-Point Audit Entrypoint
# ---------------------------------------------------------------------------

def _detect_deliverable_mode(problem_dir: Path) -> str:
    for meta_name in ("package_meta.json", "package_manifest.json", "_provenance.json"):
        p = problem_dir / meta_name
        if p.is_file():
            try:
                mode = str(json.loads(p.read_text(encoding="utf-8")).get("deliverable_mode", "")).strip()
                if mode in ("excel_and_word", "word_only", "md_csv"):
                    return mode
            except json.JSONDecodeError:
                pass
    return "excel_and_word"


def audit_problem_dir(
    problem_dir: Path,
    old_numbers: Optional[List[str]] = None,
    *,
    factory_id: str = "finance_bench",
    strict_new: bool = False,
    spoiler_file: Optional[Path] = None,
) -> Dict[str, Any]:
    problem_dir = problem_dir.resolve()
    if not problem_dir.is_dir():
        return {"overall_passed": False, "error": f"目录不存在：{problem_dir}"}

    cfg = _load_spoiler_cfg(factory_id, spoiler_file=spoiler_file)
    deliverable_mode = _detect_deliverable_mode(problem_dir)

    strict_input = problem_dir / "题目输入资料"
    strict_answer = problem_dir / "题目标准答案"
    input_dir = strict_input if strict_input.is_dir() else None
    answer_dir = strict_answer if strict_answer.is_dir() else None
    docx_candidates = [p for p in sorted(problem_dir.glob("*.docx")) if not p.name.startswith("~$")]
    problem_docx = next(
        (p for p in docx_candidates if "题目" in p.name or "出题表" in p.name),
        docx_candidates[0] if docx_candidates else None,
    )
    golden_excels = [p for p in sorted(answer_dir.glob("*.xlsx")) if not p.name.startswith("~$")] if answer_dir else []
    excel_res = [verify_golden_excel(x) for x in golden_excels]
    golden_nums: List[Decimal] = []
    for r in excel_res:
        golden_nums.extend(r.get("formula_cached_numbers", []))

    docx_res = (
        verify_problem_docx(
            problem_docx,
            spoiler_cfg=cfg,
            strict_new=strict_new,
            golden_excel_numbers=golden_nums,
        )
        if problem_docx
        else {"passed": False, "error": "根目录未找到出题表 .docx", "m_citations": []}
    )
    iso_res = verify_inputs_and_isolation(
        problem_dir,
        input_dir,
        answer_dir,
        docx_res.get("m_citations", []),
        old_numbers,
        spoiler_cfg=cfg,
        strict_new=strict_new,
    )
    if input_dir is None:
        iso_res["isolation_issues"].append("根目录必须严格存在 `题目输入资料/` 目录（严禁改名为 输入材料/ 或多嵌套一层题号目录）")
    if answer_dir is None:
        iso_res["isolation_issues"].append("根目录必须严格存在 `题目标准答案/` 目录")

    # Resolve rubric_ir.json in BOTH root and 题目标准答案/
    ir_candidates = [problem_dir / "rubric_ir.json"]
    if answer_dir is not None:
        ir_candidates.append(answer_dir / "rubric_ir.json")
    ir_path = next((p for p in ir_candidates if p.is_file()), None)
    exp_pts = Decimal(str(docx_res.get("expected_task_points", 100)))
    if ir_path is not None:
        ir_res: Optional[Dict[str, Any]] = check_rubric_ir_health(
            json.loads(ir_path.read_text(encoding="utf-8")),
            expected_task_points=exp_pts,
        )
    elif strict_new:
        ir_res = {"passed": False, "total_points": 0.0, "issues": ["新产出题目必须在 `题目标准答案/rubric_ir.json` 提供结构化评分 IR"]}
    else:
        ir_res = None

    requires_excel = deliverable_mode == "excel_and_word"
    has_non_excel_ans = bool(answer_dir and any(p.is_file() and not p.name.startswith("~$") for p in answer_dir.iterdir()))

    dc = docx_res.get("checks", {})
    checklist = {
        "01_table_2x9_structure": bool(dc.get("table_2_cols") and dc.get("table_min_9_rows") and dc.get("solution_and_answer_nonempty")),
        "02_eight_section_prompt": bool(dc.get("eight_sections_complete")),
        "03_six_rubric_items_full": bool(dc.get("six_rubric_items_present")),
        "04_points_sum_100": bool(dc.get("sub_points_sum_100") and dc.get("r_points_sum_100") and dc.get("quality_dim_clause_ok", True)),
        "05_rubric_within_2500": bool(dc.get("rubric_within_budget")),
        "06_global_d1_d2_and_anti_cascade": bool(dc.get("has_global_d1_d2") and dc.get("has_anti_cascade_clause")),
        "07_disk_formulas_gt_zero": (len(excel_res) > 0 and all(r["formula_count"] > 0 and (r["manifest_match"] is not False) for r in excel_res)) if requires_excel else has_non_excel_ans,
        "08_cached_values_complete": (len(excel_res) > 0 and all(r["missing_cache_count"] == 0 for r in excel_res)) if requires_excel else has_non_excel_ans,
        "09_zero_formula_errors": (len(excel_res) > 0 and all(r["formula_error_count"] == 0 for r in excel_res)) if requires_excel else has_non_excel_ans,
        "10_physical_isolation_clean": len(iso_res["isolation_issues"]) == 0,
        "11_zero_spoilers_and_precomputed": not (iso_res["spoiler_hits"] or iso_res["precomputed_header_hits"] or iso_res["forbidden_sheet_hits"]),
        "12_m_citations_verifiable": len(iso_res["missing_m_citations"]) == 0,
        "13_zero_old_number_residuals": len(iso_res["old_number_residuals"]) == 0,
        "14_prompt_locked_zero_coaching": bool(dc.get("prompt_within_budget") and dc.get("zero_prompt_coaching_spoilers")),
    }
    if ir_res is not None and not ir_res["passed"]:
        checklist["06_global_d1_d2_and_anti_cascade"] = False

    # Strip Decimal objects before JSON serialization
    clean_excel_res = [{k: v for k, v in r.items() if k != "formula_cached_numbers"} for r in excel_res]
    failed = [k for k, ok in checklist.items() if not ok]
    return {
        "problem_dir": str(problem_dir),
        "factory_id": factory_id,
        "strict_new": strict_new,
        "deliverable_mode": deliverable_mode,
        "overall_passed": len(failed) == 0 and (ir_res is None or ir_res["passed"]),
        "passed_count": sum(1 for v in checklist.values() if v),
        "total_gates": len(checklist),
        "failed_gates": failed,
        "checklist": checklist,
        "details": {"docx": docx_res, "excel": clean_excel_res, "isolation_and_spoilers": iso_res, "rubric_ir": ir_res},
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Swarm-RSI 14-point read-only problem verifier & Decimal scorer")
    parser.add_argument("problem_dir", nargs="?", type=Path, default=None)
    parser.add_argument("--factory", default="finance_bench")
    parser.add_argument("--strict-new", action="store_true", help="对新生成题目强制要求六项全称、四栏数字闭环与 rubric_ir.json")
    parser.add_argument("--spoiler-file", type=Path, default=None, help="显式指定 spoiler_patterns.json 路径（沙盒内直调时使用）")
    parser.add_argument("--old-numbers", default="", help="逗号分隔旧口径特有数字")
    parser.add_argument("--score-ir", type=Path, default=None, help="确定性算分模式：传入 rubric_ir.json 路径")
    parser.add_argument("--outcomes", type=Path, default=None, help="确定性算分模式：传入逐小点判定 outcomes.json 路径")
    parser.add_argument("--check-dept", type=Path, default=None, help="03_dept_sim 跨表一致性门禁：传入 03 产出目录")
    parser.add_argument("--cfo-dir", type=Path, default=None, help="配合 --check-dept 使用：传入 02_cfo 产出目录")
    parser.add_argument("--prescore-blind", type=Path, default=None, help="06 前置多样本自动预评分：传入 05_blind_solver 产出目录")
    parser.add_argument("--teacher-dir", type=Path, default=None, help="配合 --prescore-blind 使用：传入 04_teacher 产出目录")
    args = parser.parse_args(argv)

    if args.check_dept is not None:
        if args.cfo_dir is None:
            parser.error("--check-dept 需要配合 --cfo-dir <02_cfo_dir> 使用")
        d_res = verify_dept_consistency(args.cfo_dir, args.check_dept, factory_id=args.factory)
        print(json.dumps(d_res, ensure_ascii=False, indent=2))
        return 0 if d_res["overall_passed"] else 2

    if args.prescore_blind is not None:
        if args.teacher_dir is None:
            parser.error("--prescore-blind 需要配合 --teacher-dir <04_teacher_dir> 使用")
        p_res = prescore_blind_submissions(args.teacher_dir, args.prescore_blind)
        print(json.dumps(p_res, ensure_ascii=False, indent=2))
        return 0

    if args.score_ir is not None:
        if args.outcomes is None:
            parser.error("--score-ir 需要配合 --outcomes <outcomes.json> 使用")
        ir_data = json.loads(args.score_ir.read_text(encoding="utf-8"))
        out_data = json.loads(args.outcomes.read_text(encoding="utf-8"))
        penalties = out_data.get("global_penalties") if isinstance(out_data, dict) and "items" in out_data else None
        q_scores = out_data.get("quality_scores") if isinstance(out_data, dict) and "items" in out_data else None
        items_map = out_data["items"] if isinstance(out_data, dict) and "items" in out_data else out_data
        scored = score_submission(ir_data, items_map, global_penalties=penalties, quality_scores=q_scores)
        print(json.dumps(scored, ensure_ascii=False, indent=2))
        return 0

    if args.problem_dir is None:
        parser.error("请提供待体检的 problem_dir 路径")

    old_nums = [x.strip() for x in args.old_numbers.split(",") if x.strip()]
    res = audit_problem_dir(
        args.problem_dir,
        old_numbers=old_nums,
        factory_id=args.factory,
        strict_new=args.strict_new,
        spoiler_file=args.spoiler_file,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["overall_passed"] else 2


if __name__ == "__main__":
    sys.exit(main())
