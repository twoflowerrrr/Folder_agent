#!/usr/bin/env python3
"""Template-driven Standard Answer Workbook & `_公式清单.json` Builder for `04_teacher`.

Eliminates slow manual Excel formula drafting and off-by-one manifest mismatches.
Pure Python stdlib (zero pip dependencies, zero business data).

Modes:
  1. Build `.xlsx` + `_公式清单.json` from `answer_workbook_spec.json` (from `02_cfo` or `04_teacher`):
       python3 tools/answer_builder.py build spec.json \
         --out-xlsx outputs/题目标准答案/<ID>-标准答案.xlsx \
         --out-manifest outputs/题目标准答案/_公式清单.json

     Supports BOTH:
       - Direct row grids: `{"sheets": [{"name": "汇总", "rows": [["项目","金额"], ["净额", 630000], ["计税基础", "=B2/0.9"]]}]}`
       - Symbolic KV ledgers: `{"kv_sheets": [{"name": "精算底稿", "items": [{"key": "net", "label": "许可费净额", "value": 630000.0}, {"key": "base", "label": "计税基础", "formula": "={net}/(1-0.10)", "unit": "元", "source": "M1"}]}]}`
         where `{key}` placeholders are automatically compiled into exact Excel cell coordinates (`B2`, `B3`, ...)!

  2. Recalculate & sync `_公式清单.json` from any existing `.xlsx`:
       python3 tools/answer_builder.py sync-manifest outputs/题目标准答案/<ID>-标准答案.xlsx \
         --out-manifest outputs/题目标准答案/_公式清单.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
if (_HERE.parent.parent / "_shared" / "tools").is_dir():
    sys.path.insert(1, str(_HERE.parent.parent / "_shared" / "tools"))
import ooxml_helper  # type: ignore

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
ERR_TOKENS = ("#REF!", "#NAME?", "#VALUE!", "#DIV/0!", "#N/A", "#NUM!")


def _compile_kv_sheet(kv_spec: Dict[str, Any]) -> Tuple[str, List[List[Any]]]:
    name = str(kv_spec.get("name", "标准答案测算"))[:31]
    headers = kv_spec.get("headers") or ["项目", "金额/数值", "单位", "依据/公式说明"]
    rows: List[List[Any]] = [list(headers)]
    key_to_cell: Dict[str, str] = {}

    raw_items: Sequence[Dict[str, Any]] = kv_spec.get("items", [])
    # First pass: assign row numbers (1-based; row 1 is header -> items start at row 2, value in col B)
    for idx, item in enumerate(raw_items, start=2):
        k = str(item.get("key", "")).strip()
        if k:
            key_to_cell[k] = f"B{idx}"

    # Second pass: resolve `{key}` symbolic formulas into exact cell references
    for item in raw_items:
        label = str(item.get("label") or item.get("key") or "")
        unit = str(item.get("unit", "元"))
        note = str(item.get("source") or item.get("note") or "")
        if "formula" in item and item["formula"] is not None and str(item["formula"]).strip():
            f_str = str(item["formula"]).strip()
            if not f_str.startswith("="):
                f_str = "=" + f_str
            f_compiled = re.sub(
                r"\{([A-Za-z0-9_]+)\}",
                lambda m: key_to_cell.get(m.group(1), m.group(0)),
                f_str,
            )
            val_cell: Any = f_compiled
        else:
            val_cell = item.get("value", 0.0)
        rows.append([label, val_cell, unit, note])
    return name, rows


def extract_formulas_and_validate(xlsx_path: Path) -> Dict[str, Any]:
    """Inspect disk OOXML `.xlsx`, ensuring `<v>` caches exist, and return exact `_公式清单.json` structure."""
    formulas: List[Dict[str, Any]] = []
    missing_cache: List[str] = []
    errors: List[str] = []

    with zipfile.ZipFile(xlsx_path, "r") as zf:
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        rels: Dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in zf.namelist():
            for rel in ET.fromstring(zf.read("xl/_rels/workbook.xml.rels")):
                rid, target = rel.attrib.get("Id"), rel.attrib.get("Target", "")
                if rid and target:
                    clean = target.lstrip("/")
                    rels[rid] = clean if clean.startswith("xl/") else f"xl/{clean}"
        for idx, sh in enumerate(wb_root.findall(f".//{{{NS_MAIN}}}sheet"), start=1):
            sname = sh.attrib.get("name", f"Sheet{idx}")
            xml_p = rels.get(sh.attrib.get(f"{{{NS_REL}}}id"), f"xl/worksheets/sheet{idx}.xml")
            if xml_p not in zf.namelist():
                continue
            root = ET.fromstring(zf.read(xml_p))
            for c_el in root.findall(f".//{{{NS_MAIN}}}c"):
                coord = c_el.attrib.get("r", "")
                ctype = c_el.attrib.get("t", "")
                f_el = c_el.find(f"{{{NS_MAIN}}}f")
                v_el = c_el.find(f"{{{NS_MAIN}}}v")
                val_txt = (v_el.text or "").strip() if v_el is not None and v_el.text else ""
                if ctype == "e" or any(tok in val_txt for tok in ERR_TOKENS):
                    errors.append(f"{sname}!{coord}={val_txt}")
                if f_el is not None and ((f_el.text and f_el.text.strip()) or f_el.attrib.get("t") == "shared"):
                    is_empty_str = (v_el is not None and ctype == "str")
                    if v_el is None or (not is_empty_str and not val_txt):
                        missing_cache.append(f"{sname}!{coord}")
                    formulas.append({
                        "sheet": sname,
                        "cell": coord,
                        "formula": "=" + (f_el.text or "[shared]").strip(),
                        "cached_value": val_txt,
                    })

    return {
        "count": len(formulas),
        "formulas": formulas,
        "missing_cache": missing_cache,
        "formula_errors": errors,
        "passed": len(formulas) > 0 and not missing_cache and not errors,
    }


def sync_manifest(xlsx_path: Path, out_manifest: Path, *, recalc_if_needed: bool = True) -> Dict[str, Any]:
    res = extract_formulas_and_validate(xlsx_path)
    if recalc_if_needed and (res["missing_cache"] or res["count"] > 0):
        if res["missing_cache"]:
            ooxml_helper.recalc_xlsx(xlsx_path)
            res = extract_formulas_and_validate(xlsx_path)
    manifest_payload = {
        "count": res["count"],
        "formulas": res["formulas"],
    }
    out_manifest.parent.mkdir(parents=True, exist_ok=True)
    out_manifest.write_text(json.dumps(manifest_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return res


def build_from_spec(spec_path: Path, out_xlsx: Path, out_manifest: Path) -> Dict[str, Any]:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    sheets: List[Tuple[str, Sequence[Sequence[Any]]]] = []

    for kv in spec.get("kv_sheets", []) or []:
        sheets.append(_compile_kv_sheet(kv))
    for sh in spec.get("sheets", []) or []:
        sheets.append((str(sh.get("name", "Sheet"))[:31], sh.get("rows", [])))

    if not sheets:
        raise ValueError(f"`{spec_path}` 未包含有效的 `kv_sheets` 或 `sheets` 定义")

    ooxml_helper.write_xlsx(out_xlsx, sheets, header_row=int(spec.get("header_row", 1)), recalc=True)
    return sync_manifest(out_xlsx, out_manifest, recalc_if_needed=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="Build or sync standard-answer .xlsx and _公式清单.json")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_b = sub.add_parser("build", help="从 JSON 规范直接生成全公式标准答案 .xlsx 与精确 _公式清单.json")
    p_b.add_argument("spec", type=Path)
    p_b.add_argument("--out-xlsx", type=Path, required=True)
    p_b.add_argument("--out-manifest", type=Path, required=True)

    p_s = sub.add_parser("sync-manifest", help="对已有 .xlsx 执行重算校验并自动导出 100% 匹配的 _公式清单.json")
    p_s.add_argument("xlsx", type=Path)
    p_s.add_argument("--out-manifest", type=Path, required=True)

    args = ap.parse_args()
    if args.cmd == "build":
        res = build_from_spec(args.spec, args.out_xlsx, args.out_manifest)
    else:
        res = sync_manifest(args.xlsx, args.out_manifest)

    print(json.dumps({
        "passed": res["passed"],
        "formula_count": res["count"],
        "missing_cache_count": len(res["missing_cache"]),
        "formula_error_count": len(res["formula_errors"]),
        "sample_cached_outputs": res["formulas"][-12:],
    }, ensure_ascii=False, indent=2))
    return 0 if res["passed"] else 2


if __name__ == "__main__":
    sys.exit(main())
