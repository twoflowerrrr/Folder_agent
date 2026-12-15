#!/usr/bin/env python3
"""Universal Unix-Pipe Stateless Agent Runner (Container Runtime, shared by ALL factories).

v0.5.0 Hardening:
  - Full-text + OOXML binary (`.xlsx` / `.docx` internal XML) denylist firewall — ZERO blind spots.
  - Shared stateless runtime tool mounting (`agents/_shared/tools/*` + `agents/<name>/tools/*`).
  - Stage-scoped read-only precedent retrieval (eliminates high-hit cross-stage precedent pollution).
  - Enforces disk-artifact-first output instructions (`outputs/<result_file>`).
  - 100% host-agnostic: delegates execution strictly to `driver.call_agent(...)`.

Standard Unix Exit Codes:
  0  = Success
  2  = Semantic Backtrack / Contradiction
  3  = Court Escalation
  4  = Isolation / Budget Violation
  75 = Transient Failure (`EX_TEMPFAIL`)
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import driver

RSI_ROOT = Path(__file__).resolve().parent
AGENTS_DIR = RSI_ROOT / "agents"
SHARED_TOOLS_DIR = AGENTS_DIR / "_shared" / "tools"
FACTORIES_DIR = RSI_ROOT / "factories"

EXIT_OK = 0
EXIT_RETRY = 2
EXIT_COURT = 3
EXIT_VIOLATION = 4
EXIT_HOST_HANDOFF = 10

TEXT_SCAN_SUFFIXES = {".txt", ".md", ".json", ".jsonl", ".csv", ".tsv", ".yaml", ".yml", ".xml", ".html"}
OOXML_SCAN_SUFFIXES = {".xlsx", ".docx", ".xlsm"}

_STOPWORDS = frozenset({
    "信息", "服务", "企业", "公司", "业务", "管理", "技术", "行业", "复核", "核算", "年度", "数据", "系统", "资料", "处理",
})


class IsolationError(RuntimeError):
    pass


class BudgetError(ValueError):
    pass


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _tokenize(text: str) -> Set[str]:
    text = text.lower()
    tokens: Set[str] = set(re.findall(r"[a-z0-9_]{2,}", text))
    for chunk in re.findall(r"[\u4e00-\u9fff]+", text):
        if chunk not in _STOPWORDS and len(chunk) >= 2:
            tokens.add(chunk)
        for n in (2, 3):
            for i in range(len(chunk) - n + 1):
                g = chunk[i : i + n]
                if g not in _STOPWORDS:
                    tokens.add(g)
    return tokens


def _load_extra_hits_readonly(ledger_path: Path) -> Dict[str, int]:
    hits_path = ledger_path.parent / "hits.jsonl"
    counts: Dict[str, int] = {}
    if not hits_path.exists():
        return counts
    for ln in hits_path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        cid = json.loads(ln).get("case_id")
        if cid:
            counts[cid] = counts.get(cid, 0) + 1
    return counts


def _retrieve_factory_precedents_readonly(
    ledger_path: Path,
    agent: str,
    domain: str,
    tags: List[str],
    query_text: str,
    top_k: int,
) -> List[Dict[str, Any]]:
    """Stage-scoped read-only retrieval from factory ledger + hits.jsonl (zero cross-stage crowding)."""
    if not ledger_path.exists() or top_k <= 0:
        return []
    records = [json.loads(ln) for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    extra_hits = _load_extra_hits_readonly(ledger_path)
    q_terms = _tokenize(" ".join([domain, query_text] + tags))
    raw_tag_set = {t.strip().lower() for t in ([domain] + tags) if t.strip()}

    stage_matched: List[Tuple[float, int, Dict[str, Any]]] = []
    cross_stage_fallback: List[Tuple[float, int, Dict[str, Any]]] = []

    for rec in records:
        if rec.get("status") != "active":
            continue
        rec_stages = rec.get("stages", [])
        in_stage = (agent in rec_stages) or ("*" in rec_stages)
        total_hits = int(rec.get("hit_count", 0)) + extra_hits.get(rec.get("case_id", ""), 0)

        rec_tags = [str(x).strip() for x in rec.get("domain_tags", [])]
        exact_tag_hits = sum(1 for rt in rec_tags if rt.lower() in raw_tag_set or any(rt.lower() in qt for qt in raw_tag_set))
        tag_token_hits = len(q_terms & _tokenize(" ".join(rec_tags)))
        body = " ".join([
            rec.get("trigger_type", ""),
            rec.get("ruling", {}).get("binding_rule", ""),
            rec.get("ruling", {}).get("scope_and_exceptions", ""),
        ])
        body_hits = len(q_terms & _tokenize(body))
        # Cap popularity tie-breaker at 0.45 so high hit_count never overrides stage/domain fit
        pop_bonus = min(total_hits * 0.03, 0.45)

        if in_stage:
            score = 10.0 + 4.0 * exact_tag_hits + 1.5 * tag_token_hits + 0.35 * body_hits + pop_bonus
            stage_matched.append((score, total_hits, rec))
        elif exact_tag_hits >= 1 or tag_token_hits >= 3:
            score = 3.0 * exact_tag_hits + 1.0 * tag_token_hits + 0.25 * body_hits + pop_bonus
            cross_stage_fallback.append((score, total_hits, rec))

    stage_matched.sort(key=lambda x: (-x[0], -x[1], x[2].get("case_id", "")))
    chosen = [r for _, _, r in stage_matched[:top_k]]
    if len(chosen) < top_k and cross_stage_fallback:
        cross_stage_fallback.sort(key=lambda x: (-x[0], -x[1], x[2].get("case_id", "")))
        chosen.extend(r for _, _, r in cross_stage_fallback[: top_k - len(chosen)])
    return chosen


def _parse_prompt_meta(raw: str) -> Dict[str, Any]:
    meta: Dict[str, Any] = {"version": "v1.0", "max_chars": 1200}
    first = raw.splitlines()[0] if raw else ""
    m = re.match(r"<!--\s*(.*?)\s*-->", first)
    if m:
        for part in m.group(1).split("|"):
            if ":" in part:
                k, v = part.split(":", 1)
                k, v = k.strip(), v.strip()
                meta[k] = int(v) if k == "max_chars" and v.isdigit() else v
    return meta


def _assert_clean_full(agent: str, denylist: List[str], target_text: str, source_label: str) -> None:
    """Full-text denylist scan with ZERO truncation."""
    if not denylist or not target_text:
        return
    low = target_text.lower()
    for tok in denylist:
        if tok.lower() in low:
            raise IsolationError(
                f"物理隔离红线触发！无状态 Agent `{agent}` 在 `{source_label}` 中检测到禁用词 `{tok}`。"
            )


def _scan_file_against_denylist(agent: str, denylist: List[str], src: Path, label_prefix: str) -> None:
    """Scan filename/path, plain-text content, AND unpacked OOXML (`.xlsx`/`.docx`) XML entries."""
    if not denylist:
        return
    _assert_clean_full(agent, denylist, src.name, f"{label_prefix}_name:{src.name}")
    suf = src.suffix.lower()
    if suf in TEXT_SCAN_SUFFIXES:
        _assert_clean_full(agent, denylist, src.read_text(encoding="utf-8", errors="ignore"), f"{label_prefix}:{src.name}")
    elif suf in OOXML_SCAN_SUFFIXES:
        try:
            with zipfile.ZipFile(src, "r") as zf:
                for entry_name in zf.namelist():
                    _assert_clean_full(agent, denylist, entry_name, f"{label_prefix}_zipentry:{src.name}:{entry_name}")
                    if entry_name.endswith((".xml", ".rels")):
                        xml_txt = zf.read(entry_name).decode("utf-8", errors="ignore")
                        _assert_clean_full(agent, denylist, xml_txt, f"{label_prefix}_ooxml:{src.name}:{entry_name}")
        except zipfile.BadZipFile as exc:
            raise IsolationError(f"输入 OOXML 文件损坏无法通过隔离安检：`{src.name}` ({exc})") from exc


def _sandbox_root() -> Path:
    env_r = os.environ.get("RSI_SANDBOX_ROOT")
    return Path(env_r).expanduser().resolve() if env_r else (Path(tempfile.gettempdir()) / "rsi_sandboxes").resolve()


def _cleanup_dir(path: Path) -> None:
    if not path.exists():
        return
    for p in path.rglob("*"):
        try:
            p.chmod(p.stat().st_mode | stat.S_IWUSR)
        except OSError:
            pass
    shutil.rmtree(path, ignore_errors=True)


def run_stateless_agent(
    agent_name: str,
    *,
    factory_id: str = "finance_bench",
    run_id: str = "adhoc",
    step_id: str = "s0",
    role: Optional[str] = None,
    domain: str = "",
    tags: Optional[List[str]] = None,
    query_text: str = "",
    stdin_payload: str = "",
    in_files: Optional[List[Path]] = None,
    in_dirs: Optional[List[Path]] = None,
    evidence_files: Optional[List[Path]] = None,
    out_dir: Optional[Path] = None,
    top_k: int = 4,
    backend: str = "dsh",
    dsh_profile: Optional[str] = None,
    keep_sandbox: bool = False,
    timeout_seconds: int = 300,
    resume_partial: bool = False,
) -> Tuple[int, Dict[str, Any]]:
    agent_dir = AGENTS_DIR / agent_name
    if not (agent_dir / "manifest.json").exists():
        raise FileNotFoundError(f"Stateless agent not found: {agent_dir}")

    manifest = json.loads((agent_dir / "manifest.json").read_text(encoding="utf-8"))
    denylist: List[str] = manifest.get("denylist", [])
    result_file = manifest.get("result_file", "result.json")

    # 1. Load static rules + budgeted Control Plane prompt.md (enforcing combined <= max_chars)
    rules_text = (agent_dir / "rules.md").read_text(encoding="utf-8").strip()
    prompt_raw = (agent_dir / "prompt.md").read_text(encoding="utf-8").strip()
    meta = _parse_prompt_meta(prompt_raw)
    kernel_body = "\n".join(prompt_raw.splitlines()[1:]).strip() if prompt_raw.startswith("<!--") else prompt_raw
    combined_ctrl_chars = len(rules_text) + len(kernel_body)
    if combined_ctrl_chars > meta["max_chars"]:
        raise BudgetError(
            f"`agents/{agent_name}/rules.md + prompt.md` ({len(rules_text)} + {len(kernel_body)} = {combined_ctrl_chars} 字) "
            f"超出控制面硬预算 {meta['max_chars']} 字"
        )
    global_rules_path = AGENTS_DIR / "_shared" / "global_rules.md"
    global_rules_text = (
        global_rules_path.read_text(encoding="utf-8").strip()
        if (global_rules_path.is_file() and agent_name != "05_blind_solver")
        else ""
    )

    # 2. Full-text isolation check on stdin (ZERO truncation)
    if stdin_payload:
        _assert_clean_full(agent_name, denylist, stdin_payload, "stdin")

    # 3. Stage-scoped read-only precedent retrieval
    ledger_path = FACTORIES_DIR / factory_id / "precedents" / "ledger.jsonl"
    precs = (
        _retrieve_factory_precedents_readonly(ledger_path, agent_name, domain, tags or [], query_text, top_k)
        if manifest.get("inject_precedents", True)
        else []
    )

    # 4. Provision ephemeral external sandbox + mount shared & agent-specific tools
    sandbox_name = f"{step_id}_{agent_name}_{role}" if role else f"{step_id}_{agent_name}"
    sandbox_dir = _sandbox_root() / factory_id / run_id / sandbox_name
    _cleanup_dir(sandbox_dir)
    s_inputs = sandbox_dir / "inputs"
    s_evidence = sandbox_dir / "evidence"
    s_tools = sandbox_dir / "tools"
    s_outputs = sandbox_dir / "outputs"
    for d in (s_inputs, s_evidence, s_tools, s_outputs):
        d.mkdir(parents=True, exist_ok=True)

    for tools_src in (SHARED_TOOLS_DIR, agent_dir / "tools"):
        if tools_src.is_dir():
            for item in sorted(tools_src.iterdir()):
                if item.is_file() and not item.name.startswith("."):
                    dst_tool = s_tools / item.name
                    shutil.copy2(item, dst_tool)
                    try:
                        dst_tool.chmod(0o444)
                    except OSError:
                        pass
    # Mount canonical verifier.py read-only for non-isolated 04_teacher (never for isolated roles)
    if agent_name == "04_teacher" and not manifest.get("isolated", False):
        verifier_src = RSI_ROOT / "verifier.py"
        if verifier_src.is_file():
            dst_ver = s_tools / "verifier.py"
            shutil.copy2(verifier_src, dst_ver)
            try:
                dst_ver.chmod(0o444)
            except OSError:
                pass

    partial_ckpt_dir: Optional[Path] = (out_dir / "_partial_checkpoint") if (out_dir is not None and resume_partial) else None
    restored_partial_files: List[str] = []
    if partial_ckpt_dir is not None and partial_ckpt_dir.is_dir():
        for item in sorted(partial_ckpt_dir.rglob("*")):
            if item.is_file() and not item.name.startswith("~$"):
                rel = item.relative_to(partial_ckpt_dir)
                dst = s_outputs / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, dst)
                restored_partial_files.append(str(rel))

    staged_hashes: Dict[str, str] = {}
    try:
        for f in in_files or []:
            src = Path(f).resolve()
            _scan_file_against_denylist(agent_name, denylist, src, "in_file")
            dst = s_inputs / src.name
            shutil.copy2(src, dst)
            staged_hashes[str(dst.relative_to(sandbox_dir))] = _sha256(dst)

        for d in in_dirs or []:
            src_d = Path(d).resolve()
            _assert_clean_full(agent_name, denylist, src_d.name, f"in_dir_name:{src_d.name}")
            for item in sorted(src_d.rglob("*")):
                if item.is_file() and not item.name.startswith("~$"):
                    rel_item = item.relative_to(src_d)
                    _assert_clean_full(agent_name, denylist, str(rel_item), f"in_dir_relpath:{rel_item}")
                    _scan_file_against_denylist(agent_name, denylist, item, "in_dir_item")
                    dst = s_inputs / src_d.name / rel_item
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, dst)
                    staged_hashes[str(dst.relative_to(sandbox_dir))] = _sha256(dst)

        mounted_ev: List[Dict[str, Any]] = []
        for ef in evidence_files or []:
            src = Path(ef).resolve()
            _scan_file_against_denylist(agent_name, denylist, src, "evidence")
            txt = src.read_text(encoding="utf-8", errors="ignore")
            dst = s_evidence / src.name
            shutil.copy2(src, dst)
            staged_hashes[str(dst.relative_to(sandbox_dir))] = _sha256(dst)
            mounted_ev.append({"name": src.name, "sandbox_path": str(dst), "chars": len(txt)})

        for locked_dir in (s_inputs, s_evidence, s_tools):
            for p in locked_dir.rglob("*"):
                if p.is_file():
                    p.chmod(0o444)

        # 5. Compile clean-slate prompt (Control Plane + Lossless Evidence + Disk Result Contract)
        ctrl_parts = [
            f"# 执行单元：`{agent_name}`（`{meta['version']}`）",
            "",
            "## 一、运行约束",
            rules_text,
        ]
        if global_rules_text:
            ctrl_parts.extend(["", global_rules_text])
        ctrl_parts.extend([
            "",
            "## 二、任务说明",
            kernel_body,
        ])
        ctrl = "\n".join(ctrl_parts)
        ev_blocks: List[str] = []
        if precs:
            p_lines = [
                f"- **[{p['case_id']}]**（{'/'.join(p.get('domain_tags', [])[:3])}）\n"
                f"  - 规则：{p['ruling']['binding_rule']}\n"
                f"  - 边界：{p['ruling']['scope_and_exceptions']}"
                for p in precs
            ]
            ev_blocks.extend(["", f"## 三、工厂活体判例（Top {len(precs)} Active · 完整不截断）", "\n".join(p_lines)])
        if mounted_ev:
            m_lines = [f"- `{m['sandbox_path']}`（{m['chars']} 字符，无损完整原文）" for m in mounted_ev]
            ev_blocks.extend(["", "## 四、挂载参考资料路径", "\n".join(m_lines)])
        if stdin_payload.strip():
            ev_blocks.extend(["", "## 五、输入上下文（stdin）", "```json", stdin_payload.strip(), "```"])
        ev_blocks.extend([
            "",
            "## 六、工作沙盒与输出契约（禁止访问沙盒上级目录）",
            f"- 沙盒根目录：`{sandbox_dir}`",
            f"- 只读输入目录：`{s_inputs}`（已挂载 {len(staged_hashes) - len(mounted_ev)} 个文件）",
            f"- 产物输出目录：`{s_outputs}`",
            f"- **必写结构化结果文件**：`{s_outputs / result_file}`（合法 JSON）",
        ])
        if restored_partial_files:
            preview = ", ".join(f"`{p}`" for p in restored_partial_files[:20])
            ev_blocks.extend([
                "",
                "## 七、超时断点续写（`outputs/` 已保留前次半成品）",
                f"- 前次运行因时间预算耗尽中断，`outputs/` 已恢复 {len(restored_partial_files)} 个已完成文件：{preview}",
                f"- 请先检查 `outputs/` 中已有文件，**直接复用已完成且校验无误的产物，仅补齐缺失文件并写入 `{s_outputs / result_file}`**，严禁从头推倒重写。",
            ])
        compiled_prompt = ctrl + "\n".join(ev_blocks)

        # 6. Execute via HAL driver (`driver.py`)
        started = datetime.datetime.now().isoformat(timespec="seconds")
        exit_code, agent_output, stderr_tail = driver.call_agent(
            agent_name,
            sandbox_dir,
            compiled_prompt,
            manifest,
            backend=backend,
            profile=dsh_profile,
            timeout_seconds=timeout_seconds,
            stdin_payload=stdin_payload,
            step_id=step_id,
            role=role,
        )

        # Host-cooperative handoff: keep sandbox intact for host agent (Antigravity) to execute
        if exit_code == EXIT_HOST_HANDOFF:
            keep_sandbox = True
            (sandbox_dir / ".staged_hashes.json").write_text(
                json.dumps(staged_hashes, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            result = {
                "agent": agent_name,
                "role": role,
                "factory": factory_id,
                "run_id": run_id,
                "step_id": step_id,
                "backend": backend,
                "exit_code": exit_code,
                "kernel_version": meta["version"],
                "control_plane_chars": len(ctrl),
                "precedent_ids": [p["case_id"] for p in precs],
                "mounted_evidence_count": len(mounted_ev),
                "staged_input_count": len(staged_hashes) - len(mounted_ev),
                "ephemeral_sandbox": str(sandbox_dir),
                "sandbox_destroyed": False,
                "inputs_intact": True,
                "collected_files": [],
                "started_at": started,
                "finished_at": datetime.datetime.now().isoformat(timespec="seconds"),
                "output": agent_output,
                "stderr_tail": stderr_tail,
            }
            return exit_code, result

        # 7. Verify read-only input integrity (SHA-256)
        tampered = [
            rel for rel, exp in staged_hashes.items()
            if not (sandbox_dir / rel).exists() or _sha256(sandbox_dir / rel) != exp
        ]
        if tampered:
            raise IsolationError(f"临时沙盒只读输入被篡改：{tampered}")

        # 8. Collect outputs from ephemeral sandbox -> factory run data dir (or checkpoint partial progress on EX_TEMPFAIL)
        collected: List[str] = []
        partial_saved_count = 0
        if exit_code == driver.EXIT_TEMPFAIL and partial_ckpt_dir is not None:
            for item in sorted(s_outputs.rglob("*")):
                if item.is_file() and not item.name.startswith("~$"):
                    target = partial_ckpt_dir / item.relative_to(s_outputs)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, target)
                    partial_saved_count += 1
        elif out_dir is not None:
            if partial_ckpt_dir is not None and partial_ckpt_dir.exists():
                shutil.rmtree(partial_ckpt_dir, ignore_errors=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            for item in sorted(s_outputs.rglob("*")):
                if item.is_file() and not item.name.startswith("~$"):
                    target = out_dir / item.relative_to(s_outputs)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, target)
                    collected.append(str(target))

        result = {
            "agent": agent_name,
            "role": role,
            "factory": factory_id,
            "run_id": run_id,
            "step_id": step_id,
            "backend": backend,
            "exit_code": exit_code,
            "kernel_version": meta["version"],
            "control_plane_chars": len(ctrl),
            "precedent_ids": [p["case_id"] for p in precs],
            "mounted_evidence_count": len(mounted_ev),
            "staged_input_count": len(staged_hashes) - len(mounted_ev),
            "ephemeral_sandbox": str(sandbox_dir),
            "sandbox_destroyed": not keep_sandbox,
            "inputs_intact": True,
            "restored_partial_count": len(restored_partial_files),
            "partial_saved_count": partial_saved_count,
            "collected_files": collected,
            "started_at": started,
            "finished_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "output": agent_output,
            "stderr_tail": stderr_tail,
        }
        return exit_code, result
    finally:
        if not keep_sandbox:
            _cleanup_dir(sandbox_dir)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Universal Unix-Pipe Stateless Agent Runner")
    parser.add_argument("agent", help="无状态子 Agent 名称（位于 agents/<name>/）")
    parser.add_argument("--factory", default="finance_bench")
    parser.add_argument("--run-id", default="adhoc")
    parser.add_argument("--step-id", default="s0")
    parser.add_argument("--role", default=None)
    parser.add_argument("--domain", default="")
    parser.add_argument("--tags", default="")
    parser.add_argument("--query", default="")
    parser.add_argument("--in-file", action="append", default=[])
    parser.add_argument("--in-dir", action="append", default=[])
    parser.add_argument("--evidence", action="append", default=[])
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--top-k", type=int, default=4)
    parser.add_argument("--backend", default="dsh", choices=["dsh", "host", "mock", "print-prompt"])
    parser.add_argument("--profile", default=None)
    parser.add_argument("--keep-sandbox", action="store_true")
    parser.add_argument("--resume-partial", action="store_true", help="EX_TEMPFAIL 超时重试时保留并续写已产出的半成品文件")
    args = parser.parse_args(argv)

    stdin_text = "" if sys.stdin.isatty() else sys.stdin.read()
    tags = [x.strip() for x in args.tags.split(",") if x.strip()]

    try:
        code, res = run_stateless_agent(
            args.agent,
            factory_id=args.factory,
            run_id=args.run_id,
            step_id=args.step_id,
            role=args.role,
            domain=args.domain,
            tags=tags,
            query_text=args.query,
            stdin_payload=stdin_text,
            in_files=[Path(x) for x in args.in_file],
            in_dirs=[Path(x) for x in args.in_dir],
            evidence_files=[Path(x) for x in args.evidence],
            out_dir=args.out_dir,
            top_k=args.top_k,
            backend=args.backend,
            dsh_profile=args.profile,
            keep_sandbox=args.keep_sandbox,
            resume_partial=args.resume_partial,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return code
    except (IsolationError, BudgetError) as exc:
        print(json.dumps({"error": str(exc), "exit_code": EXIT_VIOLATION}, ensure_ascii=False, indent=2), file=sys.stderr)
        return EXIT_VIOLATION


if __name__ == "__main__":
    sys.exit(main())
