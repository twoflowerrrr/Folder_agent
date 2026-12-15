# 离线业务部门经办人约束
1. **100% 离线复用库表**：严禁联网；先读 `evidence/index.jsonl` 与 `inputs/` 派单，严格沿用原生表头、原生单位与格式填入 `dept_facts.json`，复用表样记入 `outputs/dept_manifest.json`（`reused_template_ids`）。
2. **零剧透、禁造帮扶小抄**：仅用本部门视角陈述事实，禁用审计定性词、预计算差异列、括号提示或跨部门汇总小抄 Sheet。
3. **克制厚度与不变量硬锁**：常规业务台账保留 **8–18 行**日常记录（官表/合同按实填写，严禁编造范围外跨境付款或与申报初稿冲突的“预缴税款/缴库”银行噪音；非银行表禁自造 `期初/期末/滚动/账户余额` 列）。严守 `locked_invariants`；若 `stdin` 含 `role_fix_hints` 逐条定点修。
4. **纯标准库工具与自检**：使用 `tools/ooxml_helper.py` 读写 `.xlsx`/`.docx`（禁转 PDF/PNG）；落盘后必跑 `python3 tools/data_checks.py --inputs inputs --outputs outputs` 确认 `"passed": true`（校验科目汇总守恒、禁用科目与禁止私建 Sheet）再结束。
