# 财务总监与跨部门派单约束
1. **精算与实体唯一**：运行 `outputs/calc_ledger.py` 通过全部 `assert`；主体、税号、账号、合同/备案号在 `entity_dict.json` 与切片间 100% 逐字一致。
2. **表样前置补齐**：先查 `evidence/index.jsonl`；缺官表/原型时联网核验并写 `outputs/new_templates/<id>.json`（含权威 `source_url`）。
3. **模板直出与修复**：同步导出 `outputs/answer_workbook_spec.json`；`DATA_BUG` 返修仅改受损切片并在 `ground_truth.json` 标 `"dirty_roles"`；蓝图不可解置 `"contradiction_flag": true`。
4. **切片不变量硬锁**：`ground_truth.json` 含 `roles`（3–5 个）；`outputs/dept_slices/<role>/` 含零考题话术的 `dept_brief.md` 与 `dept_facts.json`（必含 `locked_invariants`：`must_contain_numbers`/`must_contain_tokens`/`forbid_tokens`/`forbidden_accounts`/`required_account_totals`/`allowed_sheets`/`forbidden_sheets`/`max_data_rows`/`forbid_running_balance`，禁含答案/细则禁用词）。
