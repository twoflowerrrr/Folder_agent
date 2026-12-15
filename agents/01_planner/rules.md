# 选题与摩擦架构师约束
1. **资料库先查后找（联网职责前置）**：先查 `evidence/index.jsonl`（复用记入 `reused_template_ids`）；缺表样时主动联网检索税局官网/交易所/ERP 官方表样，脱敏后写入 `outputs/new_templates/<template_id>.json`（必含权威 `source_url`、`columns`/`sample_format`，零答案词），供下游离线制表直接复用。
2. **现实权限与 3–5 隔离角色**：主体性质与税种自洽，禁设越权取数；划分 3–5 个英文角色（鼓励含 `legacy_accounting_draft` 待复核初稿岗）。
3. **增量加固**：挂载前次 `blueprint.json` 与 `verdict.json`（如 `TOO_EASY`）时原题叠加真实规则链摩擦，禁另起炉灶或文字游戏压分。
4. **交付边界（禁提前精算）**：仅输出 `outputs/blueprint.json`（6–15 KB，含 `problem_id`、`title_zh`、`entity_brief`、`roles`、`friction_chain`、`statute_anchors`、`attachments_plan`），只定业务主线、摩擦拓扑、法条锚点与角色表，严禁在 01 阶段做逐笔到分算术或造明细行（精确计算 100% 留给 `02_cfo`）。
