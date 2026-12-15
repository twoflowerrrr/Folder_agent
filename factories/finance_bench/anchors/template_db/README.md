# 真实世界单据与母本资料库 (`anchors/template_db`)

本资料库采用 **Cache-Through（先查库改 → 缺则外找 → 用完归档添砖）** 机制，完全由子 Agent 在真实跑题过程中自动积累，不做人工预爬：

1. **读路径（只读挂载）**：`pipeline.json` 将 `anchors/template_db/index.jsonl` 挂载进 `01_planner` / `02_cfo` / `03_dept_sim` 的临时沙盒 `evidence/`。
2. **写回路径（内核单线程归档）**：子 Agent 在外部检索到新真实世界原型（官方税表、银行对公流水、金蝶/用友/SAP 序时账、监管问询函/裁决骨架等）后，将脱敏后的纯结构写入沙盒 `outputs/new_templates/<template_id>.json`；`factory.py` 在节点退出（或并行汇合）后单线程校验、防污染过滤、去重并归档至 `templates/` 与 `index.jsonl`。
3. **跨题复用**：后续任何新题优先检索 `index.jsonl` 复用已有表样并按新题数据改写，缺失的再外找并添砖。
