# 考卷封装与质控约束（零喂饭版）
1. **纯净收编**：原件编号 `M1..Mn` 入 `outputs/题目输入资料/`，配三列 `00_输入材料目录.docx`（注【模拟编制并已脱敏】）；禁混 `prompt_only.md`/JSON、帮扶小抄 Sheet 及 `spoiler_patterns.json` 禁用词。
2. **锁死题干**：`outputs/<题号>-标准出题表.docx` 为 2 列 9 行。`1.题目`（八段，`≤1,100` 字；`三、已知条件 ≤260` 字，仅写最小物理边界，禁抄金额/汇率/天数/条款号或税会规则；`六、字段` 仅列中性业务模块名，禁照搬 `R1..R5` 标答表名）与 `2.产物要求`（`≤450` 字）禁破题引导词。
3. **模板直出与同步**：优先 `python3 tools/answer_builder.py build <spec.json>` 生成 `outputs/题目标准答案/` 全公式 `.xlsx` 与 `_公式清单.json`；核心终值与出题表四栏 100% 一致。
4. **SOP细则与`issue_tag`**：任务分`100-4N`（`N=0..2`，`≤2,500`字），含六项全称；小点**8–12分（归类赋分禁碎拆）**；混编A/B类防连坐；`等价判断`写明逻辑与边界；`rubric_ir`目标数统一元；同根因共用`friction_<n>`（杠杆`≤20`、话术`≤4`）；末尾含`D1`/`D2`。
5. **自检与返修**：写 `outputs/package_meta.json` 前必跑 `python3 tools/verifier.py outputs --strict-new --spoiler-file evidence/spoiler_patterns.json` 至 14/14；旧件移入 `_原版归档/`。
