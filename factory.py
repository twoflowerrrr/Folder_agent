#!/usr/bin/env python3
"""Swarm-RSI Multi-Factory State-Machine Loop Orchestrator (OS Kernel).

v0.5.0 Hardening:
  - Declarative mount expressions (`<state>/<subpath>`, `{role}`, and optional `?<state>`
    mounts for stateful incremental retries) — zero hardcoded agent or directory names in kernel.
  - Automatic blind-prompt extraction directly from `<题号>-标准出题表.docx` (`extract_prompt_from_state`)
    so `题目输入资料/` stays 100% pure and `05_blind_solver` solves the exact packaged prompt.
  - Disambiguated transient retries (`exit 75` / `EX_TEMPFAIL` retried in-place with backoff) vs
    semantic backtracking (`exit 2`) and court escalation (`exit 3`).
  - Full-fidelity diagnostic feedback loop: `gate_13` persists `verifier_report.json` + shadow-gate
    warnings and feeds exact `failed_gates` back to `04_teacher`; `06_adjudicator` feeds structured
    verdict diagnostics back to `01_planner` / `02_cfo` / `04_teacher` and archives `prec_proposals`.
  - Complete terminal loop closure: `DONE_GOLDEN` purifies and promotes 100% verified packages to
    `golden_pool/<problem_id>/`; `COURT_PARKED` auto-files & deduplicates `COURT-*.json` tickets by
    `root_cause_key`; `factory.py court resolve` writes binding precedents and unparks runs.
  - Provenance-gated `template_db` ingestion (authoritative domains auto-indexed; unverified sources
    quarantined in `anchors/template_db/staging/` until approved).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import verifier

RSI_ROOT = Path(__file__).resolve().parent
AGENTS_DIR = RSI_ROOT / "agents"
FACTORIES_DIR = RSI_ROOT / "factories"
STATE_MD_PATH = RSI_ROOT / "STATE.md"

EXIT_HOST_HANDOFF = 10
EXIT_TEMPFAIL = 75
EXIT_CONFIG = 78

READONLY_PROTECTED_SUFFIXES = (
    "factory.py",
    "agent_run.py",
    "verifier.py",
    "driver.py",
    "frozen_holdout/",
    "holdout_hashes.json",
)

RATCHET_ASSET_ALLOWLIST = (
    "AGENTS.md",
    "ARCHITECTURE.md",
    "STATE.md",
    "agents",
    "factories",
    ".agents",
)

_AUTHORITATIVE_TEMPLATE_DOMAINS = (
    ".gov.cn",
    ".gov.hk",
    ".gov.sg",
    ".org.cn",
    "oecd.org",
    "doi.org",
    "ifrs.org",
    "cninfo.com.cn",
    "sse.com.cn",
    "szse.cn",
    "hkexnews.hk",
    "kingdee.com",
    "yonyou.com",
    "sap.com",
)


class ReadOnlyGuardError(RuntimeError):
    pass


def atomic_write_text(path: Path, content: str) -> None:
    """Crash-safe atomic write via same-directory temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextmanager
