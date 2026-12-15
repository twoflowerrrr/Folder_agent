#!/usr/bin/env python3
"""Swarm-RSI Zero-Dependency Real-Time Mission Control Dashboard.

Pure Python 3.9+ stdlib (zero pip dependencies).
Serves `dashboard.html` and reads:
  - factories/<factory>/pipeline.json
  - factories/<factory>/telemetry/state.json  (optional, falls back to disk scan)
  - factories/<factory>/telemetry/events.jsonl (optional)

Usage:
  python3 dashboard.py --factory finance_bench --port 8765
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

RSI_ROOT = Path(__file__).resolve().parent


def _count_dirs(path: Path, exclude: set[str] | None = None) -> int:
    if not path.is_dir():
        return 0
    ex = exclude or set()
    return sum(1 for p in path.iterdir() if p.is_dir() and not p.name.startswith(".") and p.name not in ex)


def _count_jsonl(path: Path) -> int:
    if not path.is_file():
        return 0
    return sum(1 for ln in path.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip())


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _build_state_payload(factory_id: str) -> Dict[str, Any]:
    fdir = RSI_ROOT / "factories" / factory_id
    pipeline = _load_json(fdir / "pipeline.json", {})
    cfg = _load_json(fdir / "factory_config.json", {})
    telemetry_state = _load_json(fdir / "telemetry" / "state.json", None)

    pools = cfg.get("pools", {})
    active_pool_name = pools.get("active_dir", "golden_pool_0.2")
    legacy_pool_name = pools.get("legacy_dir", "golden_pool")

    active_golden = _count_dirs(fdir / active_pool_name, {"frozen_holdout"})
    legacy_golden = _count_dirs(fdir / legacy_pool_name, {"frozen_holdout"})
    holdout_count = _count_dirs(fdir / legacy_pool_name / "frozen_holdout") or _count_dirs(
        fdir / active_pool_name / "frozen_holdout"
    )
    precedents_count = _count_jsonl(fdir / "precedents" / "ledger.jsonl")
    hits_count = _count_jsonl(fdir / "precedents" / "hits.jsonl")
    court_pending = (
        sum(1 for p in (fdir / "court_inbox").glob("COURT-*.json"))
        if (fdir / "court_inbox").is_dir()
        else 0
    )

    active_runs: List[Dict[str, Any]] = []
    if isinstance(telemetry_state, dict) and "active_runs" in telemetry_state:
        active_runs = telemetry_state.get("active_runs", [])
    else:
        runs_dir = fdir / "runs"
        if runs_dir.is_dir():
            for rdir in sorted(runs_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:12]:
                if not rdir.is_dir() or rdir.name.startswith("."):
                    continue
                st = _load_json(rdir / "state.json", {})
                active_runs.append({
                    "run_id": rdir.name,
                    "stage": st.get("current_state") or st.get("state") or "unknown",
                    "status": st.get("status") or "idle",
                    "started_at": st.get("updated_at") or datetime.datetime.fromtimestamp(
                        rdir.stat().st_mtime
                    ).isoformat(timespec="seconds"),
                    "attempt": st.get("attempt", 1),
                    "last_exit": st.get("last_exit_code", 0),
                    "fan_out": st.get("fan_out", []),
                    "completed_stages": st.get("completed_states", []),
                })

    events: List[Dict[str, Any]] = []
    events_path = fdir / "telemetry" / "events.jsonl"
    if events_path.is_file():
        lines = [ln for ln in events_path.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
        for ln in lines[-50:]:
            try:
                events.append(json.loads(ln))
            except Exception:
                continue
        events.reverse()

    return {
        "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "telemetry_connected": telemetry_state is not None,
        "factory": {
            "id": factory_id,
            "version": cfg.get("version", "v0.7.4"),
            "active_golden": active_golden,
            "legacy_golden": legacy_golden,
            "holdout_count": holdout_count,
            "total_pool": active_golden + legacy_golden + holdout_count,
            "target_count": cfg.get("cold_start_threshold", 20),
            "precedents_count": precedents_count,
            "hits_count": hits_count,
            "court_pending": court_pending,
        },
        "pipeline": pipeline,
        "active_runs": active_runs,
        "recent_events": events,
    }


def make_handler(factory_id: str):
    html_path = RSI_ROOT / "dashboard.html"

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send(self, code: int, content_type: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path in ("/", "/index.html"):
                if not html_path.is_file():
                    self._send(404, "text/plain; charset=utf-8", b"dashboard.html not found")
                    return
                self._send(200, "text/html; charset=utf-8", html_path.read_bytes())
                return

            if self.path.startswith("/api/state"):
                payload = _build_state_payload(factory_id)
                self._send(
                    200,
                    "application/json; charset=utf-8",
                    json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                )
                return

            self._send(404, "application/json; charset=utf-8", b'{"error":"not_found"}')

    return DashboardHandler


def main() -> None:
    p = argparse.ArgumentParser(description="Swarm-RSI Mission Control Dashboard")
    p.add_argument("--factory", default="finance_bench", help="Factory ID under factories/")
    p.add_argument("--host", default="127.0.0.1", help="Bind host")
    p.add_argument("--port", type=int, default=8765, help="Bind port")
    args = p.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.factory))
    print(f"Swarm-RSI Dashboard running at http://{args.host}:{args.port} (factory={args.factory})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
        server.server_close()


if __name__ == "__main__":
    main()
