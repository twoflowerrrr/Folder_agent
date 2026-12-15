#!/usr/bin/env python3
"""Zero-dependency pure-stdlib OOXML (.xlsx / .docx) builder & reader + LibreOffice recalc.

Stateless shared tool for Swarm-RSI workers (zero business data).
Usage inside sandbox:
    import sys; sys.path.insert(0, "tools")
    from ooxml_helper import write_xlsx, write_docx, read_xlsx, read_docx, recalc_xlsx
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import warnings
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union


_INVALID_SHEET_CHARS_RE = re.compile(r"[\\/?*\[\]:]")
_CELL_COL_RE = re.compile(r"^([A-Za-z]+)")


def _sanitize_sheet_name(name: Any, fallback_idx: int = 1) -> str:
    cleaned = _INVALID_SHEET_CHARS_RE.sub("_", str(name or "").strip()).strip("'")
    cleaned = cleaned[:31].strip()
    return cleaned or f"Sheet{fallback_idx}"


def _col_index_0based(cell_ref: str) -> Optional[int]:
    m = _CELL_COL_RE.match(cell_ref or "")
    if not m:
        return None
    idx = 0
    for ch in m.group(1).upper():
        idx = idx * 26 + (ord(ch) - 64)
    return idx - 1


def _esc(text: Any) -> str:
    s = "" if text is None else str(text)
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _col_letter(idx_1based: int) -> str:
    out = ""
    n = idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def find_soffice() -> Optional[str]:
    for cand in (
        os.environ.get("RSI_SOFFICE_BIN", ""),
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
        shutil.which("soffice") or "",
        shutil.which("libreoffice") or "",
    ):
        if cand and Path(cand).exists():
            return str(cand)
    return None


def recalc_xlsx(path: Union[str, Path]) -> bool:
    """Recalculate all Excel formulas via headless LibreOffice so disk `<v>` caches are complete."""
    p = Path(path).resolve()
    soffice = find_soffice()
    if not soffice or not p.is_file():
        return False
    with tempfile.TemporaryDirectory(prefix="rsi_lo_") as td:
        td_path = Path(td)
        prof = td_path / "profile"
        out_dir = td_path / "out"
        prof.mkdir()
        out_dir.mkdir()
        proc = subprocess.run(
            [
                soffice,
                f"-env:UserInstallation=file://{prof}",
                "--headless",
                "--norestore",
                "--nofirststartwizard",
                "--convert-to",
                "xlsx",
                "--outdir",
                str(out_dir),
                str(p),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        converted = out_dir / p.name
        if proc.returncode == 0 and converted.is_file():
            shutil.copy2(converted, p)
            return True
    return False


_XLSX_STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="3">
    <font><sz val="10"/><name val="Arial"/></font>
    <font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Arial"/></font>
    <font><b/><sz val="11"/><name val="Arial"/></font>
  </fonts>
  <fills count="4">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF1F4E78"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFFF2CC"/><bgColor indexed="64"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border>
      <left style="thin"><color rgb="FFD9D9D9"/></left>
      <right style="thin"><color rgb="FFD9D9D9"/></right>
      <top style="thin"><color rgb="FFD9D9D9"/></top>
      <bottom style="thin"><color rgb="FFD9D9D9"/></bottom>
      <diagonal/>
    </border>
  </borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="5">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>
    <xf numFmtId="4" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
    <xf numFmtId="4" fontId="0" fillId="3" borderId="1" xfId="0" applyNumberFormat="1" applyFill="1" applyBorder="1"/>
  </cellXfs>
</styleSheet>
"""