def file_lock(target: Path):
    """Cross-process exclusive advisory lock (`fcntl.flock`) stored in /tmp/rsi_locks to avoid repo/Drive sync conflicts."""
    lock_dir = Path(tempfile.gettempdir()) / "rsi_locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(str(target.resolve()).encode("utf-8")).hexdigest()[:16]
    lock_path = lock_dir / f"{key}_{target.name}.lock"
    with lock_path.open("a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def load_factory_config(factory_id: str = "finance_bench") -> Dict[str, Any]:
    cfg_p = FACTORIES_DIR / factory_id / "factory_config.json"
    if cfg_p.is_file():
        try:
            return json.loads(cfg_p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {}


def factory_paths(factory_id: str = "finance_bench") -> Dict[str, Path]:
    fdir = FACTORIES_DIR / factory_id
    cfg_path = fdir / "factory_config.json"
    active_pool_name = "golden_pool_0.2"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            pools = cfg.get("pools") if isinstance(cfg.get("pools"), dict) else {}
            if pools.get("active_dir"):
                active_pool_name = str(pools["active_dir"])
        except (json.JSONDecodeError, OSError):
            pass
    return {
        "root": fdir,
        "config": cfg_path,
        "pipeline": fdir / "pipeline.json",
        "ledger": fdir / "precedents" / "ledger.jsonl",
        "draft_precedents": fdir / "precedents" / "drafts.jsonl",
        "hits_log": fdir / "precedents" / "hits.jsonl",
        "wiki": fdir / "precedents" / "wiki",
        "anchors": fdir / "anchors",
        "template_db": fdir / "anchors" / "template_db",
        "template_index": fdir / "anchors" / "template_db" / "index.jsonl",
        "template_files": fdir / "anchors" / "template_db" / "templates",
        "template_staging": fdir / "anchors" / "template_db" / "staging",
        "court": fdir / "court_inbox",
        "shadow": fdir / "shadow_gates",
        "golden": fdir / "golden_pool",
        "golden_active": fdir / active_pool_name,
        "frozen": fdir / "golden_pool" / "frozen_holdout",
        "holdout_hashes": fdir / "holdout_hashes.json",
        "evals": fdir / "evals",
        "runs": fdir / "runs",
    }


def list_stateless_agents() -> List[str]:
    if not AGENTS_DIR.exists():
        return []
    return sorted(
        p.name
        for p in AGENTS_DIR.iterdir()
        if p.is_dir() and not p.name.startswith("_") and (p / "manifest.json").exists()
    )


# ---------------------------------------------------------------------------
# 1. Exclusive Kernel Precedent Hit Logger & Provenance-Gated Template DB
# ---------------------------------------------------------------------------

def _append_precedent_hits(factory_id: str, run_id: str, step_id: str, agent: str, prec_ids: List[str]) -> None:
    if not prec_ids:
        return
    hits_path = factory_paths(factory_id)["hits_log"]
    hits_path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().isoformat(timespec="seconds")
    with file_lock(hits_path):
        with hits_path.open("a", encoding="utf-8") as f:
            for cid in prec_ids:
                f.write(json.dumps({"ts": ts, "run_id": run_id, "step_id": step_id, "agent": agent, "case_id": cid}, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())


def _extra_hit_counts(factory_id: str) -> Dict[str, int]:
    hits_path = factory_paths(factory_id)["hits_log"]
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


_TEMPLATE_FORBIDDEN_TOKENS = ("ground_truth", "标准答案", "评分细则", "rubric_ir", "blind_spot")


def _is_authoritative_template_url(url: str, factory_id: str = "finance_bench") -> bool:
    if not url:
        return False
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    cfg_doms = load_factory_config(factory_id).get("authoritative_template_domains")
    domains = tuple(cfg_doms) if isinstance(cfg_doms, list) and cfg_doms else _AUTHORITATIVE_TEMPLATE_DOMAINS
    return any(host == dom.lstrip(".") or host.endswith(dom) for dom in domains)


def load_template_index(factory_id: str = "finance_bench") -> List[Dict[str, Any]]:
    idx_path = factory_paths(factory_id)["template_index"]
    if not idx_path.exists():
        return []
    out: List[Dict[str, Any]] = []
    for ln in idx_path.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
    return out


def list_staged_templates(factory_id: str = "finance_bench") -> List[Dict[str, Any]]:
    sdir = factory_paths(factory_id)["template_staging"]
    if not sdir.exists():
        return []
    out: List[Dict[str, Any]] = []
    for p in sorted(sdir.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            d["_staging_file"] = p.name
            out.append(d)
        except json.JSONDecodeError:
            continue
    return out


def approve_staged_template(template_id: str, factory_id: str = "finance_bench") -> Dict[str, Any]:
    fp = factory_paths(factory_id)
    fp["template_files"].mkdir(parents=True, exist_ok=True)
    with file_lock(fp["template_index"]):
        cand = fp["template_staging"] / f"{template_id}.json"
        if not cand.is_file():
            raise FileNotFoundError(f"未在 staging 区找到待审表样：{cand}")
        obj = json.loads(cand.read_text(encoding="utf-8"))
        records = load_template_index(factory_id)
        by_id = {r.get("template_id"): r for r in records if r.get("template_id")}
        if template_id in by_id:
            cand.unlink()
            return {"approved": False, "reason": "already_in_index", "template_id": template_id}

        dst = fp["template_files"] / f"{template_id}.json"
        atomic_write_text(dst, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
        entry = {
            "template_id": template_id,
            "category": str(obj.get("category", "")).strip(),
            "system_or_authority": str(obj.get("system_or_authority", "")).strip(),
            "industry": str(obj.get("industry", "通用")).strip(),
            "title": str(obj.get("title", "")).strip(),
            "unit": str(obj.get("unit", "")).strip(),
            "columns": obj.get("columns", []),
            "header_footer_notes": str(obj.get("header_footer_notes", "")).strip()[:400],
            "sample_format": obj.get("sample_format", ""),
            "source_url": str(obj.get("source_url", "")).strip(),
            "retrieved_by": str(obj.get("_retrieved_by", "manual_approved")),
            "retrieved_run": str(obj.get("_retrieved_run", "approved_from_staging")),
            "retrieved_at": datetime.date.today().isoformat(),
            "file_path": f"templates/{template_id}.json",
            "hit_count": 0,
        }
        records.append(entry)
        atomic_write_text(
            fp["template_index"],
            "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        )
        cand.unlink()
        return {"approved": True, "template_id": template_id, "total_templates": len(records)}


def _ingest_new_templates(
    factory_id: str,
    step_out: Path,
    agent: str,
    run_id: str,
    step_id: str,
    reused_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Concurrency-safe write-back archiver with provenance gate (full read-modify-write under file_lock)."""
    fp = factory_paths(factory_id)
    fp["template_files"].mkdir(parents=True, exist_ok=True)
    fp["template_staging"].mkdir(parents=True, exist_ok=True)
    with file_lock(fp["template_index"]):
        records = load_template_index(factory_id)
        by_id = {r.get("template_id"): r for r in records if r.get("template_id")}
        dedup_keys = {
            (
                str(r.get("category", "")).strip().lower(),
                str(r.get("system_or_authority", "")).strip().lower(),
                str(r.get("title", "")).strip().lower(),
            )
            for r in records
        }

        changed = False
        reused_bumped = 0
        for tid in reused_ids or []:
            if tid in by_id:
                by_id[tid]["hit_count"] = int(by_id[tid].get("hit_count", 0)) + 1
                reused_bumped += 1
                changed = True

        ingested: List[str] = []
        staged: List[str] = []
        rejected: List[Dict[str, str]] = []
        if step_out.exists():
            for cand in sorted(step_out.rglob("new_templates/*.json")):
                if not cand.is_file():
                    continue
                raw_txt = cand.read_text(encoding="utf-8", errors="ignore")
                low = raw_txt.lower()
                bad = [tok for tok in _TEMPLATE_FORBIDDEN_TOKENS if tok.lower() in low]
                if bad:
                    rejected.append({"file": cand.name, "reason": f"contamination:{','.join(bad)}"})
                    continue
                try:
                    obj = json.loads(raw_txt)
                except json.JSONDecodeError:
                    rejected.append({"file": cand.name, "reason": "invalid_json"})
                    continue
                if not isinstance(obj, dict) or not obj.get("title") or not obj.get("category"):
                    rejected.append({"file": cand.name, "reason": "missing_title_or_category"})
                    continue
                if not (obj.get("columns") or obj.get("sample_format")):
                    rejected.append({"file": cand.name, "reason": "missing_columns_and_sample_format"})
                    continue

                raw_id = str(obj.get("template_id") or cand.stem).strip()
                safe_id = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in raw_id) or f"TPL-{len(records)+1:04d}"
                dkey = (
                    str(obj.get("category", "")).strip().lower(),
                    str(obj.get("system_or_authority", "")).strip().lower(),
                    str(obj.get("title", "")).strip().lower(),
                )
                if safe_id in by_id or dkey in dedup_keys:
                    continue

                src_url = str(obj.get("source_url", "")).strip()
                if not _is_authoritative_template_url(src_url, factory_id):
                    obj["_retrieved_by"] = agent
                    obj["_retrieved_run"] = f"{run_id}/{step_id}"
                    obj["_quarantine_reason"] = "unverified_or_non_authoritative_source_url"
                    atomic_write_text(
                        fp["template_staging"] / f"{safe_id}.json",
                        json.dumps(obj, ensure_ascii=False, indent=2) + "\n",
                    )
                    staged.append(safe_id)
                    continue

                full_dst = fp["template_files"] / f"{safe_id}.json"
                atomic_write_text(full_dst, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
                entry = {
                    "template_id": safe_id,
                    "category": str(obj.get("category", "")).strip(),
                    "system_or_authority": str(obj.get("system_or_authority", "")).strip(),
                    "industry": str(obj.get("industry", "通用")).strip(),
                    "title": str(obj.get("title", "")).strip(),
                    "unit": str(obj.get("unit", "")).strip(),
                    "columns": obj.get("columns", []),
                    "header_footer_notes": str(obj.get("header_footer_notes", "")).strip()[:400],
                    "sample_format": obj.get("sample_format", ""),
                    "source_url": src_url,
                    "retrieved_by": agent,
                    "retrieved_run": f"{run_id}/{step_id}",
                    "retrieved_at": datetime.date.today().isoformat(),
                    "file_path": f"templates/{safe_id}.json",
                    "hit_count": 0,
                }
                records.append(entry)
                by_id[safe_id] = entry
                dedup_keys.add(dkey)
                ingested.append(safe_id)
                changed = True

        if changed:
            atomic_write_text(
                fp["template_index"],
                "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + ("\n" if records else ""),
            )
        return {
            "ingested": ingested,
            "staged_for_review": staged,
            "reused_bumped": reused_bumped,
            "rejected": rejected,
            "total_templates": len(records),
        }


def _archive_precedent_proposals(factory_id: str, run_id: str, step_id: str, proposals: Any) -> int:
    if not isinstance(proposals, list) or not proposals:
        return 0
    drafts_p = factory_paths(factory_id)["draft_precedents"]
    drafts_p.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(drafts_p):
        existing_keys = set()
        if drafts_p.exists():
            for ln in drafts_p.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    try:
                        d = json.loads(ln)
                        t = str(d.get("title", "")).strip()
                        r = str(d.get("rule") or d.get("binding_rule") or "").strip()
                        if t:
                            existing_keys.add(f"t:{t}")
                        if r:
                            existing_keys.add(f"r:{hashlib.sha256(r.encode('utf-8')).hexdigest()[:16]}")
                    except json.JSONDecodeError:
                        pass
        added = 0
        ts = datetime.datetime.now().isoformat(timespec="seconds")
        with drafts_p.open("a", encoding="utf-8") as f:
            for prop in proposals:
                if not isinstance(prop, dict):
                    continue
                rule_txt = str(prop.get("rule") or prop.get("binding_rule") or "").strip()
                title = str(prop.get("title") or prop.get("id") or prop.get("prec_id") or "").strip()
                if not title and rule_txt:
                    dom = str(prop.get("domain") or "general").strip()
                    title = f"{dom}:{rule_txt[:48]}"
                if not title and not rule_txt:
                    continue
                t_key = f"t:{title}" if title else ""
                r_key = f"r:{hashlib.sha256(rule_txt.encode('utf-8')).hexdigest()[:16]}" if rule_txt else ""
                if (t_key and t_key in existing_keys) or (r_key and r_key in existing_keys):
                    continue
                rec = {"archived_at": ts, "run_id": run_id, "step_id": step_id, "title": title, **prop}
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                if t_key:
                    existing_keys.add(t_key)
                if r_key:
                    existing_keys.add(r_key)
                added += 1
            f.flush()
            os.fsync(f.fileno())
        return added


# ---------------------------------------------------------------------------
# 2. Declarative State-Machine Loop with Diagnostic Memory & Transient Retry
# ---------------------------------------------------------------------------

_LEGACY_MOUNT_ALIASES = {
    "02_cfo_slices": "02_cfo/dept_slices/{role}",
    "04_teacher_public_inputs": "04_teacher/题目输入资料",
}


def _project_stdin(seed_ctx: Dict[str, Any], allowed_keys: List[str], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    merged = {**seed_ctx, **(extra or {})}
    return {k: merged[k] for k in allowed_keys if k in merged and merged[k] is not None}


def _resolve_mount_dirs(mount_specs: List[str], artifact_dirs: Dict[str, str], role: Optional[str] = None) -> List[Path]:
    """Resolve declarative mount expressions (`?<state>`, `<state>/<subpath>`, `{role}`)."""
    dirs: List[Path] = []
    for raw_spec in mount_specs:
        optional = raw_spec.startswith("?")
        spec = raw_spec[1:] if optional else raw_spec
        spec = _LEGACY_MOUNT_ALIASES.get(spec, spec)
        if role is not None:
            spec = spec.replace("{role}", role)

        parts = spec.split("/", 1)
        state_key = parts[0]
        subpath = parts[1] if len(parts) > 1 else ""

        base_str = artifact_dirs.get(state_key)
        cand: Optional[Path] = (Path(base_str) / subpath) if (base_str and subpath) else (Path(base_str) if base_str else None)
        if cand is None or not cand.is_dir():
            if optional:
                continue
            raise FileNotFoundError(
                f"磁盘工件挂载契约失败：声明的 `{raw_spec}` 未找到有效目录（解析路径={cand}，请核查上游产出目录名）。"
            )
        dirs.append(cand)
    return dirs


def _resolve_evidence_files(factory_root: Path, rel_paths: List[str]) -> List[Path]:
    out: List[Path] = []
    for rel in rel_paths:
        p = (factory_root / rel).resolve()
        if p.is_file():
            out.append(p)
    return out


def _hash_role_slice(cfo_dir: Optional[Path], role: str) -> str:
    """Compute deterministic SHA-256 fingerprint of `cfo_dir/dept_slices/<role>` for selective reruns."""
    if cfo_dir is None:
        return ""
    sdir = cfo_dir / "dept_slices" / role
    if not sdir.is_dir():
        return ""
    h = hashlib.sha256()
    for p in sorted(sdir.rglob("*")):
        if p.is_file() and not p.name.startswith("~$") and not p.name.startswith("."):
            h.update(str(p.relative_to(sdir)).encode("utf-8"))
            h.update(p.read_bytes())
    return h.hexdigest()


def _sanitize_role_fix_hints(raw_issues: List[str], agent_name: str = "03_dept_sim") -> List[str]:
    """Strip any isolated-agent denylist tokens from role-scoped fix hints so IsolationError never triggers."""
    m_path = AGENTS_DIR / agent_name / "manifest.json"
    denylist: List[str] = []
    if m_path.is_file():
        try:
            denylist = json.loads(m_path.read_text(encoding="utf-8")).get("denylist", [])
        except Exception:
            pass
    cleaned: List[str] = []
    for msg in raw_issues:
        s = str(msg)
        for tok in denylist:
            if tok:
                s = re.sub(re.escape(tok), "[REDACTED]", s, flags=re.IGNORECASE)
        cleaned.append(s)
    return cleaned


def _invoke_unix_agent(
    agent: str,
    *,
    factory_id: str,
    run_id: str,
    step_id: str,
    payload: Dict[str, Any],
    out_dir: Path,
    role: Optional[str] = None,
    domain: str = "",
    tags: Optional[List[str]] = None,
    in_files: Optional[List[Path]] = None,
    in_dirs: Optional[List[Path]] = None,
    evidence_files: Optional[List[Path]] = None,
    backend: str = "dsh",
    profile: Optional[str] = None,
    max_transient_retries: int = 2,
    resume_partial: bool = True,
) -> Dict[str, Any]:
    cmd = [
        sys.executable,
        str(RSI_ROOT / "agent_run.py"),
        agent,
        "--factory", factory_id,
        "--run-id", run_id,
        "--step-id", step_id,
        "--out-dir", str(out_dir),
        "--backend", backend,
    ]
    if resume_partial:
        cmd.append("--resume-partial")
    if role:
        cmd.extend(["--role", role])
    if domain:
        cmd.extend(["--domain", domain])
    if tags:
        cmd.extend(["--tags", ",".join(tags)])
    if profile:
        cmd.extend(["--profile", profile])
    for f in in_files or []:
        cmd.extend(["--in-file", str(f)])
    for d in in_dirs or []:
        cmd.extend(["--in-dir", str(d)])
    for ef in evidence_files or []:
        cmd.extend(["--evidence", str(ef)])

    attempts = 0
    parsed: Dict[str, Any] = {}
    while True:
        attempts += 1
        sub_env = {**dict(os.environ), "RSI_ATTEMPT": str(attempts)}
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload, ensure_ascii=False),
            cwd=str(RSI_ROOT),
            env=sub_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.stdout.strip():
            try:
                parsed = json.loads(proc.stdout)
            except json.JSONDecodeError:
                parsed = {"raw_stdout": proc.stdout}
        else:
            parsed = {"raw_stderr": proc.stderr}
        parsed["unix_returncode"] = proc.returncode
        parsed["transient_retries"] = attempts - 1

        if proc.returncode == EXIT_TEMPFAIL and (attempts - 1) < max_transient_retries:
            # Remove partial step outputs EXCEPT `_partial_checkpoint` so next attempt resumes progress
            if out_dir.exists():
                for child in list(out_dir.iterdir()):
                    if child.name == "_partial_checkpoint":
                        continue
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)
            if backend != "mock":
                time.sleep(min(2.0 * attempts, 5.0))
            continue
        break
    # Clean up `_partial_checkpoint` ONLY on success; on exhausted failure, preserve as `_aborted_partial`
    ckpt = out_dir / "_partial_checkpoint"
    if ckpt.exists():
        if parsed.get("unix_returncode") == 0:
            shutil.rmtree(ckpt, ignore_errors=True)
        elif any(ckpt.rglob("*")):
            aborted = out_dir / "_aborted_partial"
            if aborted.exists():
                shutil.rmtree(aborted, ignore_errors=True)
            os.replace(ckpt, aborted)
            parsed["aborted_partial_dir"] = str(aborted)
        else:
            shutil.rmtree(ckpt, ignore_errors=True)
    return parsed


def _summarize_verifier_failures(v_out: Dict[str, Any]) -> Dict[str, Any]:
    details = v_out.get("details", {})
    dx = details.get("docx", {}) if isinstance(details.get("docx"), dict) else {}
    iso = details.get("isolation_and_spoilers", {}) if isinstance(details.get("isolation_and_spoilers"), dict) else {}
    ir = details.get("rubric_ir") if isinstance(details.get("rubric_ir"), dict) else {}
    ex = details.get("excel", []) if isinstance(details.get("excel"), list) else []
    return {
        "failed_gates": v_out.get("failed_gates", []),
        "docx_failed_checks": [k for k, ok in dx.get("checks", {}).items() if not ok],
        "missing_eight_sections": dx.get("missing_eight_sections", []),
        "prompt_spoiler_hits": dx.get("prompt_coaching_hits", []),
        "prompt_chars_no_ws": dx.get("prompt_chars_no_ws"),
        "known_cond_chars_no_ws": dx.get("known_conditions_chars_no_ws"),
        "rubric_chars_no_ws": dx.get("rubric_chars_no_ws"),
        "sub_points_sum": dx.get("sub_points_sum"),
        "r_points_sum": dx.get("r_points_sum"),
        "subitem_mismatch": dx.get("subitem_sum_mismatches", []),
        "four_col_missing_numbers": dx.get("four_col_missing_key_numbers", []),
        "excel_issues": [
            {
                "path": Path(e.get("path", "")).name,
                "formula_count": e.get("formula_count"),
                "missing_cache_count": e.get("missing_cache_count"),
                "formula_error_count": e.get("formula_error_count"),
                "manifest_match": e.get("manifest_match"),
            }
            for e in ex
            if isinstance(e, dict) and not e.get("passed", True)
        ],
        "isolation_issues": iso.get("isolation_issues", []),
        "spoiler_hits": iso.get("spoiler_hits", [])[:8],
        "precomputed_header_hits": iso.get("precomputed_header_hits", [])[:8],
        "forbidden_sheet_hits": iso.get("forbidden_sheet_hits", [])[:8],
        "missing_m_citations": iso.get("missing_m_citations", []),
        "unverified_m_numbers": iso.get("unverified_rubric_numbers_sample", []),
        "old_number_residuals": iso.get("old_number_residuals", [])[:8],
        "entity_drift_issues": iso.get("entity_consistency_issues", []),
        "rubric_ir_issues": (ir or {}).get("issues", []),
    }


def _run_shadow_gates(factory_id: str, pkg_dir: Path) -> List[Dict[str, Any]]:
    sdir = factory_paths(factory_id)["shadow"]
    if not sdir.is_dir():
        return []
    warnings: List[Dict[str, Any]] = []
    for script in sorted(sdir.glob("shadow_*.py")):
        proc = subprocess.run(
            [sys.executable, str(script), str(pkg_dir)],
            cwd=str(RSI_ROOT),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        warnings.append({
            "gate": script.name,
            "returncode": proc.returncode,
            "status": "PASS" if proc.returncode == 0 else "WARN",
            "output": (proc.stdout.strip() or proc.stderr.strip())[:500],
        })
    return warnings


def _extract_old_numbers_from_pkg(pkg_dir: Path) -> List[str]:
    nums: List[str] = []
    for meta_name in ("package_meta.json", "package_manifest.json"):
        p = pkg_dir / meta_name
        if p.is_file():
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                raw = d.get("replaced_old_numbers", [])
                if isinstance(raw, list):
                    nums.extend(str(x).strip() for x in raw if str(x).strip())
            except json.JSONDecodeError:
                pass
    return sorted(set(nums))


def _promote_run_to_golden_pool(
    factory_id: str,
    run_id: str,
    run_state: Dict[str, Any],
    *,
    promote_mock: bool = False,
) -> Dict[str, Any]:
    fp = factory_paths(factory_id)
    teacher_dir_str = run_state.get("artifact_dirs", {}).get("04_teacher")
    if not teacher_dir_str or not Path(teacher_dir_str).is_dir():
        return {"promoted": False, "reason": "missing_04_teacher_artifacts"}

    src_dir = Path(teacher_dir_str)
    last_out = (run_state.get("history") or [{}])[-1].get("output") or {}
    raw_pid = (
        (last_out.get("problem_id") if isinstance(last_out, dict) else None)
        or run_id
    )
    safe_pid = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(raw_pid).strip()) or run_id

    if run_state.get("backend") == "mock" and not promote_mock:
        dst_root = fp["runs"] / run_id / "promoted_golden"
    else:
        dst_root = fp["golden_active"]
    dst_dir = dst_root / safe_pid
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)

    # Copy top-level problem .docx
    for doc in sorted(src_dir.glob("*.docx")):
        if not doc.name.startswith("~$"):
            shutil.copy2(doc, dst_dir / doc.name)

    # Copy purified 题目输入资料/ (only Office/CSV/PDF/TXT business files, never internal JSON/MD metadata)
    src_in = src_dir / "题目输入资料"
    dst_in = dst_dir / "题目输入资料"
    dst_in.mkdir(parents=True, exist_ok=True)
    if src_in.is_dir():
        for item in sorted(src_in.iterdir()):
            if item.is_file() and not item.name.startswith("~$") and not item.name.startswith("."):
                if item.name in ("prompt_only.md", "task_prompt.md", "package_meta.json", "package_manifest.json"):
                    continue
                shutil.copy2(item, dst_in / item.name)

    # Copy 题目标准答案/ and optional _原版归档/
    for sub_name in ("题目标准答案", "_原版归档"):
        s_sub = src_dir / sub_name
        if s_sub.is_dir():
            shutil.copytree(s_sub, dst_dir / sub_name, dirs_exist_ok=True)

    prov = {
        "problem_id": safe_pid,
        "factory_id": factory_id,
        "source_run_id": run_id,
        "promoted_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "blind_score": last_out.get("score") if isinstance(last_out, dict) else None,
        "a_class_ratio": last_out.get("a_class_ratio") if isinstance(last_out, dict) else None,
    }
    (dst_dir / "_provenance.json").write_text(json.dumps(prov, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    audit = verifier.audit_problem_dir(dst_dir, factory_id=factory_id, strict_new=True)
    if not audit["overall_passed"]:
        shutil.rmtree(dst_dir, ignore_errors=True)
        return {"promoted": False, "reason": "failed_final_gate_verification", "failed_gates": audit["failed_gates"]}
    return {"promoted": True, "problem_id": safe_pid, "path": str(dst_dir), "passed_gates": audit["passed_count"]}


def _file_or_merge_court_ticket(
    factory_id: str,
    run_id: str,
    run_state: Dict[str, Any],
    *,
    persist_mock_court: bool = False,
) -> Dict[str, Any]:
    fp = factory_paths(factory_id)
    last_step = (run_state.get("history") or [{}])[-1]
    out = last_step.get("output") if isinstance(last_step.get("output"), dict) else {}
    escalating_state = str(last_step.get("state", "06_adjudicator"))
    pid = str(out.get("problem_id") or run_id)
    tags = list(run_state.get("seed_context", {}).get("tags", []))
    domain = str(run_state.get("seed_context", {}).get("domain", ""))
    domain_tags = [x for x in ([domain] + tags) if x][:6]
    root_key = str(
        out.get("root_cause_key")
        or f"{escalating_state}:{out.get('trigger_type', 'COURT_ESCALATION')}:{domain or 'general'}"
    ).strip()

    if run_state.get("backend") == "mock" and not persist_mock_court:
        cdir = fp["runs"] / run_id / "court_inbox_mock"
    else:
        cdir = fp["court"]
    cdir.mkdir(parents=True, exist_ok=True)
    with file_lock(cdir / "_tickets"):
        for existing_p in sorted(cdir.glob("COURT-*.json")):
            d = json.loads(existing_p.read_text(encoding="utf-8"))
            if d.get("status") == "pending" and d.get("root_cause_key") == root_key:
                runs_list = list(d.get("affected_run_ids") or [])
                probs_list = list(d.get("affected_problem_ids") or ([d["problem_id"]] if d.get("problem_id") else []))
                if run_id not in runs_list:
                    runs_list.append(run_id)
                if pid not in probs_list:
                    probs_list.append(pid)
                d["affected_run_ids"] = runs_list
                d["affected_problem_ids"] = probs_list
                d["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                atomic_write_text(existing_p, json.dumps(d, ensure_ascii=False, indent=2) + "\n")
                return {"merged": True, "ticket_id": d["ticket_id"], "path": str(existing_p), "root_cause_key": root_key}

        all_existing = sorted(fp["court"].glob("COURT-*.json")) + (sorted(cdir.glob("COURT-*.json")) if cdir != fp["court"] else [])
        max_seq = 0
        for p in all_existing:
            m = re.search(r"COURT-\d{4}-(\d+)", p.stem)
            if m:
                max_seq = max(max_seq, int(m.group(1)))
        year = datetime.date.today().year
        tid = f"COURT-{year}-{max_seq + 1:04d}"

        dispute = out.get("dispute") if isinstance(out.get("dispute"), dict) else {
            "claim_a": str(out.get("claim_a") or out.get("verdict_reason") or "上游规则/数据主张 A"),
            "claim_b": str(out.get("claim_b") or "冲突法理/口径主张 B"),
        }
        options = out.get("options") if isinstance(out.get("options"), dict) else {
            "A": "采纳主张 A 并写入局部约束判例",
            "B": "采纳主张 B 并打回重修底层账套/细则",
        }
        ticket = {
            "ticket_id": tid,
            "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "root_cause_key": root_key,
            "problem_id": pid,
            "affected_problem_ids": [pid],
            "affected_run_ids": [run_id],
            "escalating_state": escalating_state,
            "trigger_type": str(out.get("trigger_type") or "SWARM_DEADLOCK"),
            "stages": [escalating_state],
            "domain_tags": domain_tags or ["通用"],
            "dispute": dispute,
            "grounding_evidence": out.get("grounding_evidence", []),
            "options": options,
            "status": "pending",
            "ruling_precedent_id": None,
        }
        dst = cdir / f"{tid}.json"
        atomic_write_text(dst, json.dumps(ticket, ensure_ascii=False, indent=2) + "\n")
        return {"merged": False, "ticket_id": tid, "path": str(dst), "root_cause_key": root_key}


def resolve_court_ticket(
    ticket_id: str,
    *,
    option: str,
    binding_rule: str,
    scope_and_exceptions: str,
    adjudicator: str = "human_cpa",
    factory_id: str = "finance_bench",
) -> Dict[str, Any]:
    fp = factory_paths(factory_id)
    tp = fp["court"] / f"{ticket_id}.json"
    if not tp.is_file():
        raise FileNotFoundError(f"未找到待裁决法庭案卷：{tp}")
    ticket = json.loads(tp.read_text(encoding="utf-8"))
    if ticket.get("status") == "ruled":
        return {"resolved": False, "reason": "already_ruled", "ticket_id": ticket_id, "precedent_id": ticket.get("ruling_precedent_id")}

    with file_lock(fp["ledger"]):
        records = load_ledger(factory_id)
        max_p = 0
        for r in records:
            m = re.search(r"PREC-\d{4}-(\d+)", str(r.get("case_id", "")))
            if m:
                max_p = max(max_p, int(m.group(1)))
        year = datetime.date.today().year
        prec_id = f"PREC-{year}-{max_p + 1:04d}"
        chosen_desc = ticket.get("options", {}).get(option, option)

        new_prec = {
            "case_id": prec_id,
            "created_at": datetime.date.today().isoformat(),
            "trigger_type": ticket.get("trigger_type", "COURT_RULING"),
            "stages": ticket.get("stages") or [ticket.get("escalating_state", "06_adjudicator")],
            "domain_tags": ticket.get("domain_tags") or ["法庭裁决"],
            "dispute": ticket.get("dispute", {}),
            "grounding_evidence": ticket.get("grounding_evidence") or [{"type": "court_ticket", "ref": ticket_id, "detail": chosen_desc}],
            "ruling": {
                "adjudicator": adjudicator,
                "verdict": f"拍板方案 {option}：{chosen_desc}",
                "binding_rule": binding_rule,
                "scope_and_exceptions": scope_and_exceptions,
            },
            "compiled_to": {"code_gate": None, "precedent_rag": True, "friction_operator": None, "dpo_pair_id": None},
            "status": "active",
            "superseded_by": None,
            "hit_count": 0,
        }
        records.append(new_prec)
        atomic_write_text(fp["ledger"], "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n")

        ticket["status"] = "ruled"
        ticket["ruled_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        ticket["chosen_option"] = option
        ticket["ruling_precedent_id"] = prec_id
        atomic_write_text(tp, json.dumps(ticket, ensure_ascii=False, indent=2) + "\n")

    unparked_runs: List[str] = []
    for rid in ticket.get("affected_run_ids", []):
        sf = fp["runs"] / rid / "state.json"
        if sf.is_file():
            with file_lock(sf):
                st = json.loads(sf.read_text(encoding="utf-8"))
                if st.get("status") == "COURT_PARKED":
                    resume_state = ticket.get("escalating_state") or "02_cfo"
                    st["current_state"] = resume_state
                    st["status"] = "ready_to_resume"
                    st.setdefault("seed_context", {})["feedback_reason"] = {
                        "from_court": ticket_id,
                        "precedent_id": prec_id,
                        "chosen_option": option,
                        "binding_rule": binding_rule,
                    }
                    atomic_write_text(sf, json.dumps(st, ensure_ascii=False, indent=2) + "\n")
                    unparked_runs.append(rid)

    compile_wiki(factory_id)
    return {
        "resolved": True,
        "ticket_id": ticket_id,
        "precedent_id": prec_id,
        "unparked_runs": unparked_runs,
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _scan_frozen_holdout_hashes(frozen_dir: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not frozen_dir.exists():
        return out
    for p in sorted(frozen_dir.rglob("*")):
        if p.is_file() and not p.name.startswith(".") and not p.name.startswith("~$"):
            rel = p.relative_to(frozen_dir).as_posix()
            out[rel] = _sha256_file(p)
    return out


def seal_holdout_hashes(factory_id: str = "finance_bench") -> Dict[str, Any]:
    fp = factory_paths(factory_id)
    files = _scan_frozen_holdout_hashes(fp["frozen"])
    payload = {
        "factory_id": factory_id,
        "sealed_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "problem_count": _count_dirs(fp["frozen"]),
        "file_count": len(files),
        "algorithm": "sha256",
        "files": files,
    }
    fp["holdout_hashes"].write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "sealed": True,
        "path": str(fp["holdout_hashes"]),
        "problem_count": payload["problem_count"],
        "file_count": payload["file_count"],
    }


def verify_holdout_integrity(
    factory_id: str = "finance_bench",
    *,
    raise_on_mismatch: bool = True,
    allow_unhydrated_clone: bool = False,
) -> Dict[str, Any]:
    """Verify disk `golden_pool/frozen_holdout/` matches Git-tracked `holdout_hashes.json`."""
    fp = factory_paths(factory_id)
    manifest_p = fp["holdout_hashes"]
    actual = _scan_frozen_holdout_hashes(fp["frozen"])
    if not manifest_p.exists():
        ok = len(actual) == 0
        res = {
            "passed": ok, "sealed": False, "unhydrated_clone": False,
            "expected_count": 0, "actual_count": len(actual),
            "modified": [], "missing": [], "unexpected": sorted(actual.keys()),
        }
        if not ok and raise_on_mismatch:
            raise ReadOnlyGuardError("冻结评测集未封存指纹清单 `holdout_hashes.json`，请先执行 `python3 factory.py holdout seal`！")
        return res

    expected = json.loads(manifest_p.read_text(encoding="utf-8")).get("files", {})
    # Fresh git clone where `.gitignore`d `golden_pool/` has not been pulled yet (0 local files)
    if expected and len(actual) == 0 and allow_unhydrated_clone:
        return {
            "passed": True,
            "sealed": True,
            "unhydrated_clone": True,
            "expected_count": len(expected),
            "actual_count": 0,
            "modified": [],
            "missing": sorted(expected.keys()),
            "unexpected": [],
        }

    modified = sorted(k for k, v in expected.items() if k in actual and actual[k] != v)
    missing = sorted(k for k in expected if k not in actual)
    unexpected = sorted(k for k in actual if k not in expected)
    ok = not (modified or missing or unexpected)
    res = {
        "passed": ok,
        "sealed": True,
        "unhydrated_clone": False,
        "expected_count": len(expected),
        "actual_count": len(actual),
        "modified": modified,
        "missing": missing,
        "unexpected": unexpected,
    }
    if not ok and raise_on_mismatch:
        raise ReadOnlyGuardError(
            f"冻结评测集 SHA-256 防篡改校验失败！modified={modified[:5]}, missing={missing[:5]}, unexpected={unexpected[:5]}"
        )
    return res


def _resolve_agent_backend(agent_name: str, loop_backend: str) -> str:
    """Resolve per-agent backend: in `hybrid` mode, read `manifest.json::executor` (`host` vs `dsh`)."""
    if loop_backend != "hybrid":
        return loop_backend
    mf_path = AGENTS_DIR / agent_name / "manifest.json"
    if mf_path.is_file():
        mf = json.loads(mf_path.read_text(encoding="utf-8"))
        ex = str(mf.get("executor", "dsh")).strip().lower()
        if ex in ("host", "dsh"):
            return ex
    return "dsh"


def _cleanup_sandbox_dir(path: Path) -> None:
    if not path.exists():
        return
    import stat as _stat
    for p in path.rglob("*"):
        try:
            p.chmod(p.stat().st_mode | _stat.S_IWUSR)
        except OSError:
            pass
    shutil.rmtree(path, ignore_errors=True)


def _infer_role_from_file(run_state: Dict[str, Any], file_hint: str) -> Optional[str]:
    """Reverse-map an attachment filename (e.g. 'M8_...') back to its 03_dept_sim role via package_meta.json."""
    if not file_hint:
        return None
    teacher_dir_str = (run_state.get("artifact_dirs") or {}).get("04_teacher")
    if not teacher_dir_str:
        return None
    meta_path = Path(teacher_dir_str) / "package_meta.json"
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    fh_low = str(file_hint).strip().lower()
    valid_roles = set(run_state.get("roles") or [])
    for m in meta.get("materials") or []:
        if not isinstance(m, dict):
            continue
        names = [str(m.get(k) or "").lower() for k in ("id", "filename", "dest_name", "source_path")]
        if any(fh_low in n or (n and n in fh_low) for n in names if n):
            if m.get("role") and (not valid_roles or m["role"] in valid_roles):
                return str(m["role"])
            src_parts = Path(str(m.get("source_path") or "")).parts
            for part in src_parts:
                if part in valid_roles:
                    return part
    return None


def _finalize_agent_step(
    *,
    factory_id: str,
    run_id: str,
    step_id: str,
    st_name: str,
    st_cfg: Dict[str, Any],
    agent: str,
    step_out: Path,
    sem_rc: int,
    out_dict: Dict[str, Any],
    precedent_ids: List[str],
    step_record: Dict[str, Any],
    run_state: Dict[str, Any],
) -> str:
    """Unified post-step handler shared by host-handoff and regular agent execution branches."""
    _append_precedent_hits(factory_id, run_id, step_id, agent, precedent_ids)
    reused_tpls = out_dict.get("reused_template_ids", []) if isinstance(out_dict, dict) else []
    tpl_res = _ingest_new_templates(factory_id, step_out, agent, run_id, step_id, reused_ids=reused_tpls)
    if tpl_res["ingested"] or tpl_res["staged_for_review"] or tpl_res["reused_bumped"]:
        step_record["template_db"] = tpl_res

    drafts_added = _archive_precedent_proposals(factory_id, run_id, step_id, out_dict.get("prec_proposals"))
    if drafts_added:
        step_record["precedent_drafts_archived"] = drafts_added

    if sem_rc == 0:
        run_state["artifact_dirs"][st_name] = str(step_out)
        roles_key = st_cfg.get("roles_output_key")
        if roles_key and isinstance(out_dict.get(roles_key), list) and out_dict[roles_key]:
            run_state["roles"] = list(out_dict[roles_key])
        if isinstance(out_dict.get("dirty_roles"), list) and out_dict["dirty_roles"]:
            valid_r = set(run_state.get("roles") or [])
            run_state["dirty_roles"] = [r for r in out_dict["dirty_roles"] if not valid_r or r in valid_r]
    elif sem_rc == 2 and out_dict:
        run_state["seed_context"]["feedback_reason"] = {
            "from_state": st_name,
            "contradiction_flag": out_dict.get("contradiction_flag"),
            "reason": out_dict.get("reason") or out_dict.get("error") or "step requested backtrack",
        }

    if "routes_by_verdict" in st_cfg and out_dict:
        v = out_dict.get("verdict", "ESCALATE_COURT")
        next_state = st_cfg["routes_by_verdict"].get(v, "COURT_PARKED")
        step_record["verdict"] = v
        if isinstance(out_dict.get("dirty_roles"), list) and out_dict["dirty_roles"]:
            valid_r = set(run_state.get("roles") or [])
            run_state["dirty_roles"] = [r for r in out_dict["dirty_roles"] if not valid_r or r in valid_r]
        if v in ("TOO_EASY", "DATA_BUG", "DATA_BUG_DEPT", "RUBRIC_OR_HARD"):
            role_issues_map: Dict[str, List[str]] = {}
            for d in (out_dict.get("defects") or []):
                if not isinstance(d, dict):
                    continue
                d_role = str(d.get("role") or "").strip()
                if not d_role and d.get("file"):
                    d_role = _infer_role_from_file(run_state, str(d["file"])) or ""
                if d_role:
                    role_issues_map.setdefault(d_role, []).append(
                        str(d.get("detail") or d.get("title") or d.get("finding") or "")
                    )
            if v == "DATA_BUG_DEPT" and role_issues_map and not run_state.get("dirty_roles"):
                run_state["dirty_roles"] = sorted(role_issues_map.keys())
            run_state["seed_context"]["feedback_reason"] = {
                "from_state": st_name,
                "verdict": v,
                "score": out_dict.get("score"),
                "a_class_ratio": out_dict.get("a_class_ratio"),
                "verdict_reason": (
                    out_dict.get("verdict_reason")
                    or out_dict.get("summary")
                    or out_dict.get("summary_for_human")
                ),
                "defects": [
                    {
                        "id": d.get("id"),
                        "class": d.get("class"),
                        "role": d.get("role") or (_infer_role_from_file(run_state, str(d.get("file") or "")) if d.get("file") else None),
                        "title": d.get("title") or d.get("finding") or d.get("detail"),
                    }
                    for d in (out_dict.get("defects") or [])
                    if isinstance(d, dict)
                ][:8],
                "role_issues": role_issues_map,
                "report_mounted_in": st_name,
            }
    else:
        next_state = st_cfg.get("on_exit", {}).get(str(sem_rc), "FAILED")
    return next_state


def _collect_completed_host_handoff(
    factory_id: str,
    run_id: str,
    run_state: Dict[str, Any],
    states_cfg: Dict[str, Any],
) -> None:
    """Ingest host-completed outputs from `pending_host_handoff` and advance state machine."""
    hh = run_state.get("pending_host_handoff")
    if not isinstance(hh, dict):
        return
    sandbox_dir = Path(hh["sandbox_dir"])
    step_out = Path(hh["step_out"])
    st_name = hh["state"]
    st_cfg = states_cfg[st_name]
    agent = hh["agent"]
    step_id = hh["step_id"]
    result_file = hh.get("result_file", "result.json")

    res_path = sandbox_dir / "outputs" / result_file
    if not res_path.is_file():
        raise FileNotFoundError(
            f"Host 交接步骤 `{step_id}_{st_name}` 尚未完成：未找到 `{res_path}`。请完成主机执行并写入该 JSON 后再 `--resume`。"
        )

    # Verify read-only inputs integrity
    hashes_file = sandbox_dir / ".staged_hashes.json"
    if hashes_file.is_file():
        staged_hashes = json.loads(hashes_file.read_text(encoding="utf-8"))
        tampered = [
            rel for rel, exp in staged_hashes.items()
            if not (sandbox_dir / rel).exists() or _sha256_file(sandbox_dir / rel) != exp
        ]
        if tampered:
            raise ReadOnlyGuardError(f"Host 沙盒只读输入被篡改：{tampered}")

    out_dict = json.loads(res_path.read_text(encoding="utf-8"))
    if not isinstance(out_dict, dict):
        out_dict = {"value": out_dict}

    # Collect outputs -> step_out & destroy ephemeral handoff sandbox
    s_outputs = sandbox_dir / "outputs"
    step_out.mkdir(parents=True, exist_ok=True)
    for item in sorted(s_outputs.rglob("*")):
        if item.is_file() and not item.name.startswith("~$"):
            target = step_out / item.relative_to(s_outputs)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
    _cleanup_sandbox_dir(sandbox_dir)

    # Determine semantic return code
    if out_dict.get("escalate_court") is True or out_dict.get("verdict") == "ESCALATE_COURT":
        sem_rc = 3
    elif out_dict.get("contradiction_flag") is True or out_dict.get("retry") is True:
        sem_rc = 2
    else:
        sem_rc = 0

    step_record: Dict[str, Any] = {
        "step_id": step_id,
        "state": st_name,
        "kind": "agent",
        "executor": "host",
        "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        "returncode": sem_rc,
        "transient_retries": 0,
        "stdin_keys_sent": hh.get("stdin_keys_sent", []),
        "mounted_dirs": hh.get("mounted_dirs", []),
        "staged_input_count": hh.get("staged_input_count", 0),
        "sandbox_destroyed": True,
        "precedent_ids": hh.get("precedent_ids", []),
        "output": out_dict,
    }
    next_state = _finalize_agent_step(
        factory_id=factory_id,
        run_id=run_id,
        step_id=step_id,
        st_name=st_name,
        st_cfg=st_cfg,
        agent=agent,
        step_out=step_out,
        sem_rc=sem_rc,
        out_dict=out_dict,
        precedent_ids=hh.get("precedent_ids", []),
        step_record=step_record,
        run_state=run_state,
    )
    step_record["next_state"] = next_state
    run_state["history"].append(step_record)
    run_state["current_state"] = next_state
    run_state.pop("pending_host_handoff", None)
    run_state["status"] = "running"


def run_factory_loop(
    *,
    factory_id: str = "finance_bench",
    run_id: str,
    seed_payload: Dict[str, Any],
    backend: str = "hybrid",
    profile: Optional[str] = None,
    resume: bool = False,
    promote_mock: bool = False,
    persist_mock_court: bool = False,
) -> Dict[str, Any]:
    verify_holdout_integrity(factory_id, raise_on_mismatch=True, allow_unhydrated_clone=True)
    lint_res = lint_factory_contracts(factory_id)
    if not lint_res["passed"]:
        raise RuntimeError(f"工厂静态契约自检未通过（python3 factory.py lint）：{lint_res['errors']}")
    fp = factory_paths(factory_id)
    pipeline = json.loads(fp["pipeline"].read_text(encoding="utf-8"))
    run_dir = fp["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    state_file = run_dir / "state.json"
    max_transient_retries = int(pipeline.get("max_transient_retries", 2))
    states_cfg = pipeline["states"]

    if resume and state_file.exists():
        run_state = json.loads(state_file.read_text(encoding="utf-8"))
        if run_state.get("status") == "AWAITING_HOST":
            _collect_completed_host_handoff(factory_id, run_id, run_state, states_cfg)
            atomic_write_text(state_file, json.dumps(run_state, ensure_ascii=False, indent=2) + "\n")
        elif run_state.get("status") == "ready_to_resume":
            run_state["status"] = "running"
    else:
        seed_ctx: Dict[str, Any] = {
            "run_id": run_id,
            "industry": seed_payload.get("industry", ""),
            "domain": seed_payload.get("domain", ""),
            "tags": list(seed_payload.get("tags", [])),
            "feedback_reason": None,
        }
        if "simulate_timeout_once" in seed_payload:
            seed_ctx["simulate_timeout_once"] = seed_payload["simulate_timeout_once"]
        run_state = {
            "factory_id": factory_id,
            "run_id": run_id,
            "backend": backend,
            "current_state": pipeline["entry_state"],
            "step": 0,
            "max_steps": int(pipeline.get("max_loop_steps", 24)),
            "seed_context": seed_ctx,
            "artifact_dirs": {},
            "roles": list(seed_payload.get("roles", [])),
            "history": [],
            "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "status": "running",
        }

    verdict_queue: List[str] = list(seed_payload.get("mock_verdict_sequence", []))

    while (
        run_state["current_state"] not in ("DONE_GOLDEN", "COURT_PARKED", "FAILED", "AWAITING_HOST")
        and run_state["step"] < run_state["max_steps"]
    ):
        st_name = run_state["current_state"]
        st_cfg = states_cfg[st_name]
        run_state["step"] += 1
        step_id = f"s{run_state['step']:02d}"
        step_out = run_dir / f"{step_id}_{st_name}"

        kind = st_cfg["kind"]
        next_state = "FAILED"
        step_record: Dict[str, Any] = {
            "step_id": step_id,
            "state": st_name,
            "kind": kind,
            "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        }
        domain = str(run_state["seed_context"].get("domain", ""))
        tags = list(run_state["seed_context"].get("tags", []))

        if kind == "agent":
            extra: Dict[str, Any] = {}
            if "routes_by_verdict" in st_cfg and backend == "mock" and verdict_queue:
                extra["force_verdict"] = verdict_queue.pop(0)

            scoped_stdin = _project_stdin(run_state["seed_context"], st_cfg.get("stdin_keys", []), extra=extra)
            mount_dirs = _resolve_mount_dirs(st_cfg.get("mount_from_states", []), run_state["artifact_dirs"])
            ev_files = _resolve_evidence_files(fp["root"], st_cfg.get("evidence_files", []))

            staged_prompt_file: Optional[Path] = None
            staged_prescore_file: Optional[Path] = None
            in_files: List[Path] = []
            prompt_src_state = st_cfg.get("extract_prompt_from_state")
            if prompt_src_state and prompt_src_state in run_state["artifact_dirs"]:
                extracted_md = verifier.extract_blind_prompt_markdown(Path(run_state["artifact_dirs"][prompt_src_state]))
                if extracted_md:
                    tmp_prompt_dir = run_dir / f".tmp_{step_id}_prompt"
                    tmp_prompt_dir.mkdir(parents=True, exist_ok=True)
                    staged_prompt_file = tmp_prompt_dir / "task_prompt.md"
                    staged_prompt_file.write_text(extracted_md, encoding="utf-8")
                    in_files.append(staged_prompt_file)

            prescore_cfg = st_cfg.get("auto_prescore_from")
            prescore_summary: Optional[Dict[str, Any]] = None
            if isinstance(prescore_cfg, dict):
                t_st = prescore_cfg.get("teacher", "04_teacher")
                b_st = prescore_cfg.get("blind", "05_blind_solver")
                if t_st in run_state["artifact_dirs"] and b_st in run_state["artifact_dirs"]:
                    prescore_obj = verifier.prescore_blind_submissions(
                        Path(run_state["artifact_dirs"][t_st]),
                        Path(run_state["artifact_dirs"][b_st]),
                    )
                    tmp_ps_dir = run_dir / f".tmp_{step_id}_prescore"
                    tmp_ps_dir.mkdir(parents=True, exist_ok=True)
                    staged_prescore_file = tmp_ps_dir / "prescore_report.json"
                    ps_txt = json.dumps(prescore_obj, ensure_ascii=False, indent=2) + "\n"
                    staged_prescore_file.write_text(ps_txt, encoding="utf-8")
                    step_out.mkdir(parents=True, exist_ok=True)
                    (step_out / "prescore_report.json").write_text(ps_txt, encoding="utf-8")
                    in_files.append(staged_prescore_file)
                    prescore_summary = {
                        "sample_count": prescore_obj.get("sample_count"),
                        "mean_estimated_score": prescore_obj.get("mean_estimated_score"),
                        "score_spread": prescore_obj.get("score_spread"),
                        "consensus_full_credit_items": prescore_obj.get("consensus_full_credit_items", []),
                        "suspect_data_bug_items": prescore_obj.get("suspect_data_bug_items", []),
                    }

            step_backend = _resolve_agent_backend(st_cfg["agent"], backend)
            env_k = os.environ.get("RSI_BLIND_SAMPLES", "").strip()
            cfg_k = int(st_cfg.get("k_samples", 1))
            k_samples = (max(1, int(env_k)) if env_k.isdigit() else max(1, cfg_k)) if "k_samples" in st_cfg else 1

            try:
                if k_samples > 1 and step_backend != "host":
                    k_results: List[Tuple[int, Dict[str, Any]]] = []
                    with concurrent.futures.ThreadPoolExecutor(max_workers=k_samples) as k_pool:
                        k_futs = {
                            k_pool.submit(
                                _invoke_unix_agent,
                                st_cfg["agent"],
                                factory_id=factory_id,
                                run_id=run_id,
                                step_id=f"{step_id}_k{k_idx}",
                                payload={**scoped_stdin, "sample_index": k_idx},
                                out_dir=step_out / "samples" / f"sample_{k_idx:02d}",
                                domain=domain,
                                tags=tags,
                                in_files=in_files,
                                in_dirs=mount_dirs,
                                evidence_files=ev_files,
                                backend=step_backend,
                                profile=profile,
                                max_transient_retries=max_transient_retries,
                            ): k_idx
                            for k_idx in range(1, k_samples + 1)
                        }
                        for fut in concurrent.futures.as_completed(k_futs):
                            k_results.append((k_futs[fut], fut.result()))
                    k_results.sort(key=lambda x: x[0])
                    ok_k = [r for _, r in k_results if r["unix_returncode"] == 0]
                    if ok_k:
                        primary_name = f"sample_{k_results[0][0]:02d}"
                        for idx_k, r_k in k_results:
                            if r_k["unix_returncode"] == 0:
                                primary_name = f"sample_{idx_k:02d}"
                                break
                        # Keep all k samples strictly inside `samples/sample_XX/` (no duplicate root copy -> zero double-count risk)
                        ens_meta = {
                            "k_samples": k_samples,
                            "succeeded_samples": len(ok_k),
                            "primary_sample": primary_name,
                            "samples_dir": "samples",
                            "samples": [
                                {
                                    "sample_id": f"sample_{idx_k:02d}",
                                    "rel_dir": f"samples/sample_{idx_k:02d}",
                                    "returncode": r_k["unix_returncode"],
                                    "output": r_k.get("output"),
                                }
                                for idx_k, r_k in k_results
                            ],
                        }
                        step_out.mkdir(parents=True, exist_ok=True)
                        (step_out / "ensemble_meta.json").write_text(
                            json.dumps(ens_meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                        )
                        (step_out / "submission_meta.json").write_text(
                            json.dumps(
                                {
                                    "completed": True,
                                    "ensemble": True,
                                    "k_samples": k_samples,
                                    "succeeded_samples": len(ok_k),
                                    "primary_sample": primary_name,
                                    "samples_root": "samples",
                                },
                                ensure_ascii=False,
                                indent=2,
                            ) + "\n",
                            encoding="utf-8",
                        )
                        res = dict(ok_k[0])
                        res["unix_returncode"] = 0
                        res["transient_retries"] = sum(int(r_k.get("transient_retries", 0)) for _, r_k in k_results)
                        res["k_samples"] = k_samples
                        res["succeeded_samples"] = len(ok_k)
                    else:
                        res = dict(k_results[0][1])
                else:
                    res = _invoke_unix_agent(
                        st_cfg["agent"],
                        factory_id=factory_id,
                        run_id=run_id,
                        step_id=step_id,
                        payload=scoped_stdin,
                        out_dir=step_out,
                        domain=domain,
                        tags=tags,
                        in_files=in_files,
                        in_dirs=mount_dirs,
                        evidence_files=ev_files,
                        backend=step_backend,
                        profile=profile,
                        max_transient_retries=max_transient_retries,
                    )
            finally:
                if staged_prompt_file is not None:
                    shutil.rmtree(staged_prompt_file.parent, ignore_errors=True)
                if staged_prescore_file is not None:
                    shutil.rmtree(staged_prescore_file.parent, ignore_errors=True)

            # Yield cleanly to Host Agent (Antigravity) when `executor == "host"`
            if res["unix_returncode"] == EXIT_HOST_HANDOFF:
                h_out = res.get("output") if isinstance(res.get("output"), dict) else {}
                run_state["pending_host_handoff"] = {
                    "step_id": step_id,
                    "state": st_name,
                    "agent": st_cfg["agent"],
                    "step_out": str(step_out),
                    "sandbox_dir": h_out.get("sandbox_dir", res.get("ephemeral_sandbox")),
                    "compiled_prompt_path": h_out.get("compiled_prompt_path"),
                    "inputs_dir": h_out.get("inputs_dir"),
                    "evidence_dir": h_out.get("evidence_dir"),
                    "outputs_dir": h_out.get("outputs_dir"),
                    "result_file": h_out.get("result_file", "result.json"),
                    "precedent_ids": res.get("precedent_ids", []),
                    "stdin_keys_sent": sorted(scoped_stdin.keys()),
                    "mounted_dirs": [str(d) for d in mount_dirs],
                    "staged_input_count": res.get("staged_input_count", 0),
                    "prescore_summary": prescore_summary,
                }
                run_state["status"] = "AWAITING_HOST"
                atomic_write_text(state_file, json.dumps(run_state, ensure_ascii=False, indent=2) + "\n")
                return run_state

            # Clear one-shot simulation flag if present
            run_state["seed_context"].pop("simulate_timeout_once", None)

            out_dict = res.get("output") if isinstance(res.get("output"), dict) else {}
            step_record["returncode"] = res["unix_returncode"]
            step_record["transient_retries"] = res.get("transient_retries", 0)
            step_record["stdin_keys_sent"] = sorted(scoped_stdin.keys())
            step_record["mounted_dirs"] = [str(d) for d in mount_dirs]
            step_record["staged_input_count"] = res.get("staged_input_count", 0)
            step_record["sandbox_destroyed"] = res.get("sandbox_destroyed")
            step_record["precedent_ids"] = res.get("precedent_ids", [])
            if "k_samples" in res:
                step_record["k_samples"] = res["k_samples"]
                step_record["succeeded_samples"] = res.get("succeeded_samples")
            if prescore_summary is not None:
                step_record["prescore_summary"] = prescore_summary
            step_record["output"] = res.get("output")

            next_state = _finalize_agent_step(
                factory_id=factory_id,
                run_id=run_id,
                step_id=step_id,
                st_name=st_name,
                st_cfg=st_cfg,
                agent=st_cfg["agent"],
                step_out=step_out,
                sem_rc=int(res["unix_returncode"]),
                out_dict=out_dict,
                precedent_ids=res.get("precedent_ids", []),
                step_record=step_record,
                run_state=run_state,
            )

        elif kind == "parallel_agent":
            roles = run_state.get("roles") or st_cfg.get("default_roles", ["sales", "warehouse", "cashier"])
            ev_files = _resolve_evidence_files(fp["root"], st_cfg.get("evidence_files", []))
            parallel_results: List[Dict[str, Any]] = []

            prev_dept_str = run_state.get("artifact_dirs", {}).get(st_name)
            prev_dept_dir = Path(prev_dept_str) if prev_dept_str and Path(prev_dept_str).is_dir() else None
            cfo_str = run_state.get("artifact_dirs", {}).get("02_cfo")
            cfo_dir = Path(cfo_str) if cfo_str and Path(cfo_str).is_dir() else None

            cur_slice_hashes = {r: _hash_role_slice(cfo_dir, r) for r in roles} if cfo_dir else {}
            old_slice_hashes = run_state.get("last_dept_slice_hashes") if isinstance(run_state.get("last_dept_slice_hashes"), dict) else {}
            explicit_dirty = [r for r in (run_state.get("dirty_roles") or []) if r in roles]

            roles_to_exec: List[str] = []
            roles_carried: List[str] = []
            if prev_dept_dir is not None:
                if explicit_dirty:
                    for r in roles:
                        if r not in explicit_dirty and (prev_dept_dir / r).is_dir():
                            roles_carried.append(r)
                        else:
                            roles_to_exec.append(r)
                elif cur_slice_hashes and old_slice_hashes:
                    cand_exec: List[str] = []
                    cand_carry: List[str] = []
                    for r in roles:
                        if cur_slice_hashes.get(r) and cur_slice_hashes.get(r) == old_slice_hashes.get(r) and (prev_dept_dir / r).is_dir():
                            cand_carry.append(r)
                        else:
                            cand_exec.append(r)
                    # Only skip unchanged roles if at least 1 role actually changed (avoid accidental full no-op)
                    if cand_exec:
                        roles_to_exec = cand_exec
                        roles_carried = cand_carry
            if not roles_to_exec:
                roles_to_exec = list(roles)
                roles_carried = []

            for r in roles_carried:
                shutil.copytree(prev_dept_dir / r, step_out / r, dirs_exist_ok=True)  # type: ignore[arg-type]

            fb_obj = run_state["seed_context"].get("feedback_reason")
            fb_role_issues = (fb_obj.get("role_issues") if isinstance(fb_obj, dict) and isinstance(fb_obj.get("role_issues"), dict) else {})

            par_backend = _resolve_agent_backend(st_cfg["agent"], backend)
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(len(roles_to_exec), 1)) as pool:
                futs = []
                for role in roles_to_exec:
                    role_extra: Dict[str, Any] = {"role": role}
                    raw_hints = fb_role_issues.get(role)
                    if isinstance(raw_hints, list) and raw_hints:
                        role_extra["role_fix_hints"] = _sanitize_role_fix_hints(raw_hints, st_cfg["agent"])
                    scoped_stdin = _project_stdin(run_state["seed_context"], st_cfg.get("stdin_keys", []), extra=role_extra)
                    mount_dirs = _resolve_mount_dirs(st_cfg.get("mount_from_states", []), run_state["artifact_dirs"], role=role)
                    futs.append(
                        pool.submit(
                            _invoke_unix_agent,
                            st_cfg["agent"],
                            factory_id=factory_id,
                            run_id=run_id,
                            step_id=step_id,
                            role=role,
                            payload=scoped_stdin,
                            out_dir=step_out / role,
                            domain=domain,
                            tags=tags,
                            in_dirs=mount_dirs,
                            evidence_files=ev_files,
                            backend=par_backend,
                            profile=profile,
                            max_transient_retries=max_transient_retries,
                        )
                    )
                for fut in concurrent.futures.as_completed(futs):
                    parallel_results.append(fut.result())

            all_reused: List[str] = []
            for r in parallel_results:
                _append_precedent_hits(factory_id, run_id, step_id, st_cfg["agent"], r.get("precedent_ids", []))
                if isinstance(r.get("output"), dict):
                    all_reused.extend(r["output"].get("reused_template_ids", []))
            tpl_res = _ingest_new_templates(factory_id, step_out, st_cfg["agent"], run_id, step_id, reused_ids=all_reused)
            if tpl_res["ingested"] or tpl_res["staged_for_review"] or tpl_res["reused_bumped"]:
                step_record["template_db"] = tpl_res

            all_ok = all(r["unix_returncode"] == 0 for r in parallel_results)
            any_tempfail = any(r["unix_returncode"] == EXIT_TEMPFAIL for r in parallel_results)
            any_fatal = any(r["unix_returncode"] == EXIT_CONFIG for r in parallel_results)
            rc = "0" if all_ok else (str(EXIT_CONFIG) if any_fatal else (str(EXIT_TEMPFAIL) if any_tempfail else "2"))
            if all_ok:
                run_state["artifact_dirs"][st_name] = str(step_out)
                if cur_slice_hashes:
                    run_state["last_dept_slice_hashes"] = cur_slice_hashes
                run_state["dirty_roles"] = []
            step_record["roles"] = roles
            step_record["executed_roles"] = roles_to_exec
            step_record["carried_forward_roles"] = roles_carried
            step_record["returncode"] = int(rc)
            step_record["transient_retries_total"] = sum(int(r.get("transient_retries", 0)) for r in parallel_results)
            step_record["all_sandboxes_destroyed"] = all(r.get("sandbox_destroyed") for r in parallel_results)
            next_state = st_cfg.get("on_exit", {}).get(rc, "FAILED")

        elif kind == "dept_verifier":
            cfo_state = st_cfg.get("cfo_state", "02_cfo")
            dept_state = st_cfg.get("dept_state", "03_dept_sim")
            cfo_dir_v = Path(run_state["artifact_dirs"].get(cfo_state, step_out))
            dept_dir_v = Path(run_state["artifact_dirs"].get(dept_state, step_out))
            step_out.mkdir(parents=True, exist_ok=True)

            d_out = verifier.verify_dept_consistency(
                cfo_dir_v,
                dept_dir_v,
                factory_id=factory_id,
                roles=run_state.get("roles") or None,
            )
            report_file = step_out / "dept_consistency_report.json"
            report_file.write_text(json.dumps(d_out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            run_state["artifact_dirs"][st_name] = str(step_out)

            if d_out["overall_passed"]:
                rc = 0
                run_state["dept_gate_retries"] = 0
                run_state["dirty_roles"] = []
                prev_fb = run_state["seed_context"].get("feedback_reason")
                if isinstance(prev_fb, dict) and prev_fb.get("from_state") == st_name:
                    run_state["seed_context"]["feedback_reason"] = None
            else:
                retries_n = int(run_state.get("dept_gate_retries", 0)) + 1
                max_role_retries = int(st_cfg.get("max_role_retries", 2))
                run_state["dirty_roles"] = list(d_out["failed_roles"])
                run_state["seed_context"]["feedback_reason"] = {
                    "from_state": st_name,
                    "failed_roles": d_out["failed_roles"],
                    "role_issues": d_out["role_issues"],
                    "report_mounted_in": st_name,
                }
                if retries_n <= max_role_retries:
                    run_state["dept_gate_retries"] = retries_n
                    rc = 2
                else:
                    run_state["dept_gate_retries"] = 0
                    rc = 3

            step_record["returncode"] = rc
            step_record["dept_verifier_summary"] = {
                "overall_passed": d_out["overall_passed"],
                "checked_roles": d_out["checked_roles"],
                "failed_roles": d_out["failed_roles"],
                "report_path": str(report_file),
            }
            next_state = st_cfg.get("on_exit", {}).get(str(rc), "FAILED")

        elif kind == "verifier":
            target_state = st_cfg.get("target_from_state", "04_teacher")
            pkg_dir = Path(run_state["artifact_dirs"].get(target_state, step_out))
            step_out.mkdir(parents=True, exist_ok=True)

            cmd_flags = st_cfg.get("command", [])
            strict_new = "--strict-new" in cmd_flags
            old_nums = _extract_old_numbers_from_pkg(pkg_dir)

            v_cmd = [sys.executable, str(RSI_ROOT / "verifier.py"), str(pkg_dir), "--factory", factory_id]
            if strict_new:
                v_cmd.append("--strict-new")
            if old_nums:
                v_cmd.extend(["--old-numbers", ",".join(old_nums)])

            proc = subprocess.run(
                v_cmd,
                cwd=str(RSI_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            rc = proc.returncode
            v_out = json.loads(proc.stdout) if proc.stdout.strip() else {"overall_passed": False, "error": proc.stderr}
            shadow_warns = _run_shadow_gates(factory_id, pkg_dir)
            if shadow_warns:
                v_out["shadow_gates"] = shadow_warns

            report_file = step_out / "verifier_report.json"
            report_file.write_text(json.dumps(v_out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            run_state["artifact_dirs"][st_name] = str(step_out)

            if rc != 0:
                run_state["seed_context"]["feedback_reason"] = {
                    "from_state": st_name,
                    **_summarize_verifier_failures(v_out),
                    "report_mounted_in": st_name,
                }
            else:
                prev_fb = run_state["seed_context"].get("feedback_reason")
                if isinstance(prev_fb, dict) and prev_fb.get("from_state") == st_name:
                    run_state["seed_context"]["feedback_reason"] = None

            step_record["returncode"] = rc
            step_record["verifier_summary"] = {
                "overall_passed": v_out.get("overall_passed"),
                "passed_count": v_out.get("passed_count"),
                "total_gates": v_out.get("total_gates"),
                "failed_gates": v_out.get("failed_gates", []),
                "target": str(pkg_dir),
                "report_path": str(report_file),
            }
            next_state = st_cfg.get("on_exit", {}).get(str(rc), "FAILED")

        step_record["next_state"] = next_state
        run_state["history"].append(step_record)
        run_state["current_state"] = next_state
        atomic_write_text(state_file, json.dumps(run_state, ensure_ascii=False, indent=2) + "\n")

    # Terminal Loop Closure
    if run_state["current_state"] == "DONE_GOLDEN":
        run_state["promotion"] = _promote_run_to_golden_pool(
            factory_id, run_id, run_state, promote_mock=promote_mock
        )
    elif run_state["current_state"] == "COURT_PARKED":
        run_state["court_ticket"] = _file_or_merge_court_ticket(
            factory_id, run_id, run_state, persist_mock_court=persist_mock_court
        )

    run_state["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    run_state["status"] = run_state["current_state"]
    atomic_write_text(state_file, json.dumps(run_state, ensure_ascii=False, indent=2) + "\n")
    return run_state


# ---------------------------------------------------------------------------
# 2.5. Static Contract Linter (`factory.py lint`) & Holdout Evaluator (`eval-holdout`)
# ---------------------------------------------------------------------------

TERMINAL_STATES = frozenset({"DONE_GOLDEN", "COURT_PARKED", "FAILED", "AWAITING_HOST"})


def lint_factory_contracts(factory_id: str = "finance_bench") -> Dict[str, Any]:
    """Static pre-flight contract check (L1-L4) preventing cross-file silent drift."""
    fp = factory_paths(factory_id)
    cfg_global = load_factory_config(factory_id)
    max_ctrl_budget = int(cfg_global.get("control_plane_max_chars", 1200))
    pipe = json.loads(fp["pipeline"].read_text(encoding="utf-8"))
    states = pipe.get("states", {})
    errors: List[str] = []

    backtrack_targets: Set[str] = set()
    role_fix_targets: Set[str] = set()

    for name, cfg in states.items():
        # L1: All transition targets exist
        targets = list(cfg.get("on_exit", {}).values()) + list(cfg.get("routes_by_verdict", {}).values())
        for t in targets:
            if t not in states and t not in TERMINAL_STATES:
                errors.append(f"[L1] {name} 路由指向不存在状态: {t}")

        if cfg.get("kind") in ("verifier", "dept_verifier"):
            for code, t in cfg.get("on_exit", {}).items():
                if code != "0" and t in states:
                    backtrack_targets.add(t)
                    if cfg["kind"] == "dept_verifier" and code == "2":
                        role_fix_targets.add(t)
        for v, t in cfg.get("routes_by_verdict", {}).items():
            if v in ("TOO_EASY", "DATA_BUG", "DATA_BUG_DEPT", "RUBRIC_OR_HARD") and t in states:
                backtrack_targets.add(t)
                if v == "DATA_BUG_DEPT":
                    role_fix_targets.add(t)

        # L3 & L4: Agent manifest / prompt / rules alignment & control-plane budget
        ag = cfg.get("agent")
        if ag:
            ag_dir = AGENTS_DIR / ag
            mf = json.loads((ag_dir / "manifest.json").read_text(encoding="utf-8"))
            p_raw = (ag_dir / "prompt.md").read_text(encoding="utf-8").strip()
            p_body = "\n".join(p_raw.splitlines()[1:]).strip() if p_raw.startswith("<!--") else p_raw
            r_txt = (ag_dir / "rules.md").read_text(encoding="utf-8").strip()
            combined = len(r_txt) + len(p_body)
            if combined > max_ctrl_budget:
                errors.append(f"[L4] agents/{ag} rules+prompt={combined} 超出控制面预算 {max_ctrl_budget} 字")
            if mf.get("isolated") and ("主动联网" in p_body or "主动联网" in r_txt or "联网检索" in r_txt):
                errors.append(f"[L4] 隔离节点 {ag} 文档含联网检索要求，与 isolated=true 冲突")
            for verdict_key in cfg.get("routes_by_verdict", {}):
                if verdict_key not in p_body or verdict_key not in r_txt:
                    errors.append(f"[L3] {ag} prompt.md 或 rules.md 缺失裁决枚举: {verdict_key}")

    # L2: Backtrack stdin projection completeness
    for t in sorted(role_fix_targets):
        if "role_fix_hints" not in states[t].get("stdin_keys", []):
            errors.append(f"[L2] {t}.stdin_keys 缺失 'role_fix_hints'，定向返修提示将被静默丢弃")
    for t in sorted(backtrack_targets - role_fix_targets):
        if "feedback_reason" not in states[t].get("stdin_keys", []):
            errors.append(f"[L2] {t}.stdin_keys 缺失 'feedback_reason'，回流诊断将被静默丢弃")

    return {
        "factory_id": factory_id,
        "passed": len(errors) == 0,
        "error_count": len(errors),
        "errors": errors,
        "checked_states": len(states),
    }


def eval_holdout(
    *,
    factory_id: str = "finance_bench",
    model: str = "deepseek-flash",
    tag: str,
    k_samples: int = 2,
    compare_with: Optional[str] = None,
    backend: str = "dsh",
    profile: Optional[str] = None,
) -> Dict[str, Any]:
    """Read-only frozen-holdout benchmark runner with multi-sample prescoring and generational delta."""
    verify_holdout_integrity(factory_id, raise_on_mismatch=True, allow_unhydrated_clone=False)
    fp = factory_paths(factory_id)
    frozen_dir = fp["frozen"]
    problems = sorted(
        p for p in frozen_dir.iterdir()
        if p.is_dir() and not p.name.startswith(".")
    )
    if not problems:
        raise FileNotFoundError(f"冻结评测集目录为空：{frozen_dir}")

    # Pre-flight check: fail fast before burning any 05_blind_solver tokens if inputs or rubric_ir.json are missing
    preflight_errors: List[str] = []
    for prob_dir in problems:
        pid = prob_dir.name
        if not (prob_dir / "题目输入资料").is_dir():
            preflight_errors.append(f"{pid}: 缺少 `题目输入资料/` 目录")
        ir_cands = [prob_dir / "rubric_ir.json", prob_dir / "题目标准答案" / "rubric_ir.json"]
        if not any(p.is_file() for p in ir_cands):
            preflight_errors.append(f"{pid}: 缺少 `rubric_ir.json`（无法自动算分，拒绝空跑烧 Token）")
    if preflight_errors:
        raise RuntimeError("eval-holdout Pre-flight 校验失败：\n- " + "\n- ".join(preflight_errors))

    eval_root = fp["evals"] / tag
    eval_root.mkdir(parents=True, exist_ok=True)
    k_samples = max(1, int(k_samples))

    old_blind_env = os.environ.get("RSI_DSH_BLIND_MODEL")
    os.environ["RSI_DSH_BLIND_MODEL"] = model
    per_problem: List[Dict[str, Any]] = []
    try:
        for prob_dir in problems:
            pid = prob_dir.name
            pub_in = prob_dir / "题目输入资料"
            if not pub_in.is_dir():
                per_problem.append({"problem_id": pid, "status": "SKIPPED_NO_INPUTS"})
                continue
            prompt_md = verifier.extract_blind_prompt_markdown(prob_dir)
            tmp_p_dir = eval_root / f".tmp_{pid}_prompt"
            tmp_p_dir.mkdir(parents=True, exist_ok=True)
            prompt_file = tmp_p_dir / "task_prompt.md"
            prompt_file.write_text(prompt_md, encoding="utf-8")

            prob_eval_dir = eval_root / pid
            k_res: List[Tuple[int, Dict[str, Any]]] = []
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=k_samples) as pool:
                    futs = {
                        pool.submit(
                            _invoke_unix_agent,
                            "05_blind_solver",
                            factory_id=factory_id,
                            run_id=f"eval_{tag}_{pid}",
                            step_id=f"k{idx}",
                            payload={"run_id": f"eval_{tag}_{pid}", "sample_index": idx},
                            out_dir=prob_eval_dir / "samples" / f"sample_{idx:02d}",
                            in_files=[prompt_file],
                            in_dirs=[pub_in],
                            backend=backend,
                            profile=profile,
                            max_transient_retries=1,
                        ): idx
                        for idx in range(1, k_samples + 1)
                    }
                    for fut in concurrent.futures.as_completed(futs):
                        k_res.append((futs[fut], fut.result()))
            finally:
                shutil.rmtree(tmp_p_dir, ignore_errors=True)

            k_res.sort(key=lambda x: x[0])
            ok_cnt = sum(1 for _, r in k_res if r.get("unix_returncode") == 0)
            prescore = verifier.prescore_blind_submissions(prob_dir, prob_eval_dir)
            per_problem.append({
                "problem_id": pid,
                "k_samples": k_samples,
                "succeeded_samples": ok_cnt,
                "prescore_available": bool(prescore.get("available")),
                "mean_estimated_score": prescore.get("mean_estimated_score"),
                "median_estimated_score": prescore.get("median_estimated_score"),
                "score_spread": prescore.get("score_spread"),
                "sample_scores": prescore.get("sample_scores", []),
                "consensus_full_credit_items": prescore.get("consensus_full_credit_items", []),
                "suspect_data_bug_items": prescore.get("suspect_data_bug_items", []),
            })
    finally:
        if old_blind_env is None:
            os.environ.pop("RSI_DSH_BLIND_MODEL", None)
        else:
            os.environ["RSI_DSH_BLIND_MODEL"] = old_blind_env

    scored_vals = [float(p["mean_estimated_score"]) for p in per_problem if p.get("prescore_available") and p.get("mean_estimated_score") is not None]
    overall_mean = round(sum(scored_vals) / len(scored_vals), 2) if scored_vals else None

    comparison: Optional[Dict[str, Any]] = None
    if compare_with:
        prev_p = fp["evals"] / f"{compare_with}.json"
        if prev_p.is_file():
            prev_data = json.loads(prev_p.read_text(encoding="utf-8"))
            prev_by_id = {p["problem_id"]: p for p in prev_data.get("problems", [])}
            deltas = []
            for p in per_problem:
                old = prev_by_id.get(p["problem_id"])
                if old and p.get("mean_estimated_score") is not None and old.get("mean_estimated_score") is not None:
                    deltas.append({
                        "problem_id": p["problem_id"],
                        "prev_score": old["mean_estimated_score"],
                        "curr_score": p["mean_estimated_score"],
                        "delta": round(float(p["mean_estimated_score"]) - float(old["mean_estimated_score"]), 2),
                    })
            prev_overall = prev_data.get("overall_mean_estimated_score")
            comparison = {
                "baseline_tag": compare_with,
                "overall_mean_delta": (
                    round(float(overall_mean) - float(prev_overall), 2)
                    if (overall_mean is not None and prev_overall is not None)
                    else None
                ),
                "per_problem_deltas": deltas,
            }

    report = {
        "factory_id": factory_id,
        "tag": tag,
        "model": model,
        "backend": backend,
        "k_samples": k_samples,
        "evaluated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "problem_count": len(per_problem),
        "scored_problem_count": len(scored_vals),
        "overall_mean_estimated_score": overall_mean,
        "comparison": comparison,
        "problems": per_problem,
    }
    out_json = fp["evals"] / f"{tag}.json"
    atomic_write_text(out_json, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    report["report_path"] = str(out_json)
    return report


# ---------------------------------------------------------------------------
# 3. Precedents, Court, Pool Audit, Scoped Git Ratchet & Live Monitor
# ---------------------------------------------------------------------------

def audit_pool(factory_id: str = "finance_bench", strict_new: bool = False) -> Dict[str, Any]:
    fp = factory_paths(factory_id)
    fcfg = load_factory_config(factory_id)
    legacy_prefixes = tuple((fcfg.get("pools") or {}).get("legacy_import_prefixes") or ("HL_", "DS_"))
    results: List[Dict[str, Any]] = []
    # 1. Active new-generation pool (e.g. golden_pool_0.2/) — always audited with strict_new=True
    if fp["golden_active"].is_dir() and fp["golden_active"].resolve() != fp["golden"].resolve():
        for p in sorted(fp["golden_active"].iterdir()):
            if p.is_dir() and not p.name.startswith(".") and p.name != "frozen_holdout":
                r = verifier.audit_problem_dir(p, factory_id=factory_id, strict_new=True)
                results.append({
                    "tier": fp["golden_active"].name,
                    "problem_id": p.name,
                    "_legacy_import": False,
                    "passed": r["overall_passed"],
                    "passed_count": r["passed_count"],
                    "total_gates": r["total_gates"],
                    "failed_gates": r["failed_gates"],
                })
    # 2. Legacy golden_pool/
    if fp["golden"].is_dir():
        for p in sorted(fp["golden"].iterdir()):
            if p.is_dir() and not p.name.startswith(".") and p.name != "frozen_holdout":
                is_legacy = p.name.startswith(legacy_prefixes)
                r = verifier.audit_problem_dir(p, factory_id=factory_id, strict_new=(strict_new and not is_legacy))
                results.append({
                    "tier": "golden_pool_legacy" if is_legacy else "golden_pool",
                    "problem_id": p.name,
                    "_legacy_import": is_legacy,
                    "passed": r["overall_passed"],
                    "passed_count": r["passed_count"],
                    "total_gates": r["total_gates"],
                    "failed_gates": r["failed_gates"],
                })
    # 3. Frozen holdout
    if fp["frozen"].is_dir():
        for p in sorted(fp["frozen"].iterdir()):
            if p.is_dir() and not p.name.startswith("."):
                is_legacy = p.name.startswith(legacy_prefixes)
                r = verifier.audit_problem_dir(p, factory_id=factory_id, strict_new=(strict_new and not is_legacy))
                results.append({
                    "tier": "frozen_holdout",
                    "problem_id": p.name,
                    "_legacy_import": is_legacy,
                    "passed": r["overall_passed"],
                    "passed_count": r["passed_count"],
                    "total_gates": r["total_gates"],
                    "failed_gates": r["failed_gates"],
                })
    passed_n = sum(1 for x in results if x["passed"])
    return {
        "factory": factory_id,
        "total_problems": len(results),
        "passed_problems": passed_n,
        "all_passed": passed_n == len(results),
        "results": results,
    }


def compact_hits_to_ledger(factory_id: str = "finance_bench") -> Dict[str, Any]:
    fp = factory_paths(factory_id)
    with file_lock(fp["ledger"]), file_lock(fp["hits_log"]):
        extra = _extra_hit_counts(factory_id)
        if not extra:
            return {"compacted": False, "merged_hits": 0}
        records = load_ledger(factory_id)
        merged = 0
        for r in records:
            delta = extra.get(r.get("case_id", ""), 0)
            if delta:
                r["hit_count"] = int(r.get("hit_count", 0)) + delta
                merged += delta
        atomic_write_text(fp["ledger"], "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n")
        atomic_write_text(fp["hits_log"], "")
    compile_wiki(factory_id)
    return {"compacted": True, "merged_hits": merged}


def load_ledger(factory_id: str = "finance_bench") -> List[Dict[str, Any]]:
    p = factory_paths(factory_id)["ledger"]
    if not p.exists():
        return []
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def compile_wiki(factory_id: str = "finance_bench") -> Dict[str, Any]:
    fp = factory_paths(factory_id)
    records = load_ledger(factory_id)
    extra_hits = _extra_hit_counts(factory_id)
    fp["wiki"].mkdir(parents=True, exist_ok=True)
    for old in fp["wiki"].glob("PREC-*.md"):
        old.unlink()
    by_agent: Dict[str, List[Dict[str, Any]]] = {}
    active_n = 0
    for rec in records:
        if rec.get("status") == "active":
            active_n += 1
        for st in rec.get("stages", ["unassigned"]):
            by_agent.setdefault(st, []).append(rec)
        cid = rec["case_id"]
        total_h = int(rec.get("hit_count", 0)) + extra_hits.get(cid, 0)
        ev_lines = [f"- **{e.get('type','ref')}** `{e.get('ref','')}`：{e.get('detail','')}" for e in rec.get("grounding_evidence", [])]
        comp = rec.get("compiled_to", {})
        sup = f"\n> [!WARNING]\n> 本判例已被 [[{rec['superseded_by']}]] 推翻替代。\n" if rec.get("superseded_by") else ""
        card = f"""# {cid} · {' / '.join(rec.get('domain_tags', [])[:3])}

- **状态**：`{rec.get('status')}` ｜ **类型**：`{rec.get('trigger_type')}` ｜ **创建日期**：`{rec.get('created_at')}` ｜ **累计命中**：`{total_h}`
- **适用子 Agent**：{', '.join(f'`{s}`' for s in rec.get('stages', []))}
- **领域标签**：{' '.join(f'`{t}`' for t in rec.get('domain_tags', []))}
{sup}
## 争议事实
- **主张 A**：{rec.get('dispute', {}).get('claim_a', '')}
- **主张 B**：{rec.get('dispute', {}).get('claim_b', '')}

## 外源真值依据
{chr(10).join(ev_lines) if ev_lines else '- 暂无'}

## 约束裁决
- **裁决结论**：{rec.get('ruling', {}).get('verdict', '')}
- **强制规则**：{rec.get('ruling', {}).get('binding_rule', '')}
- **适用边界与例外**：{rec.get('ruling', {}).get('scope_and_exceptions', '')}

## 编译去向
- **硬门禁**：`{comp.get('code_gate') or '未编译'}` ｜ **摩擦算子**：`{comp.get('friction_operator') or '无'}`

---
返回总索引：[[index]]
"""
        (fp["wiki"] / f"{cid}.md").write_text(card, encoding="utf-8")

    idx = [
        f"# 活体判例法知识库总索引 (`factories/{factory_id}`)",
        "",
        f"> 总计 **{len(records)}** 条 ｜ Active **{active_n}** 条 ｜ 可直接用 Obsidian 打开。",
        "",
    ]
    for st in sorted(by_agent):
        idx.append(f"## 子 Agent `{st}` ({len(by_agent[st])} 条)")
        for r in by_agent[st]:
            h = int(r.get("hit_count", 0)) + extra_hits.get(r["case_id"], 0)
            idx.append(f"- [[{r['case_id']}]] (`{r.get('status')}`, hits={h}) — {r.get('ruling', {}).get('binding_rule', '')}")
        idx.append("")
    (fp["wiki"] / "index.md").write_text("\n".join(idx), encoding="utf-8")
    return {"factory": factory_id, "total": len(records), "active": active_n, "wiki_dir": str(fp["wiki"])}


def lint_precedents(factory_id: str = "finance_bench", regression_size: int = 0, min_reg: int = 20) -> Dict[str, Any]:
    records = load_ledger(factory_id)
    extra_hits = _extra_hit_counts(factory_id)
    id_map = {r["case_id"]: r for r in records}
    issues, candidates = [], []
    unlocked = regression_size >= min_reg
    for r in records:
        cid = r["case_id"]
        total_h = int(r.get("hit_count", 0)) + extra_hits.get(cid, 0)
        if not r.get("ruling", {}).get("scope_and_exceptions"):
            issues.append({"case_id": cid, "severity": "WARN", "msg": "缺少适用边界与例外声明"})
        if not r.get("grounding_evidence"):
            issues.append({"case_id": cid, "severity": "ERROR", "msg": "缺少外源真值依据"})
        sup = r.get("superseded_by")
        if sup and sup not in id_map:
            issues.append({"case_id": cid, "severity": "ERROR", "msg": f"superseded_by 指向不存在判例 {sup}"})
        if r.get("status") == "active" and total_h >= 5 and not r.get("compiled_to", {}).get("code_gate"):
            candidates.append({
                "case_id": cid, "hit_count": total_h, "kernel_mutation_allowed": unlocked,
                "suggestion": "可提议优化全局 prompt.md" if unlocked else f"冷启动锁定 ({regression_size}/{min_reg})：仅保留为局部判例或进 shadow_gates/",
            })
    return {
        "factory": factory_id, "total_precedents": len(records),
        "active_precedents": sum(1 for r in records if r.get("status") == "active"),
        "regression_suite_size": regression_size, "kernel_mutation_unlocked": unlocked,
        "issue_count": len(issues), "issues": issues, "promotion_candidates": candidates,
    }


def list_court(factory_id: str = "finance_bench", status: str = "pending") -> List[Dict[str, Any]]:
    cdir = factory_paths(factory_id)["court"]
    if not cdir.exists():
        return []
    out = []
    for p in sorted(cdir.glob("COURT-*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        if status == "all" or d.get("status") == status:
            out.append(d)
    return out


def render_batch_sheet(factory_id: str = "finance_bench") -> str:
    pending = list_court(factory_id, "pending")
    if not pending:
        return f"# 法庭批量拍板单 (`{factory_id}`)\n\n当前无待裁决案卷（0 件）。"
    lines = [
        f"# 法庭批量拍板单 (`{factory_id}`)",
        "",
        f"> 待裁决案卷：**{len(pending)}** 件（按 `root_cause_key` 同源合并，拍板 1 次解锁关联全部题目）。",
        "",
        "| 案卷号 | 关联题目 | 争议类型 / 标签 | 主张 A vs 主张 B | 备选拍板方案 |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for t in pending:
        aff = ", ".join(t.get("affected_problem_ids") or [t.get("problem_id", "")])
        tags = " / ".join(t.get("domain_tags", [])[:3])
        disp = f"A：{t['dispute']['claim_a']} ｜ B：{t['dispute']['claim_b']}"
        opts = "；".join(f"□ {k}：{v}" for k, v in t.get("options", {}).items())
        lines.append(f"| `{t['ticket_id']}` | {aff} | `{t['trigger_type']}` ({tags}) | {disp} | {opts} |")
    return "\n".join(lines)


def _git(args: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(RSI_ROOT), capture_output=True, text=True, check=False)


def _dirty() -> List[str]:
    out = []
    for ln in _git(["status", "--porcelain"]).stdout.splitlines():
        if len(ln) > 3:
            p = ln[3:].strip()
            out.append(p.split(" -> ")[-1].strip() if " -> " in p else p)
    return out


def ratchet_status() -> Dict[str, Any]:
    h, b = _git(["rev-parse", "--short", "HEAD"]), _git(["rev-parse", "--abbrev-ref", "HEAD"])
    dirty = _dirty()
    return {"branch": b.stdout.strip() if b.returncode == 0 else "unborn", "head": h.stdout.strip() if h.returncode == 0 else "none", "dirty_count": len(dirty), "dirty_files": dirty}


def ratchet_checkpoint(message: str, allow_protected: bool = False, extra_paths: Optional[List[str]] = None, factory_id: str = "finance_bench") -> Dict[str, Any]:
    lint_res = lint_factory_contracts(factory_id)
    if not lint_res["passed"]:
        raise RuntimeError(f"契约静态自检失败，拒绝提交棘轮：{lint_res['errors']}")
    dirty = _dirty()
    if not allow_protected:
        verify_holdout_integrity(factory_id, raise_on_mismatch=True)
        for f in dirty:
            if any(f == s or s in f for s in READONLY_PROTECTED_SUFFIXES):
                raise ReadOnlyGuardError(f"只读标尺保护触发！自动化棘轮禁止修改 `{f}`。")

    if allow_protected:
        stage_targets = list(RATCHET_ASSET_ALLOWLIST) + ["factory.py", "agent_run.py", "verifier.py", "driver.py", ".gitignore"]
    else:
        stage_targets = list(RATCHET_ASSET_ALLOWLIST)
    if extra_paths:
        stage_targets.extend(extra_paths)

    existing_targets = [t for t in stage_targets if (RSI_ROOT / t).exists()]
    add_res = _git(["add", "--", *existing_targets])
    if add_res.returncode != 0:
        raise RuntimeError(f"git add failed: {add_res.stderr.strip()}")

    staged = _git(["diff", "--cached", "--name-only"]).stdout.splitlines()
    if not staged:
        return {"committed": False, "reason": "no controlled assets staged (unrelated local files left untouched)", "status": ratchet_status()}

    c = _git(["commit", "-m", message])
    if c.returncode != 0:
        raise RuntimeError(c.stderr)
    return {"committed": True, "message": message, "staged_count": len(staged), "status": ratchet_status()}


def ratchet_revert(hard: bool = False) -> Dict[str, Any]:
    prev = _git(["rev-parse", "--short", "HEAD"]).stdout.strip()
    if hard:
        r = _git(["reset", "--hard", "HEAD~1"])
        mode = "hard_reset"
    else:
        r = _git(["revert", "--no-edit", "HEAD"])
        mode = "non_destructive_revert"
    if r.returncode != 0:
        raise RuntimeError(r.stderr)
    return {"reverted_from": prev, "mode": mode, "status": ratchet_status()}


def ratchet_log(limit: int = 10) -> List[Dict[str, str]]:
    r = _git(["log", f"-n{limit}", "--pretty=format:%h|%ad|%s", "--date=short"])
    return [{"hash": p[0], "date": p[1], "message": p[2]} for ln in r.stdout.splitlines() if len(p := ln.split("|", 2)) == 3]


def _count_dirs(d: Path, exclude: Tuple[str, ...] = ()) -> int:
    return sum(1 for p in d.iterdir() if p.is_dir() and not p.name.startswith(".") and p.name not in exclude) if d.exists() else 0


def refresh_state_md(factory_id: str = "finance_bench") -> Dict[str, Any]:
    fp = factory_paths(factory_id)
    fcfg = load_factory_config(factory_id)
    factory_ver = str(fcfg.get("version", "v0.7.0"))
    golden_active_n = (
        _count_dirs(fp["golden_active"], exclude=("frozen_holdout",))
        if fp["golden_active"].resolve() != fp["golden"].resolve()
        else 0
    )
    golden_n = _count_dirs(fp["golden"], exclude=("frozen_holdout",))
    frozen_n = _count_dirs(fp["frozen"])
    reg_size = golden_active_n + golden_n + frozen_n
    records = load_ledger(factory_id)
    extra_hits = _extra_hit_counts(factory_id)
    active_n = sum(1 for r in records if r.get("status") == "active")
    hits = sum(int(r.get("hit_count", 0)) + extra_hits.get(r["case_id"], 0) for r in records)
    lint = lint_precedents(factory_id, regression_size=reg_size)
    pending_ct = list_court(factory_id, "pending")
    tpl_records = load_template_index(factory_id)
    tpl_staged = list_staged_templates(factory_id)
    holdout_chk = verify_holdout_integrity(factory_id, raise_on_mismatch=False, allow_unhydrated_clone=True)
    gstat = ratchet_status()
    commits = ratchet_log(5)
    agents = list_stateless_agents()
    agent_chars: Dict[str, int] = {}
    agent_tiers: Dict[str, str] = {}
    agent_executors: Dict[str, str] = {}
    for ag in agents:
        raw = (AGENTS_DIR / ag / "prompt.md").read_text(encoding="utf-8").strip()
        body = "\n".join(raw.splitlines()[1:]).strip() if raw.startswith("<!--") else raw
        agent_chars[ag] = len(body)
        mf = json.loads((AGENTS_DIR / ag / "manifest.json").read_text(encoding="utf-8"))
        agent_tiers[ag] = str(mf.get("tier", "worker"))
        ex = str(mf.get("executor", "dsh"))
        md_name = str(mf.get("model", "default"))
        agent_executors[ag] = f"{ex}:{md_name}"

    phase = (
        f"冷启动期 ({reg_size}/20 题) — 全局 prompt.md 冻结，仅写局部判例 & shadow_gates；预期拍板率 25%–40%"
        if reg_size < 20
        else (f"爬坡期 ({reg_size}/100 题) — 解锁跨题门槛进化；预期拍板率 10%–20%" if reg_size < 100 else f"稳态期 ({reg_size}+ 题) — 预期拍板率 ~5%")
    )

    holdout_label = (
        f"UNHYDRATED (待拉取 {holdout_chk['expected_count']} 文件)"
        if holdout_chk.get("unhydrated_clone")
        else (f"PASS ({holdout_chk['actual_count']} 文件)" if holdout_chk["passed"] else "ALERT! 校验异常")
    )

    st = {
        "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "active_factory": factory_id,
        "maturity_phase": phase,
        "kernel_mutation_unlocked": lint["kernel_mutation_unlocked"],
        "stateless_agents": agents,
        "agent_prompt_chars": agent_chars,
        "agent_tiers": agent_tiers,
        "golden_pool_active_dir": fp["golden_active"].name,
        "golden_pool_active_count": golden_active_n,
        "golden_pool_count": golden_n,
        "frozen_holdout_count": frozen_n,
        "holdout_integrity": holdout_chk,
        "precedents_total": len(records),
        "precedents_active": active_n,
        "precedents_total_hits": hits,
        "template_db_count": len(tpl_records),
        "template_staging_count": len(tpl_staged),
        "court_pending": len(pending_ct),
        "git": gstat,
        "recent_commits": commits,
    }

    md = f"""# Swarm-RSI 工厂实时监控状态 (STATE.md)

> 自动刷新（`{st['updated_at']}`）｜ OS 内核 + 容器运行时 + HAL 驱动架构 (`{factory_ver}`) ｜ 新窗口读本文件 0 秒接管。

## 当前活跃工厂：`factories/{factory_id}/`
- **演进阶段**：{phase}
- **全局 `prompt.md` 自动进化**：`{'已解锁' if lint['kernel_mutation_unlocked'] else '冷启动冻结中 (仅写局部判例与 Shadow WARN)'}`
- **黄金题池（本地磁盘，`.gitignore` 剥离）**：新池 `{fp['golden_active'].name}` **`{golden_active_n}`** 题 ｜ 历史池 `golden_pool` `{golden_n}` 题 ｜ **冻结评测集**：`{frozen_n}` 题（SHA-256 防篡改校验：`{holdout_label}`）
- **活体判例**：总计 `{len(records)}` 条（Active `{active_n}` ｜ 累计命中 `{hits}` 次 ｜ Lint 异常 `{lint['issue_count']}`）
- **真实世界表样资料库 (`anchors/template_db/`)**：已归档权威表样 **`{len(tpl_records)}`** 份（待审 `staging/`：`{len(tpl_staged)}` 份）
- **法庭待拍板队列 (`court_inbox/`)**：**`{len(pending_ct)}`** 件

## 共享无状态子 Agent 池 (`agents/` · 零业务数据，控制面预算 ≤ 1,200 字)
{chr(10).join(f'- `agents/{k}/` (`{agent_executors[k]}`)：`prompt.md` = {v} 字（临时沙盒按次建毁）' for k, v in agent_chars.items())}

## Git 棘轮状态（运行期只读锁：`factory.py` / `agent_run.py` / `verifier.py` / `driver.py` / `*/frozen_holdout/`）
- **当前位置**：`{gstat['branch']}` @ `{gstat['head']}`（未提交变更 `{gstat['dirty_count']}` 项）
{chr(10).join(f"- `{c['hash']}` ({c['date']}) {c['message']}" for c in commits) or '- 尚无提交'}
"""
    with file_lock(STATE_MD_PATH):
        atomic_write_text(STATE_MD_PATH, md)
    return st


def run_batch_loops(
    *,
    factory_id: str = "finance_bench",
    seeds: List[Dict[str, Any]],
    tag: str,
    backend: str = "hybrid",
    profile: Optional[str] = None,
    max_workers: int = 3,
    resume: bool = False,
    promote_mock: bool = False,
    persist_mock_court: bool = False,
) -> Dict[str, Any]:
    """Run multiple independent problem-generation loops concurrently with isolated run_ids & sandboxes."""
    if not seeds:
        raise ValueError("seeds 列表不能为空")
    lint_res = lint_factory_contracts(factory_id)
    if not lint_res["passed"]:
        raise RuntimeError(f"契约静态自检失败，拒绝启动并发批次：{lint_res['errors']}")

    fp = factory_paths(factory_id)
    fp["runs"].mkdir(parents=True, exist_ok=True)
    workers = max(1, min(int(max_workers), len(seeds)))
    started_at = datetime.datetime.now().isoformat(timespec="seconds")

    jobs: List[Tuple[str, Dict[str, Any]]] = []
    for idx, item in enumerate(seeds, start=1):
        seed_copy = dict(item) if isinstance(item, dict) else {}
        rid = str(seed_copy.pop("run_id", "") or f"{tag}_{idx:02d}").strip()
        jobs.append((rid, seed_copy))

    def _run_one(rid: str, seed_obj: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        try:
            st = run_factory_loop(
                factory_id=factory_id,
                run_id=rid,
                seed_payload=seed_obj,
                backend=backend,
                profile=profile,
                resume=resume,
                promote_mock=promote_mock,
                persist_mock_court=persist_mock_court,
            )
            return {
                "run_id": rid,
                "status": st.get("status"),
                "current_state": st.get("current_state"),
                "step": st.get("step"),
                "elapsed_seconds": round(time.time() - t0, 2),
                "promotion": st.get("promotion"),
                "pending_host_handoff": st.get("pending_host_handoff"),
                "error": None,
            }
        except Exception as exc:
            return {
                "run_id": rid,
                "status": "ERROR",
                "current_state": None,
                "step": None,
                "elapsed_seconds": round(time.time() - t0, 2),
                "promotion": None,
                "pending_host_handoff": None,
                "error": f"{type(exc).__name__}: {exc}",
            }

    results: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_run_one, rid, sobj): rid for rid, sobj in jobs}
        for fut in concurrent.futures.as_completed(futs):
            results.append(fut.result())

    order_map = {rid: i for i, (rid, _) in enumerate(jobs)}
    results.sort(key=lambda r: order_map.get(r["run_id"], 999))

    counts: Dict[str, int] = {}
    for r in results:
        st_lbl = str(r.get("status") or "UNKNOWN")
        counts[st_lbl] = counts.get(st_lbl, 0) + 1

    summary = {
        "factory_id": factory_id,
        "batch_tag": tag,
        "backend": backend,
        "max_workers": workers,
        "total_runs": len(results),
        "status_counts": counts,
        "started_at": started_at,
        "finished_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "runs": results,
    }
    summary_path = fp["runs"] / f"{tag}_batch_summary.json"
    atomic_write_text(summary_path, json.dumps(summary, ensure_ascii=False, indent=2))
    refresh_state_md(factory_id)
    return summary


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="factory.py", description="Swarm-RSI Multi-Factory Unix-Pipe Orchestrator")
    parser.add_argument("--factory", default="finance_bench")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="刷新 STATE.md 并输出工厂实时状态")
    sub.add_parser("lint", help="静态校验 pipeline/manifest/rules/prompt 跨文件契约（L1-L4）")

    p_ev = sub.add_parser("eval-holdout", help="冻结评测集离线多样本自动评测与代际对比")
    p_ev.add_argument("--model", default="deepseek-flash")
    p_ev.add_argument("--tag", required=True)
    p_ev.add_argument("--k-samples", type=int, default=2)
    p_ev.add_argument("--compare-with", default=None)
    p_ev.add_argument("--backend", default="dsh", choices=["dsh", "mock"])
    p_ev.add_argument("--profile", default=None)

    p_loop = sub.add_parser("loop", help="启动状态机 Loop（有记忆增量返修 + 零喂饭盲测 + 终态闭环）")
    p_loop.add_argument("--run-id", required=True)
    p_loop.add_argument("--seed-json", default="{}")
    p_loop.add_argument("--seed-file", type=Path, default=None)
    p_loop.add_argument("--backend", default="hybrid", choices=["hybrid", "dsh", "mock"])
    p_loop.add_argument("--profile", default=None)
    p_loop.add_argument("--resume", action="store_true")
    p_loop.add_argument("--promote-mock", action="store_true")
    p_loop.add_argument("--persist-mock-court", action="store_true")

    p_bloop = sub.add_parser("batch-loop", help="一次性并发跑多道题（独立 run_id/沙盒 + 共享文件锁）")
    p_bloop.add_argument("--seeds-file", type=Path, required=True, help="JSON 数组文件，每项为一道题的 seed 对象（可含自定义 run_id）")
    p_bloop.add_argument("--tag", required=True, help="批次标签（默认生成 <tag>_01, <tag>_02...）")
    p_bloop.add_argument("--backend", default="hybrid", choices=["hybrid", "dsh", "mock"])
    p_bloop.add_argument("--profile", default=None)
    p_bloop.add_argument("--max-workers", type=int, default=3)
    p_bloop.add_argument("--resume", action="store_true")
    p_bloop.add_argument("--promote-mock", action="store_true")
    p_bloop.add_argument("--persist-mock-court", action="store_true")

    p_aud = sub.add_parser("audit", help="调用只读 verifier.py 执行 14 项硬门禁")
    p_aud.add_argument("problem_dir", type=Path)
    p_aud.add_argument("--old-numbers", default="")
    p_aud.add_argument("--strict-new", action="store_true")

    p_pool = sub.add_parser("pool", help="黄金题池与冻结集全量门禁体检")
    pools = p_pool.add_subparsers(dest="pool_cmd", required=True)
    p_pa = pools.add_parser("audit")
    p_pa.add_argument("--strict-new", action="store_true")

    p_pr = sub.add_parser("precedent")
    ps = p_pr.add_subparsers(dest="prec_cmd", required=True)
    ps.add_parser("compile-wiki")
    ps.add_parser("lint")
    ps.add_parser("compact-hits")

    p_tpl = sub.add_parser("template", help="管理真实世界单据与母本资料库（含 staging 准入审核）")
    ts = p_tpl.add_subparsers(dest="tpl_cmd", required=True)
    p_tl = ts.add_parser("list")
    p_tl.add_argument("--staging", action="store_true", help="查看待审 staging 区表样")
    p_ta = ts.add_parser("approve", help="审核通过 staging 表样并转入正式库")
    p_ta.add_argument("template_id")

    p_ho = sub.add_parser("holdout", help="冻结评测集 SHA-256 防篡改指纹管理")
    hs = p_ho.add_subparsers(dest="ho_cmd", required=True)
    hs.add_parser("verify", help="校验磁盘 frozen_holdout/ 与 Git 锁定的 holdout_hashes.json 一致")
    hs.add_parser("seal", help="重新封存 holdout_hashes.json（仅限人工确认扩容评测集时使用）")

    p_ct = sub.add_parser("court")
    cs = p_ct.add_subparsers(dest="court_cmd", required=True)
    p_ci = cs.add_parser("inbox")
    p_ci.add_argument("--status", default="pending", choices=["pending", "ruled", "all"])
    cs.add_parser("batch-sheet")
    p_cr = cs.add_parser("resolve", help="拍板裁决法庭案卷：自动写入新判例、重编 Wiki 并解锁挂起 Run")
    p_cr.add_argument("ticket_id")
    p_cr.add_argument("--option", required=True, help="选定的拍板方案键（如 A 或 B）")
    p_cr.add_argument("--rule", required=True, help="沉淀写入判例账本的强制约束规则（binding_rule）")
    p_cr.add_argument("--scope", required=True, help="适用范围与例外边界（scope_and_exceptions）")
    p_cr.add_argument("--adjudicator", default="human_cpa")

    p_rat = sub.add_parser("ratchet")
    rs = p_rat.add_subparsers(dest="rat_cmd", required=True)
    rs.add_parser("status")
    p_rc = rs.add_parser("checkpoint")
    p_rc.add_argument("-m", "--message", required=True)
    p_rc.add_argument("--allow-protected", action="store_true")
    p_rv = rs.add_parser("revert")
    p_rv.add_argument("--hard", action="store_true", help="显式破坏性 reset --hard（默认无损 git revert）")
    p_rl = rs.add_parser("log")
    p_rl.add_argument("-n", type=int, default=10)

    args = parser.parse_args(argv)
    fid = args.factory

    if args.cmd == "status":
        print(json.dumps(refresh_state_md(fid), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "lint":
        res = lint_factory_contracts(fid)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["passed"] else 2
    if args.cmd == "eval-holdout":
        res = eval_holdout(
            factory_id=fid,
            model=args.model,
            tag=args.tag,
            k_samples=args.k_samples,
            compare_with=args.compare_with,
            backend=args.backend,
            profile=args.profile,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "batch-loop":
        seeds_data = json.loads(args.seeds_file.read_text(encoding="utf-8"))
        if not isinstance(seeds_data, list):
            parser.error("--seeds-file 必须是 JSON 数组")
        res = run_batch_loops(
            factory_id=fid,
            seeds=seeds_data,
            tag=args.tag,
            backend=args.backend,
            profile=args.profile,
            max_workers=args.max_workers,
            resume=args.resume,
            promote_mock=args.promote_mock,
            persist_mock_court=args.persist_mock_court,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        sc = res.get("status_counts", {})
        if sc.get("FAILED", 0) > 0 or sc.get("ERROR", 0) > 0:
            return 2
        if sc.get("AWAITING_HOST", 0) > 0:
            return 10
        return 0
    if args.cmd == "loop":
        seed = json.loads(args.seed_file.read_text(encoding="utf-8")) if args.seed_file else json.loads(args.seed_json)
        res = run_factory_loop(
            factory_id=fid,
            run_id=args.run_id,
            seed_payload=seed,
            backend=args.backend,
            profile=args.profile,
            resume=args.resume,
            promote_mock=args.promote_mock,
            persist_mock_court=args.persist_mock_court,
        )
        refresh_state_md(fid)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["status"] == "DONE_GOLDEN" else (10 if res["status"] == "AWAITING_HOST" else (3 if res["status"] == "COURT_PARKED" else 2))
    if args.cmd == "audit":
        old_n = [x.strip() for x in args.old_numbers.split(",") if x.strip()]
        res = verifier.audit_problem_dir(args.problem_dir, old_numbers=old_n, factory_id=fid, strict_new=args.strict_new)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["overall_passed"] else 2
    if args.cmd == "pool":
        res = audit_pool(fid, strict_new=args.strict_new)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["all_passed"] else 2
    if args.cmd == "precedent":
        if args.prec_cmd == "compile-wiki":
            print(json.dumps(compile_wiki(fid), ensure_ascii=False, indent=2))
        elif args.prec_cmd == "lint":
            st = refresh_state_md(fid)
            reg_sz = st.get("golden_pool_active_count", 0) + st["golden_pool_count"] + st["frozen_holdout_count"]
            print(json.dumps(lint_precedents(fid, regression_size=reg_sz), ensure_ascii=False, indent=2))
        elif args.prec_cmd == "compact-hits":
            print(json.dumps(compact_hits_to_ledger(fid), ensure_ascii=False, indent=2))
            refresh_state_md(fid)
        return 0
    if args.cmd == "template":
        if args.tpl_cmd == "list":
            data = list_staged_templates(fid) if args.staging else load_template_index(fid)
            print(json.dumps(data, ensure_ascii=False, indent=2))
        elif args.tpl_cmd == "approve":
            print(json.dumps(approve_staged_template(args.template_id, fid), ensure_ascii=False, indent=2))
            refresh_state_md(fid)
        return 0
    if args.cmd == "holdout":
        if args.ho_cmd == "verify":
            res = verify_holdout_integrity(fid, raise_on_mismatch=False)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["passed"] else 4
        if args.ho_cmd == "seal":
            print(json.dumps(seal_holdout_hashes(fid), ensure_ascii=False, indent=2))
            refresh_state_md(fid)
            return 0
    if args.cmd == "court":
        if args.court_cmd == "inbox":
            print(json.dumps(list_court(fid, args.status), ensure_ascii=False, indent=2))
        elif args.court_cmd == "batch-sheet":
            print(render_batch_sheet(fid))
        elif args.court_cmd == "resolve":
            res = resolve_court_ticket(
                args.ticket_id,
                option=args.option,
                binding_rule=args.rule,
                scope_and_exceptions=args.scope,
                adjudicator=args.adjudicator,
                factory_id=fid,
            )
            refresh_state_md(fid)
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "ratchet":
        if args.rat_cmd == "status":
            print(json.dumps(ratchet_status(), ensure_ascii=False, indent=2))
        elif args.rat_cmd == "checkpoint":
            refresh_state_md(fid)
            print(json.dumps(ratchet_checkpoint(args.message, allow_protected=args.allow_protected, factory_id=fid), ensure_ascii=False, indent=2))
        elif args.rat_cmd == "revert":
            print(json.dumps(ratchet_revert(hard=args.hard), ensure_ascii=False, indent=2))
            refresh_state_md(fid)
        elif args.rat_cmd == "log":
            print(json.dumps(ratchet_log(args.n), ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
