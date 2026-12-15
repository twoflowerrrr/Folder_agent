#!/usr/bin/env python3
"""Host/Harness Abstraction Layer (HAL Driver) for Swarm-RSI.

THIS IS THE ONLY `.py` FILE A NEW HOST AGENT MAY ADAPT (after user approval)
when porting the factory to a different launcher (Antigravity, DSH, Claude Code,
corporate gateway, etc.).

v0.5.0 HAL Hardening:
  - Ephemeral DSH state isolation inside `workdir/.dsh_state` with safe symlink teardown.
  - Same-model & tiered routing: supports `RSI_DSH_SAME_MODEL` (pure same-model Swarm-to-Single
    bootstrapping) alongside `RSI_DSH_HIGH_MODEL` / `RSI_DSH_WORKER_MODEL` / `RSI_DSH_BLIND_MODEL`.
  - Disambiguated exit codes:
      `0`  = OK (valid structured disk artifact)
      `2`  = Semantic backtrack / contradiction (`contradiction_flag: true` / `retry: true`)
      `3`  = Court escalation (`escalate_court: true` / `verdict == "ESCALATE_COURT"`)
      `4`  = Isolation / budget violation
      `75` = Transient failure (`EX_TEMPFAIL`: CLI timeout, missing output contract, or crash)
             so `factory.py` retries the current state in-place instead of failing or backtracking.
  - Repo-scoped macOS `sandbox-exec` confidentiality profile (`RSI_OS_SANDBOX=seatbelt`) blocking
    isolated agents from reading `RSI_ROOT` while keeping `~/.local/bin/dsh` & LibreOffice runnable.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

RSI_ROOT = Path(__file__).resolve().parent
EXIT_HOST_HANDOFF = 10
EXIT_TEMPFAIL = 75
EXIT_CONFIG = 78  # EX_CONFIG: non-retryable host/model/CLI misconfiguration -> fail fast (no retry storm)

# v0.5.2: UI display names -> DeepSeek API model ids accepted by `dsh` (INVALID_REQUEST otherwise).
_MODEL_ALIASES = {
    "deepseek-v4.1-flash-1017": "deepseek-flash",
    "deepseek-v4.1-flash": "deepseek-flash",
    "deepseek-v4-flash": "deepseek-flash",
    "deepseek-flash": "deepseek-flash",
    "deepseek-v4-pro": "deepseek-v4-pro",
    "deepseek-pro": "deepseek-v4-pro",
}

# Per-agent default wall-clock budgets (seconds), overridable by manifest `timeout_seconds`
# or the global `RSI_TIMEOUT_SECONDS` env var. 04_teacher packages 30+ OOXML files.
_DEFAULT_AGENT_TIMEOUTS = {
    "03_dept_sim": 900,
    "04_teacher": 1500,
    "05_blind_solver": 1200,
}

# stderr signatures that will never succeed on retry.
_FATAL_STDERR_PATTERNS = (
    "INVALID_REQUEST",
    "unknown option",
    "Unauthorized",
    "401",
    "invalid api key",
    "model_not_found",
    "insufficient_quota",
)


def normalize_model_id(model: Optional[str]) -> Optional[str]:
    """Map human-readable model names to the API id `dsh` accepts."""
    if not model:
        return model
    return _MODEL_ALIASES.get(model.strip().lower(), model.strip())


def _resolve_timeout(agent_name: str, manifest: Dict[str, Any], timeout_seconds: int) -> int:
    env_timeout = os.environ.get("RSI_TIMEOUT_SECONDS", "").strip()
    if env_timeout.isdigit():
        return int(env_timeout)
    m_t = manifest.get("timeout_seconds")
    if isinstance(m_t, int) and m_t > 0:
        return m_t
    return max(timeout_seconds, _DEFAULT_AGENT_TIMEOUTS.get(agent_name, 600))


def _is_fatal_stderr(stderr: str) -> bool:
    low = (stderr or "").lower()
    return any(p.lower() in low for p in _FATAL_STDERR_PATTERNS)

_DSH_EXCLUDED_GLOBAL_ENTRIES = frozenset({
    "sessions", "storages", "cache", "office-kit", "logs", "tmp", "AGENTS.md", "CLAUDE.md",
})


def resolve_dsh_bin() -> Path:
    """Resolve `dsh` dynamically without hardcoding host paths."""
    env_bin = os.environ.get("RSI_DSH_BIN")
    if env_bin:
        return Path(env_bin).expanduser()
    found = shutil.which("dsh")
    return Path(found) if found else (Path.home() / ".local" / "bin" / "dsh")


def _resolve_model_for_agent(agent_name: str, manifest: Dict[str, Any]) -> Optional[str]:
    """Resolve DSH model (normalized to API id) by same-model lock, env var, or manifest default."""
    return normalize_model_id(_resolve_model_raw(agent_name, manifest))


def _resolve_model_raw(agent_name: str, manifest: Dict[str, Any]) -> Optional[str]:
    same_model = os.environ.get("RSI_DSH_SAME_MODEL", "").strip()
    if same_model:
        return same_model
    if agent_name == "05_blind_solver":
        override = os.environ.get("RSI_DSH_BLIND_MODEL", "").strip()
        if override:
            return override
    tier = str(manifest.get("tier", "worker")).strip().lower()
    if tier in ("high", "host"):
        env_high = os.environ.get("RSI_DSH_HIGH_MODEL", "").strip()
        if env_high:
            return env_high
    else:
        env_worker = os.environ.get("RSI_DSH_WORKER_MODEL", "").strip()
        if env_worker:
            return env_worker
    m_model = str(manifest.get("model", "")).strip()
    if m_model and not m_model.startswith("host-"):
        return m_model
    return "deepseek-v4-pro" if tier in ("high", "host") else "deepseek-flash"


def _setup_ephemeral_dsh_state(
    workdir: Path,
    agent_name: str,
    manifest: Dict[str, Any],
    *,
    host_dsh_home: Optional[Path] = None,
) -> Tuple[Path, Path, Dict[str, str]]:
    """Build an ephemeral DSH state directory inside `workdir/.dsh_state`."""
    state_dir = (workdir / ".dsh_state").resolve()
    sessions_dir = state_dir / "sessions"
    storages_dir = state_dir / "storages"
    cache_dir = state_dir / "cache"
    office_out_dir = state_dir / "office-kit" / "outputs"
    agents_empty_dir = state_dir / "agents_empty"
    xdg_data = state_dir / "xdg_data"
    xdg_state = state_dir / "xdg_state"
    xdg_cache = state_dir / "xdg_cache"
    for d in (
        sessions_dir, storages_dir, cache_dir, office_out_dir,
        agents_empty_dir, xdg_data, xdg_state, xdg_cache, state_dir / "logs",
    ):
        d.mkdir(parents=True, exist_ok=True)

    real_home = host_dsh_home or Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh")).expanduser()
    try:
        if real_home.is_dir():
            for entry in real_home.iterdir():
                if entry.name in _DSH_EXCLUDED_GLOBAL_ENTRIES:
                    continue
                link_dst = state_dir / entry.name
                if not link_dst.exists() and not link_dst.is_symlink():
                    try:
                        link_dst.symlink_to(entry)
                    except OSError:
                        pass
    except OSError:
        pass

    patch_lines = [
        "- id: session-persistence-jsonl",
        "  config:",
        f"    root: {json.dumps(str(sessions_dir))}",
        "- id: storage-json",
        "  config:",
        f"    root: {json.dumps(str(storages_dir))}",
    ]
    model = _resolve_model_for_agent(agent_name, manifest)
    if model:
        provider = os.environ.get("RSI_DSH_PROVIDER", "deepseek-account").strip() or "deepseek-account"
        patch_lines.extend([
            "- id: agent-default-model",
            "  config:",
            f"    provider: {json.dumps(provider)}",
            f"    model: {json.dumps(model)}",
        ])
    if manifest.get("offline") is True:
        patch_lines.extend([
            "- id: tool-web",
            "  enabled: false",
            "- id: web-search-deepseek",
            "  enabled: false",
            "- id: web-fetch-http",
            "  enabled: false",
        ])
    patch_path = state_dir / "ephemeral.patch.yml"
    patch_path.write_text("\n".join(patch_lines) + "\n", encoding="utf-8")

    env = os.environ.copy()
    env.update({
        "DSH_HOME": str(state_dir),
        "DSH_AGENTS_HOME": str(agents_empty_dir),
        "XDG_DATA_HOME": str(xdg_data),
        "XDG_STATE_HOME": str(xdg_state),
        "XDG_CACHE_HOME": str(xdg_cache),
        "DSH_TELEMETRY_DISABLED": "1",
    })
    if manifest.get("offline") is True:
        env["RSI_OFFLINE"] = "1"
    return state_dir, patch_path, env


def _teardown_ephemeral_dsh_state(state_dir: Path) -> None:
    """Unlink all host symlinks inside `state_dir` before sandbox cleanup."""
    if not state_dir.exists():
        return
    try:
        for entry in list(state_dir.iterdir()):
            if entry.is_symlink():
                try:
                    entry.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def _extract_json_from_stdout(raw_out: str) -> Optional[Dict[str, Any]]:
    """Extract a structured JSON object from CLI stdout (tolerating Markdown fences)."""
    txt = raw_out.strip()
    if not txt:
        return None
    try:
        obj = json.loads(txt)
        return obj if isinstance(obj, dict) else {"value": obj}
    except json.JSONDecodeError:
        pass

    fences = re.findall(r"```(?:json)?\s*([\s\S]*?)```", txt, flags=re.IGNORECASE)
    for block in reversed(fences):
        try:
            obj = json.loads(block.strip())
            return obj if isinstance(obj, dict) else {"value": obj}
        except json.JSONDecodeError:
            continue

    dec = json.JSONDecoder()
    for idx in reversed([m.start() for m in re.finditer(r"\{", txt)]):
        try:
            obj, _ = dec.raw_decode(txt[idx:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _read_disk_result(workdir: Path, manifest: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Read canonical structured JSON artifact from `workdir/outputs/<result_file>`."""
    result_file = manifest.get("result_file", "result.json")
    candidates = [workdir / "outputs" / result_file, workdir / "outputs" / "result.json"]
    for p in candidates:
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else {"value": data}
            except json.JSONDecodeError:
                return {
                    "raw_artifact": p.read_text(encoding="utf-8", errors="ignore"),
                    "_invalid_json_contract": True,
                }
    return None