def write_xlsx(
    path: Union[str, Path],
    sheets: Sequence[Tuple[str, Sequence[Sequence[Any]]]],
    *,
    header_row: int = 1,
    recalc: bool = True,
    strict_recalc: bool = False,
) -> Path:
    """Write a styled multi-sheet `.xlsx` workbook with real `<f>` formulas and optional LibreOffice recalc.

    Args:
        path: Output `.xlsx` path.
        sheets: List of `(sheet_name, rows)` where each cell can be str, int, float, Decimal,
                None, or a formula string starting with `'='` (e.g. `'=SUM(B2:B10)'`).
        header_row: 1-based row index styled as dark-blue table header (0 to disable).
        recalc: If True and any formula is present, run headless LibreOffice to write `<v>` caches.
    """
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    has_any_formula = False
    sheet_xmls: List[Tuple[str, bytes]] = []
    sheet_entries: List[str] = []
    rel_entries: List[str] = []
    ct_entries: List[str] = []

    for s_idx, (sh_name, rows) in enumerate(sheets, start=1):
        safe_name = _sanitize_sheet_name(sh_name, s_idx)
        max_cols = max((len(r) for r in rows), default=1)
        max_rows = max(len(rows), 1)
        col_widths = [14] * max_cols
        xml_rows: List[str] = []

        for r_idx, row in enumerate(rows, start=1):
            cells: List[str] = []
            for c_idx, val in enumerate(row, start=1):
                if val is None or val == "":
                    continue
                ref = f"{_col_letter(c_idx)}{r_idx}"
                if isinstance(val, str) and val.startswith("="):
                    has_any_formula = True
                    style_id = 3
                    cells.append(f'<c r="{ref}" s="{style_id}"><f>{_esc(val[1:])}</f></c>')
                    col_widths[c_idx - 1] = max(col_widths[c_idx - 1], 16)
                elif isinstance(val, bool):
                    cells.append(f'<c r="{ref}" s="0" t="b"><v>{"1" if val else "0"}</v></c>')
                elif isinstance(val, (int, float)) or type(val).__name__ == "Decimal":
                    style_id = 1 if r_idx == header_row else 3
                    cells.append(f'<c r="{ref}" s="{style_id}" t="n"><v>{val}</v></c>')
                    col_widths[c_idx - 1] = max(col_widths[c_idx - 1], min(len(str(val)) + 4, 24))
                else:
                    s_val = str(val)
                    style_id = 1 if r_idx == header_row else (2 if r_idx == 1 and header_row > 1 else 0)
                    cells.append(f'<c r="{ref}" s="{style_id}" t="inlineStr"><is><t>{_esc(s_val)}</t></is></c>')
                    col_widths[c_idx - 1] = max(col_widths[c_idx - 1], min(len(s_val) * 2 + 4, 42))
            ht = ' ht="24" customHeight="1"' if r_idx == header_row else ""
            xml_rows.append(f'<row r="{r_idx}"{ht}>{"".join(cells)}</row>')

        cols_xml = "".join(
            f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
            for i, w in enumerate(col_widths, start=1)
        )
        dim = f"A1:{_col_letter(max_cols)}{max_rows}"
        sh_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<dimension ref="{dim}"/>'
            '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'
            '<sheetFormatPr defaultRowHeight="16"/>'
            f'<cols>{cols_xml}</cols>'
            f'<sheetData>{"".join(xml_rows)}</sheetData>'
            '</worksheet>'
        ).encode("utf-8")
        sheet_xmls.append((f"xl/worksheets/sheet{s_idx}.xml", sh_xml))
        sheet_entries.append(
            f'<sheet name="{_esc(safe_name)}" sheetId="{s_idx}" '
            f'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:id="rId{s_idx}"/>'
        )
        rel_entries.append(
            f'<Relationship Id="rId{s_idx}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{s_idx}.xml"/>'
        )
        ct_entries.append(
            f'<Override PartName="/xl/worksheets/sheet{s_idx}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )

    style_rid = f"rId{len(sheets) + 1}"
    rel_entries.append(
        f'<Relationship Id="{style_rid}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        + "".join(ct_entries)
        + "</Types>"
    ).encode("utf-8")
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    ).encode("utf-8")
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheets>{"".join(sheet_entries)}</sheets>'
        '<calcPr calcId="191029" fullCalcOnLoad="1"/>'
        "</workbook>"
    ).encode("utf-8")
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(rel_entries)
        + "</Relationships>"
    ).encode("utf-8")

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/styles.xml", _XLSX_STYLES_XML.encode("utf-8"))
        for fname, raw in sheet_xmls:
            zf.writestr(fname, raw)

    if recalc and has_any_formula:
        ok = recalc_xlsx(out_path)
        if not ok:
            msg = f"recalc_xlsx failed for {out_path}; formula cached <v> values may be missing."
            if strict_recalc:
                raise RuntimeError(msg)
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
    return out_path


def _w_para(text: str, *, bold: bool = False) -> str:
    lines = str(text or "").split("\n")
    out = []
    rpr = "<w:rPr><w:b/></w:rPr>" if bold else ""
    for ln in lines:
        out.append(f'<w:p><w:r>{rpr}<w:t xml:space="preserve">{_esc(ln)}</w:t></w:r></w:p>')
    return "".join(out) or "<w:p/>"


