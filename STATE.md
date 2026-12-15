# Swarm-RSI 工厂实时监控状态 (STATE.md)

> 自动刷新（`2026-12-09T10:22:38`）｜ OS 内核 + 容器运行时 + HAL 驱动架构 (`v0.7.4`) ｜ 新窗口读本文件 0 秒接管。

## 当前活跃工厂：`factories/finance_bench/`
- **演进阶段**：冷启动期 (16/20 题) — 全局 prompt.md 冻结，仅写局部判例 & shadow_gates；预期拍板率 25%–40%
- **全局 `prompt.md` 自动进化**：`冷启动冻结中 (仅写局部判例与 Shadow WARN)`
- **黄金题池（本地磁盘，`.gitignore` 剥离）**：新池 `golden_pool_0.2` **`3`** 题 ｜ 历史池 `golden_pool` `10` 题 ｜ **冻结评测集**：`3` 题（SHA-256 防篡改校验：`PASS (33 文件)`）
- **活体判例**：总计 `16` 条（Active `16` ｜ 累计命中 `495` 次 ｜ Lint 异常 `0`）
- **真实世界表样资料库 (`anchors/template_db/`)**：已归档权威表样 **`15`** 份（待审 `staging/`：`6` 份）
- **法庭待拍板队列 (`court_inbox/`)**：**`1`** 件

## 共享无状态子 Agent 池 (`agents/` · 零业务数据，控制面预算 ≤ 1,200 字)
- `agents/01_planner/` (`host:host-antigravity`)：`prompt.md` = 332 字（临时沙盒按次建毁）
- `agents/02_cfo/` (`host:host-antigravity`)：`prompt.md` = 415 字（临时沙盒按次建毁）
- `agents/03_dept_sim/` (`dsh:deepseek-flash`)：`prompt.md` = 340 字（临时沙盒按次建毁）
- `agents/04_teacher/` (`dsh:deepseek-flash`)：`prompt.md` = 365 字（临时沙盒按次建毁）
- `agents/05_blind_solver/` (`dsh:deepseek-flash`)：`prompt.md` = 157 字（临时沙盒按次建毁）
- `agents/06_adjudicator/` (`host:host-antigravity`)：`prompt.md` = 388 字（临时沙盒按次建毁）

## Git 棘轮状态（运行期只读锁：`factory.py` / `agent_run.py` / `verifier.py` / `driver.py` / `*/frozen_holdout/`）
- **当前位置**：`main` @ `37b5fd9`（未提交变更 `5` 项）
- `37b5fd9` (2026-12-09) v0.7.4a: skip metadata labels in data_checks _find_col_idx & lock court ticket writes
- `a17f54d` (2026-12-09) v0.7.4: fix P0 template_index lock race, /tmp/rsi_locks, prescore qualitative bug, ERP multi-row header scan & N>0 IR health
- `7146b2c` (2026-12-09) v0.7.3: harden 03 bank-noise & 04 neutral-fields/yuan-rubric rules, refine template-B prescore
- `a2d6e4b` (2026-12-09) docs: enrich 01_planner playbook with hardliquod 19-problem postmortem & SKILL_01/02 rules
- `bcd4fe4` (2026-12-09) docs: distill hardliquod & v0.7 testpoint playbook for 01_planner and mount in pipeline.json