def _translate_semantic_exit(proc_rc: int, parsed: Any) -> int:
    """Translate structured disk-artifact signals into canonical Unix exit codes (0/2/3/75)."""
    if isinstance(parsed, dict):
        if parsed.get("escalate_court") is True or parsed.get("verdict") == "ESCALATE_COURT":
            return 3
        if parsed.get("contradiction_flag") is True or parsed.get("retry") is True:
            return 2
        if parsed.get("error") == "timeout":
            return EXIT_TEMPFAIL
        if parsed.get("_missing_contract") is True or parsed.get("_invalid_json_contract") is True:
            return EXIT_TEMPFAIL
    if proc_rc == 0:
        return 0
    if proc_rc in (2, 3, 4, EXIT_TEMPFAIL):
        return proc_rc
    return EXIT_TEMPFAIL


def _wrap_os_sandbox(cmd: List[str], workdir: Path, manifest: Dict[str, Any]) -> List[str]:
    """Optional OS-level confidentiality sandbox for isolated agents (`RSI_OS_SANDBOX=seatbelt`).

    Physically denies reads/writes to `RSI_ROOT` (preventing any sneak access to `factories/`,
    `runs/`, `golden_pool/`, or `precedents/`) while keeping host binaries (`~/.local/bin/dsh`,
    LibreOffice) and `workdir` (`/tmp/rsi_sandboxes/...`) fully operational.
    """
    mode = os.environ.get("RSI_OS_SANDBOX", "").strip().lower()
    if mode == "seatbelt" and manifest.get("isolated") and shutil.which("sandbox-exec"):
        wd = str(workdir.resolve()).replace('"', '\\"')
        repo = str(RSI_ROOT.resolve()).replace('"', '\\"')
        rules = [
            "(version 1)",
            "(allow default)",
            f'(deny file-read* (subpath "{repo}"))',
            f'(deny file-write* (subpath "{repo}"))',
        ]
        # If workdir happened to be nested under RSI_ROOT in a custom test, re-allow workdir
        if wd.startswith(repo):
            rules.append(f'(allow file-read* (subpath "{wd}"))')
            rules.append(f'(allow file-write* (subpath "{wd}"))')
        return ["sandbox-exec", "-p", "".join(rules), *cmd]
    return cmd


