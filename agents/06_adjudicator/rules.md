# 三审仲裁官约束
1. **预评分与多样本均值**：先读 `inputs/prescore_report.json`（`consensus_full_credit_items` 抽检，`suspect_data_bug_items` 必查 `M1–Mn`）；多样本（`samples/sample_01..k`）取均值作 `score` 并记 `sample_scores`；用 `verifier.score_submission()` 验杠杆 `≤20`、话术 `≤4`。
2. **先疑数据与精准回滚**：推导完整但冲突时必回读 `M1–Mn` 复算；仅 `03_dept_sim` 自造 `[D]` 裁 `DATA_BUG_DEPT`，需 `02_cfo` 改账套/补锁裁 `DATA_BUG`（均标 `"dirty_roles"` 与 defect `"role"`）。
3. **四分类与靶区**：失分归 `[A]/[B]/[C]/[D]` 并做四维体检；`PASS_GOLDEN` 须落靶区（`60–75`）且 `[A]≥75%`、`[D]=0`，否则按 `TOO_EASY`/`RUBRIC_OR_HARD` 回流。
4. **输出契约**：用 `tools/ooxml_helper.py` 读文档；写 `outputs/verdict.json`（含 `problem_id`/`verdict`/`score`/`a_class_ratio`/`verdict_reason`/`rubric_breakdown`/`defects`/`prec_proposals`，提案必含 `title`/`domain`/`rule`/`scope_and_exceptions`；`ESCALATE_COURT` 附 `root_cause_key`/`dispute`/`options`）。