def write_docx(
    path: Union[str, Path],
    *,
    paragraphs: Optional[Sequence[str]] = None,
    tables: Optional[Sequence[Sequence[Sequence[Any]]]] = None,
) -> Path:
    """Write a clean, valid OOXML `.docx` document with paragraphs and/or tables."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    body_parts: List[str] = []

    for p in paragraphs or []:
        body_parts.append(_w_para(str(p)))

    for tbl in tables or []:
        rows_xml: List[str] = []
        for r_idx, row in enumerate(tbl):
            tcs: List[str] = []
            for c_idx, cell_val in enumerate(row):
                is_hdr = (r_idx == 0 and len(row) > 2) or (c_idx == 0 and len(row) == 2)
                tcs.append(f"<w:tc>{_w_para(str(cell_val or ''), bold=is_hdr)}</w:tc>")
            rows_xml.append(f"<w:tr>{''.join(tcs)}</w:tr>")
        tbl_pr = (
            "<w:tblPr>"
            '<w:tblBorders>'
            '<w:top w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
            '<w:left w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
            '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
            '<w:right w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
            '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
            "</w:tblBorders>"
            "</w:tblPr>"
        )
        body_parts.append(f"<w:tbl>{tbl_pr}{''.join(rows_xml)}</w:tbl>")

    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{''.join(body_parts)}<w:sectPr/></w:body>"
        "</w:document>"
    ).encode("utf-8")
    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    ).encode("utf-8")
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    ).encode("utf-8")

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct_xml)
        zf.writestr("_rels/.rels", rels_xml)
        zf.writestr("word/document.xml", doc_xml)
    return out_path


def read_xlsx(path: Union[str, Path]) -> Dict[str, List[List[str]]]:
    """Read all sheets of an `.xlsx` workbook as `{sheet_name: [[cell_str, ...], ...]}`."""
    p = Path(path)
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    out: Dict[str, List[List[str]]] = {}
    with zipfile.ZipFile(p, "r") as zf:
        ss: List[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            r = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in r:
                ss.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")))
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rid_map = {el.attrib["Id"]: el.attrib["Target"] for el in rels}
        for sh in wb.iter():
            if not sh.tag.endswith("}sheet"):
                continue
            name = sh.attrib["name"]
            rid = [v for k, v in sh.attrib.items() if k.endswith("}id")][0]
            target = "xl/" + rid_map[rid].lstrip("/")
            if target.startswith("xl/xl/"):
                target = target[3:]
            sr = ET.fromstring(zf.read(target))
            rows_out: List[List[str]] = []
            for row in sr.findall(f".//{{{ns}}}row"):
                r_vals: List[str] = []
                for c in row.findall(f"{{{ns}}}c"):
                    col_idx = _col_index_0based(c.attrib.get("r", ""))
                    if col_idx is not None and col_idx > len(r_vals):
                        r_vals.extend([""] * (col_idx - len(r_vals)))
                    t = c.attrib.get("t", "")
                    v = c.find(f"{{{ns}}}v")
                    is_el = c.find(f"{{{ns}}}is")
                    if t == "s" and v is not None and v.text:
                        cell_str = ss[int(v.text)]
                    elif t == "b" and v is not None and v.text is not None:
                        cell_str = "TRUE" if v.text.strip() in ("1", "true", "TRUE") else "FALSE"
                    elif t == "inlineStr" and is_el is not None:
                        cell_str = "".join(x.text or "" for x in is_el.iter() if x.tag.endswith("}t"))
                    elif v is not None and v.text is not None:
                        cell_str = v.text
                    else:
                        cell_str = ""
                    if col_idx is not None and col_idx < len(r_vals):
                        r_vals[col_idx] = cell_str
                    else:
                        r_vals.append(cell_str)
                if any(x != "" for x in r_vals):
                    rows_out.append(r_vals)
            out[name] = rows_out
    return out


def read_docx(path: Union[str, Path]) -> Dict[str, Any]:
    """Read paragraphs and tables from a `.docx` file."""
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    with zipfile.ZipFile(Path(path), "r") as zf:
        root = ET.fromstring(zf.read("word/document.xml"))
    tables: List[List[List[str]]] = []
    for tbl in root.findall(f".//{{{ns}}}tbl"):
        t_rows: List[List[str]] = []
        for tr in tbl.findall(f"./{{{ns}}}tr"):
            cells = []
            for tc in tr.findall(f"./{{{ns}}}tc"):
                ps = [
                    "".join(t.text or "" for t in p.findall(f".//{{{ns}}}t")).strip()
                    for p in tc.findall(f".//{{{ns}}}p")
                ]
                cells.append("\n".join(x for x in ps if x))
            if cells:
                t_rows.append(cells)
        if t_rows:
            tables.append(t_rows)
    paras = [
        "".join(t.text or "" for t in p.findall(f".//{{{ns}}}t")).strip()
        for p in root.findall(f".//{{{ns}}}p")
    ]
    return {"tables": tables, "full_text": "\n".join(x for x in paras if x)}
