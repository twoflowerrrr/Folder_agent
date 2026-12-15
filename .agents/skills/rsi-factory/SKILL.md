---
name: rsi-factory
description: >-
  Operate the HAL-decoupled Unix-pipe Swarm-RSI factory (`factory.py` + `agent_run.py`
  + read-only `verifier.py` + host-adaptable `driver.py` + stateless `agents/` pool +
  `factories/<id>/`). Use whenever checking status, porting `driver.py` to a new host,
  running factory loops, auditing problems, or managing precedents/court.
---

# Swarm-RSI Unix-Pipe + HAL Factory Skill

1. Read `STATE.md` at the repo root for instant factory context.
2. **Porting phase (human-approved only)**: adapt ONLY `driver.py::call_agent()`, verify via `python3 driver.py --selftest`, then lock via `python3 factory.py ratchet checkpoint --allow-protected -m "..."`.
3. **Runtime phase**: `factory.py`, `agent_run.py`, `verifier.py`, `driver.py`, and `*/frozen_holdout/` are strictly read-only.
4. Run single stateless agents via `python3 agent_run.py <agent> --factory <id> ...`, full state-machine loops via `python3 factory.py loop ...`, and 13-point verification via `python3 verifier.py <dir>`.