def _run_mock(
    agent_name: str,
    workdir: Path,
    manifest: Dict[str, Any],
    stdin_payload: str,
    step_id: str,
    role: Optional[str],
) -> Tuple[int, Any, str]:
    """Deterministic dry-run backend writing real disk artifacts matching v0.5.0 contracts."""
    outputs_dir = workdir / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)
    try:
        parsed_in = json.loads(stdin_payload) if stdin_payload.strip() else {}
    except json.JSONDecodeError:
        parsed_in = {"raw_stdin": stdin_payload.strip()}

    step_num = int(re.sub(r"\D", "", step_id) or "0")
    rf = manifest.get("result_file", "result.json")
    out: Dict[str, Any] = {"agent": agent_name, "ok": True}

    if parsed_in.get("simulate_timeout_once") and step_num == 1 and os.environ.get("RSI_ATTEMPT", "1") == "1":
        (outputs_dir / "_partial_draft.json").write_text(
            json.dumps({"stage": agent_name, "partial_progress": "draft_half_done"}, ensure_ascii=False),
            encoding="utf-8",
        )
        return EXIT_TEMPFAIL, {"error": "timeout", "agent": agent_name}, "Simulated TimeoutExpired"

    if agent_name == "01_planner":
        resumed_partial = (outputs_dir / "_partial_draft.json").is_file()
        if resumed_partial:
            (outputs_dir / "_partial_draft.json").unlink(missing_ok=True)
        out = {
            "problem_id": parsed_in.get("problem_id", f"MOCK_{parsed_in.get('run_id', 'Q01')}"),
            "blueprint_version": step_num + 1,
            "industry": parsed_in.get("industry", "制造业"),
            "roles": ["sales", "warehouse", "cashier", "legacy_accounting_draft"],
            "friction_1": "跨部门证据优先级冲突(正式补充协议 vs 内部退货备忘)",
            "friction_2": "一真一假安全港对照项",
            "feedback_consumed": parsed_in.get("feedback_reason"),
            "resumed_from_partial": resumed_partial,
        }
    elif agent_name == "02_cfo":
        roles = ["sales", "warehouse", "cashier", "legacy_accounting_draft"]
        out = {
            "ledger_balanced": True,
            "decimal_verified": True,
            "roles": roles,
            "feedback_consumed": parsed_in.get("feedback_reason"),
        }
        for r in roles:
            sdir = outputs_dir / "dept_slices" / r
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / "dept_brief.md").write_text(f"# 岗位临时工作通知 ({r})\n请导出本岗位业务台账。\n", encoding="utf-8")
            (sdir / "dept_facts.json").write_text(
                json.dumps({"role": r, "rows_required": 25, "entity": "华安智防科技有限公司"}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
    elif agent_name == "03_dept_sim":
        r = role or "dept"
        out = {
            "role": r,
            "rows_generated": 14,
            "spoilers": 0,
            "received_role_fix_hints": parsed_in.get("role_fix_hints"),
        }
        (outputs_dir / f"M_{r}.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    elif agent_name == "04_teacher":
        sys.path.insert(0, str(workdir / "tools"))
        import ooxml_helper  # type: ignore

        pid = f"MOCK_{parsed_in.get('run_id', 'Q01').upper()}"
        pub_in = outputs_dir / "题目输入资料"
        ans_dir = outputs_dir / "题目标准答案"
        pub_in.mkdir(parents=True, exist_ok=True)
        ans_dir.mkdir(parents=True, exist_ok=True)

        ooxml_helper.write_docx(
            pub_in / "00_输入材料目录.docx",
            paragraphs=["模拟编制并已脱敏"],
            tables=[[
                ["编号", "文件名", "简短文件说明"],
                ["M1", "M1_业务发货与结算台账.xlsx", "业务系统导出的月度收发结算明细"],
                ["M2", "M2_财务核算初稿_待复核.xlsx", "财务岗位移交的待复核月结初稿"],
            ]],
        )
        m1_rows = [["序号", "单据号", "客商名称", "记账日期", "数量", "不含税金额"]] + [
            [i, f"SO-202511-{i:03d}", "华安智防科技有限公司客户A", f"2025-11-{(i%28)+1:02d}", 10 + i, 1000.0 * i]
            for i in range(1, 21)
        ]
        m2_rows = [["序号", "凭证号", "科目名称", "期间", "暂估金额", "备注"]] + [
            [i, f"记-202511-{i:03d}", "主营业务收入", "2025.11", 1000.0 * i, "待复核"]
            for i in range(1, 18)
        ]
        ooxml_helper.write_xlsx(pub_in / "M1_业务发货与结算台账.xlsx", [("业务台账", m1_rows)], recalc=False)
        ooxml_helper.write_xlsx(pub_in / "M2_财务核算初稿_待复核.xlsx", [("核算初稿", m2_rows)], recalc=False)

        ans_rows = [
            ["项目", "账面初稿", "审定金额", "调整差异"],
            ["主营业务收入", 210000.00, 195000.00, "=C2-B2"],
            ["主营业务成本", 140000.00, 131000.00, "=C3-B3"],
            ["毛利影响合计", "=B2-B3", "=C2-C3", "=C4-B4"],
        ]
        ooxml_helper.write_xlsx(ans_dir / f"{pid}_标准答案_底稿.xlsx", [("复核汇总", ans_rows)], recalc=True)
        (ans_dir / "_公式清单.json").write_text(json.dumps({"count": 5}, ensure_ascii=False), encoding="utf-8")
        ooxml_helper.write_docx(
            ans_dir / f"{pid}_标准答案_说明.docx",
            paragraphs=[
                "核心复核结论：华安智防科技有限公司2025年11月审定主营业务收入195,000.00元（调减15,000.00元），审定主营业务成本131,000.00元（调减9,000.00元），审定毛利64,000.00元（调减6,000.00元）。"
            ],
        )
        rubric_ir = {
            "single_issue_leverage_cap": 20,
            "items": [
                {"id": "R1.1", "points": 50, "template": "A", "issue_tag": "rev_cutoff", "is_disclaimer_or_citation_only": False},
                {"id": "R2.1", "points": 50, "template": "B", "issue_tag": "structure", "is_disclaimer_or_citation_only": False},
            ],
        }
        (ans_dir / "rubric_ir.json").write_text(json.dumps(rubric_ir, ensure_ascii=False, indent=2), encoding="utf-8")

        prompt_8 = "\n".join([
            "一、业务背景\n你担任华安智防科技有限公司主办会计。11月结账前，财务主管将业务台账与核算初稿交给你，请完成月度收入成本复核并出具底稿与说明。",
            "二、任务目标\n1. 复核2025年11月主营业务收入与成本核算差异；\n2. 编制调整分录及差异勾稽表并提出内控改进建议。",
            "三、已知条件\n复核基准日2025年11月30日，资料截止日2025年12月5日；一般纳税人，不含税口径，不测算附加税费；金额单位元（两位小数），资料均为模拟编制并已脱敏。",
            "四、资料\n见《00_输入材料目录.docx》及 M1–M2 共 2 份附件（xlsx 2 份）。",
            "五、交付\n1 个 Excel 底稿 + 1 份 Word 复核说明。",
            "六、字段\n金额单位为人民币元，保留两位小数。",
            "七、运行环境\n本地离线环境，附件为 xlsx 与 docx。",
            "八、文件生成\nExcel 核心计算须使用动态公式并写入缓存值，零公式报错。",
        ])
        out_req = "\n".join([
            "1. 总要求：交付 2 份可编辑文件，主体、期间、单位与金额完全一致。",
            f"2. 产物一（Excel 底稿）：《{pid}_收入成本复核底稿.xlsx》，含明细核对、差异汇总与调整分录模块。",
            f"3. 产物二（Word 说明）：《{pid}_复核说明.docx》，结论先行，说明调整依据与整改建议。",
            "4. 统一质量要求：所有汇总与差额公式驱动、不得硬编码，对同一核心指标基于证据给出唯一主口径结论。",
        ])
        rubric_txt = "\n".join([
            "【总则】本题满分100分，共2个一级任务R（50/50），共2个小点；预选输出质量维度N=0（任务满分100分，质量满分0分）。共用容差：2025年11月，人民币元，金额±0.01元，含边界。同一缺陷不跨点重复扣分，上游计算偏差不连坐扣除下游勾稽结构分；单一事项跨大点累计扣分≤20分。全局判据：D1同一核心指标并列矛盾主结论每处扣5分；D2核心汇总全硬编码或公式报错扣5分。",
            "R1 收入与成本差异复核（50分）",
            "(1) 审定收入与成本金额",
            "核心规则：审定主营业务收入195,000.00元（调减15,000.00元）、审定主营业务成本131,000.00元（调减9,000.00元）、审定毛利64,000.00元（调减6,000.00元）；任一核心错本小点0分，核心正确后按预设项倒扣。",
            "容差：±0.01元，含边界。",
            "逻辑/过程/子结果：列示未达收入确认条件单据明细；漏列单据号扣4分。",
            "等价判断：分项或合并列示只要满足审定收入195,000.00元、审定成本131,000.00元运算关系均接受；直接沿用初稿210,000.00元不接受。",
            "判断理由：依据 M1 发货签收记录与 M2 待复核初稿逐笔比对。",
            "本小点满分：50分。",
            "R2 汇总勾稽与调整分录（50分）",
            "(1) 差异桥接与调整分录结构",
            "核心规则：本小点平行不等权，按得分点独立给分，不连坐上游终值误差。",
            "容差：不适用数值容差，按借贷平衡与勾稽自洽核验。",
            "逻辑/过程/子结果：得分点1：初稿至审定三栏差异桥公式勾稽自洽（25分）；得分点2：冲减收入与成本分录科目方向正确且借贷相等（25分）。",
            "等价判断：按答卷自身审定数生成借贷平衡且方向正确的调整分录与勾稽公式即给满分。",
            "判断理由：依据 M1 与 M2 复核结果编制账务调整与内控建议。",
            "本小点满分：50分。",
        ])
        sol_txt = "步骤1｜核对 M1 与 M2 确认审定主营业务收入195,000.00元（调减15,000.00元）；步骤2｜确认审定主营业务成本131,000.00元（调减9,000.00元），审定毛利64,000.00元（调减6,000.00元）。"
        ans_idx = f"见题目标准答案/{pid}_标准答案_底稿.xlsx 与 {pid}_标准答案_说明.docx：审定收入195,000.00元，审定成本131,000.00元，审定毛利64,000.00元，毛利调减6,000.00元。"
        self_chk = "自检通过：审定收入195,000.00元、审定成本131,000.00元、审定毛利64,000.00元四栏一致，5个公式缓存齐全，零剧透。"

        ooxml_helper.write_docx(
            outputs_dir / f"{pid}-标准出题表.docx",
            tables=[[
                ["姓名", "Swarm-RSI"],
                ["一级类目（行业）", "制造业（财务／收入确认）"],
                ["1.题目", prompt_8],
                ["输入附件", "题目输入资料/ 下 00_输入材料目录.docx 及 M1–M2 全套模拟脱敏材料"],
                ["2.产物要求", out_req],
                ["3.评分细则", rubric_txt],
                ["4.题解过程（分步骤）", sol_txt],
                ["标准答案", ans_idx],
                ["自检说明", self_chk],
            ]],
        )
        out = {
            "problem_id": pid,
            "packaged": True,
            "formulas": 5,
            "feedback_consumed": parsed_in.get("feedback_reason"),
        }
    elif agent_name == "05_blind_solver":
        has_task_prompt = any((workdir / "inputs").rglob("*prompt*.md"))
        sub_dir = outputs_dir / "blind_submission"
        sub_dir.mkdir(parents=True, exist_ok=True)
        (sub_dir / "mock_answer.txt").write_text("blind submission placeholder\n", encoding="utf-8")
        out = {
            "completed": True,
            "has_extracted_task_prompt": has_task_prompt,
            "received_stdin_keys": sorted(parsed_in.keys()),
            "files": ["mock_answer.txt"],
        }
    elif agent_name == "06_adjudicator":
        verdict = parsed_in.get("force_verdict", "PASS_GOLDEN")
        pid = f"MOCK_{parsed_in.get('run_id', 'Q01').upper()}"
        has_prescore = (workdir / "inputs" / "prescore_report.json").is_file()
        out = {
            "problem_id": pid,
            "verdict": verdict,
            "prescore_mounted": has_prescore,
            "dirty_roles": ["cashier"] if verdict == "DATA_BUG_DEPT" else [],
            "a_class_ratio": 0.85,
            "score": 71.5 if verdict == "PASS_GOLDEN" else (92.0 if verdict == "TOO_EASY" else 52.0),
            "verdict_reason": f"Mock adjudication verdict={verdict}",
            "root_cause_key": f"mock_dispute_{parsed_in.get('domain') or 'tax'}",
            "trigger_type": "STATUTE_AMBIGUITY",
            "dispute": {
                "claim_a": "主张A：按收付实现制在实际支付月扣缴",
                "claim_b": "主张B：按权责发生制在计提月预扣",
            },
            "options": {
                "A": "采纳主张A（按实际支付月）",
                "B": "采纳主张B（按计提月）",
            },
            "defects": (
                [{"id": "DEF-D1", "class": "D", "role": "cashier", "points": 8.0, "title": "出纳流水科目错配"}]
                if verdict == "DATA_BUG_DEPT"
                else [{"id": "DEF-01", "class": "A", "points": 15.0, "title": "跨期收入截止判断失误"}]
            ),
            "prec_proposals": [
                {
                    "title": f"Mock判例提案-{pid}",
                    "rule": "签收单日期晚于资产负债表日不得确认当期收入",
                    "boundary": "适用于时点法商品销售",
                }
            ],
        }

    (outputs_dir / rf).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    disk_res = _read_disk_result(workdir, manifest)
    return _translate_semantic_exit(0, disk_res), disk_res, ""


def call_agent(
    agent_name: str,
    workdir: Path,
    compiled_prompt: str,
    manifest: Dict[str, Any],
    *,
    backend: str = "dsh",
    profile: Optional[str] = None,
    timeout_seconds: int = 300,
    stdin_payload: str = "",
    step_id: str = "s0",
    role: Optional[str] = None,
) -> Tuple[int, Any, str]:
    """Single host-adaptable invocation seam (HAL)."""
    if backend == "print-prompt":
        return 0, {"compiled_prompt": compiled_prompt}, ""

    if backend == "host":
        prompt_path = workdir / "compiled_prompt.md"
        prompt_path.write_text(compiled_prompt, encoding="utf-8")
        return EXIT_HOST_HANDOFF, {
            "awaiting_host": True,
            "agent": agent_name,
            "sandbox_dir": str(workdir),
            "compiled_prompt_path": str(prompt_path),
            "inputs_dir": str(workdir / "inputs"),
            "evidence_dir": str(workdir / "evidence"),
            "outputs_dir": str(workdir / "outputs"),
            "result_file": manifest.get("result_file", "result.json"),
        }, ""

    if backend == "mock":
        return _run_mock(agent_name, workdir, manifest, stdin_payload, step_id, role)

    if backend == "dsh":
        dsh_bin = resolve_dsh_bin()
        if not dsh_bin.exists():
            raise FileNotFoundError(f"未找到 dsh CLI（已检查 RSI_DSH_BIN / PATH / {dsh_bin}）")

        effective_timeout = _resolve_timeout(agent_name, manifest, timeout_seconds)

        state_dir, patch_path, sub_env = _setup_ephemeral_dsh_state(workdir, agent_name, manifest)
        cmd = [
            str(dsh_bin),
            "--profile", profile or os.environ.get("RSI_DSH_PROFILE", "headless"),
            "--patch", str(patch_path),
            "--permission-mode", manifest.get("permission_mode", "workspace-write"),
            "--approval-policy", "never",
            "-",
        ]
        cmd = _wrap_os_sandbox(cmd, workdir, manifest)

        try:
            proc = subprocess.run(
                cmd,
                input=compiled_prompt,
                cwd=str(workdir),
                env=sub_env,
                capture_output=True,
                text=True,
                timeout=effective_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            err_obj = {"error": "timeout", "timeout_seconds": effective_timeout, "agent": agent_name}
            return EXIT_TEMPFAIL, err_obj, f"TimeoutExpired after {effective_timeout}s: {exc}"
        finally:
            _teardown_ephemeral_dsh_state(state_dir)

        stderr_tail = proc.stderr[-800:] if proc.stderr else ""
        if proc.returncode != 0 and _is_fatal_stderr(proc.stderr or ""):
            return EXIT_CONFIG, {
                "error": "fatal_config",
                "agent": agent_name,
                "model": _resolve_model_for_agent(agent_name, manifest),
                "stderr_tail": stderr_tail,
            }, stderr_tail
        parsed = _read_disk_result(workdir, manifest)
        if parsed is None:
            extracted = _extract_json_from_stdout(proc.stdout)
            if extracted is not None:
                parsed = extracted
                rf = manifest.get("result_file", "result.json")
                out_path = workdir / "outputs" / rf
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8")
            else:
                parsed = {
                    "text": proc.stdout.strip(),
                    "warning": "result_file missing and stdout non-JSON",
                    "_missing_contract": True,
                }

        sem_rc = _translate_semantic_exit(proc.returncode, parsed)
        return sem_rc, parsed, stderr_tail

    raise ValueError(f"Unsupported backend in driver.py: {backend}")


def selftest() -> Dict[str, Any]:
    """Verify driver contract, ephemeral DSH state isolation, and semantic/transient exit codes."""
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        wd = td_path / "sandbox"
        wd.mkdir()
        fake_host_dsh = td_path / "host_dsh"
        (fake_host_dsh / "profiles" / "headless").mkdir(parents=True)
        (fake_host_dsh / "sessions").mkdir(parents=True)
        (fake_host_dsh / ".credentials.yaml").write_text("token: dummy\n", encoding="utf-8")
        (fake_host_dsh / "AGENTS.md").write_text("# host global agents\n", encoding="utf-8")

        m1 = {"tier": "high", "result_file": "blueprint.json"}
        state_dir, patch_path, sub_env = _setup_ephemeral_dsh_state(
            wd, "01_planner", m1, host_dsh_home=fake_host_dsh
        )
        ephemeral_ok = (
            sub_env["DSH_HOME"] == str(state_dir)
            and sub_env["DSH_AGENTS_HOME"] == str(state_dir / "agents_empty")
            and sub_env["XDG_DATA_HOME"] == str(state_dir / "xdg_data")
            and sub_env["XDG_STATE_HOME"] == str(state_dir / "xdg_state")
            and sub_env["XDG_CACHE_HOME"] == str(state_dir / "xdg_cache")
            and (state_dir / "profiles").is_symlink()
            and (state_dir / ".credentials.yaml").is_symlink()
            and not (state_dir / "sessions").is_symlink()
            and not (state_dir / "AGENTS.md").exists()
            and "deepseek-v4-pro" in patch_path.read_text(encoding="utf-8")
        )
        _teardown_ephemeral_dsh_state(state_dir)
        teardown_ok = (
            not (state_dir / "profiles").exists()
            and not (state_dir / ".credentials.yaml").exists()
            and (fake_host_dsh / "profiles" / "headless").is_dir()
            and (fake_host_dsh / ".credentials.yaml").is_file()
        )

        extracted = _extract_json_from_stdout("Here is the plan:\n```json\n{\"ok\": true, \"score\": 50}\n```\n")
        extract_ok = extracted == {"ok": True, "score": 50}

        rc_p, out_p, _ = call_agent("01_planner", wd, "ping", m1, backend="print-prompt")
        rc_h, out_h, _ = call_agent("01_planner", wd, "host ping", m1, backend="host")
        m3 = {"tier": "worker", "executor": "dsh", "model": "DeepSeek-V4.1-Flash-1017", "result_file": "dept_manifest.json"}
        worker_model_ok = (
            _resolve_model_for_agent("03_dept_sim", m3) == "deepseek-flash"
            and _resolve_model_for_agent("03_dept_sim", {"tier": "worker"}) == "deepseek-flash"
        )
        timeout_ok = (
            _resolve_timeout("04_teacher", {}, 300) == 1500
            and _resolve_timeout("04_teacher", {"timeout_seconds": 999}, 300) == 999
            and _resolve_timeout("01_planner", {}, 300) == 600
        ) if not os.environ.get("RSI_TIMEOUT_SECONDS") else True
        m5 = {"tier": "worker", "offline": True, "result_file": "submission_meta.json"}
        wd_off = td_path / "sandbox_off"
        wd_off.mkdir()
        s_off, p_off, e_off = _setup_ephemeral_dsh_state(wd_off, "05_blind_solver", m5, host_dsh_home=fake_host_dsh)
        p_off_txt = p_off.read_text(encoding="utf-8")
        offline_ok = (
            e_off.get("RSI_OFFLINE") == "1"
            and "tool-web" in p_off_txt
            and "web-search-deepseek" in p_off_txt
            and "enabled: false" in p_off_txt
        )
        _teardown_ephemeral_dsh_state(s_off)
        fatal_ok = _is_fatal_stderr("dsh: INVALID_REQUEST: model") and not _is_fatal_stderr("read timeout")
        rc_m, out_m, _ = call_agent("01_planner", wd, "ping", m1, backend="mock", stdin_payload='{"industry":"自检"}')
        m6 = {"tier": "high", "result_file": "verdict.json"}
        rc_c, out_c, _ = call_agent("06_adjudicator", wd, "ping", m6, backend="mock", stdin_payload='{"force_verdict":"ESCALATE_COURT"}')
        rc_b = _translate_semantic_exit(0, {"contradiction_flag": True})
        rc_t = _translate_semantic_exit(1, {"error": "timeout"})
        rc_mc = _translate_semantic_exit(0, {"_missing_contract": True})
        dsh_path = resolve_dsh_bin()
        ok = (
            ephemeral_ok
            and teardown_ok
            and extract_ok
            and worker_model_ok
            and timeout_ok
            and offline_ok
            and fatal_ok
            and rc_p == 0
            and out_p.get("compiled_prompt") == "ping"
            and rc_h == EXIT_HOST_HANDOFF
            and out_h.get("awaiting_host") is True
            and (wd / "compiled_prompt.md").is_file()
            and rc_m == 0
            and (wd / "outputs/blueprint.json").exists()
            and rc_c == 3
            and out_c.get("verdict") == "ESCALATE_COURT"
            and rc_b == 2
            and rc_t == EXIT_TEMPFAIL
            and rc_mc == EXIT_TEMPFAIL
        )
        return {
            "selftest_passed": ok,
            "dsh_resolved": str(dsh_path),
            "dsh_exists": dsh_path.exists(),
            "ephemeral_state_checks": {
                "env_and_shadow_isolation": ephemeral_ok,
                "symlink_teardown_safe": teardown_ok,
                "stdout_json_extraction": extract_ok,
                "model_alias_normalized": worker_model_ok,
                "per_agent_timeout": timeout_ok,
                "offline_web_tools_disabled": offline_ok,
                "fatal_config_fail_fast": fatal_ok,
            },
            "semantic_exit_checks": {
                "ok": rc_m,
                "semantic_backtrack": rc_b,
                "court_escalate": rc_c,
                "timeout_tempfail": rc_t,
                "missing_contract_tempfail": rc_mc,
            },
        }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Swarm-RSI Host Driver (HAL)")
    p.add_argument("--selftest", action="store_true", help="运行驱动契约与语义退出码冒烟自检")
    args = p.parse_args()
    if args.selftest:
        res = selftest()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        sys.exit(0 if res["selftest_passed"] else 1)
    p.print_help()
