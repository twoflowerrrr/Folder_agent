# Swarm-RSI 工厂总控手册（Unix 通道 + 无状态 Agent 池 + HAL 宿主驱动）

你当前位于 **Swarm-RSI 群体智能与多工厂复用的 AI 训练底座**（全相对路径、零宿主绑定，Antigravity / DSH / Claude Code / 公司内网网关 / 任意 Agent 均可 0 秒接管并自适配）。

## 核心架构：内核与驱动分离 + 属性与数据分离

```text
./
├── AGENTS.md                        ← 本文件（平台无关总控规范，0 秒接管协议）
├── STATE.md                         ← 自动刷新的实时监控状态
├── factory.py                       ← 【OS 内核 · 运行期只读】多工厂状态机 Loop + 判例/法庭/Git棘轮
├── agent_run.py                     ← 【OS 内核 · 运行期只读】Unix 通道执行器 + 隔离防火墙 + 临时沙盒
├── verifier.py                      ← 【OS 内核 · 运行期只读】14 项确定性硬门禁 + Decimal 杠杆封顶算分器
├── driver.py                        ← 【HAL 驱动 · 仅适配期可改】唯一允许新宿主经确认后改写的调用适配层
│
├── agents/                          ← 【共享无状态子 Agent 池 · 零业务数据！全工厂复用】
│   ├── _shared/tools/               ← 共享无状态标准库工具（如 ooxml_helper.py，按次只读挂载）
│   ├── 01_planner/                  ← manifest.json (含 tier=high) + rules.md + prompt.md + tools/
│   ├── 02_cfo/                      ← tier=high 全局精算与 3–5 角色物理隔离切片
│   ├── 03_dept_sim/                 ← denylist + 二进制 XML 物理隔离，按岗位并行拉起外部沙盒
│   ├── 04_teacher/                  ← 锁死题干字数与零破题封装 + 有记忆增量返修
│   ├── 05_blind_solver/             ← 极简最小说明裸考基线（零破题提示、零判例注入）
│   └── 06_adjudicator/
│
└── factories/                       ← 【可横向扩展的多工厂目录 · 数据与规则独立于 agents/】
    └── finance_bench/               ← 财税审计 L3 难题生产与 AI 训练工厂
        ├── pipeline.json            ← 声明式状态机拓扑（退出码 0/2/3 条件路由 + 并行扇出）
        ├── precedents/              ← 本工厂活体判例账本 (ledger.jsonl + Obsidian wiki/)
        ├── anchors/                 ← 本工厂外源现实锚点 (行业/摩擦算子/剧透库/raw->compiled)
        ├── court_inbox/             ← 交流口 2：待拍板案卷（同源合并 + 批量 A/B 单）
        ├── shadow_gates/            ← 新门禁影子观察区（WARN 满 10 题零误杀再升格）
        ├── holdout_hashes.json      ← 冻结评测集 SHA-256 防篡改指纹清单（进 Git，只读锁保护）
        ├── golden_pool/             ← 本地成品黄金题池（含 frozen_holdout/，不进 Git 零二进制膨胀）
        └── runs/                    ← 每次状态机运行的纯数据沉淀与断点续跑 state.json（不进 Git）
```

## 适配期 vs. 运行期铁律（HAL 宿主自适配协议）
1. **适配期（迁移至新宿主启动器时，须先与用户沟通确认）**：
   - 新宿主读完 `AGENTS.md` 后，根据自身权限边界（如本地 `dsh` / 宿主内置 CLI / 企业 API 网关），**仅允许改写 `driver.py` 中的 `call_agent()`**（严禁改动 `factory.py` / `agent_run.py` / `verifier.py`）。
   - 改完必须跑 `python3 driver.py --selftest` 冒烟验证，经用户确认后执行 `python3 factory.py ratchet checkpoint --allow-protected -m "adapt driver for <host>"` 锁定。
2. **运行期（日常跑批与自动进化，4 个核心 `.py` 与 `holdout_hashes.json` 全部只读锁死）**：
   - 自动化循环与子 Agent 严禁修改 `factory.py`、`agent_run.py`、`verifier.py`、`driver.py`、`holdout_hashes.json` 或 `*/frozen_holdout/`，违规将被 SHA-256 指纹锁与 Git 棘轮 `ReadOnlyGuardError` 直接拦截。
   - 如子 Agent 需调用其他子 Agent，一律走 `python3 agent_run.py <target>`，统一经由 `driver.py` 与外部临时沙盒执行，严禁绕过隔离。
3. **其余核心铁律**：
   - 先读 `STATE.md`，禁止心算；
   - `agents/` 严禁存放业务数据（临时沙盒建在外部 `/tmp/rsi_sandboxes/...` 按次建毁并校验 SHA-256）；
   - 控制面（`prompt.md <= 1,200 字`）与证据面（`--evidence` 无损挂载）严格分离；
   - 回归集 `< 20` 题前冻结全局 `prompt.md` 自动变异，新边界先写带 `scope_and_exceptions` 的局部判例，新门禁先入 `shadow_gates/`。

## 常用命令
- 驱动自检：`python3 driver.py --selftest`
- 工厂状态：`python3 factory.py status`
- 状态机 Loop：`python3 factory.py loop --run-id demo_01 --seed-json '{"industry":"制造业"}' --backend mock|dsh`
- Unix 管道单跑子 Agent：`echo '{"industry":"制造业"}' | python3 agent_run.py 01_planner --factory finance_bench --backend print-prompt`
- 14 项硬门禁体检：`python3 verifier.py factories/finance_bench/golden_pool/DS_Q01`（新题严检加 `--strict-new`）
- 题池全量体检：`python3 factory.py pool audit`
- 法庭批量拍板与结案：`python3 factory.py court batch-sheet` ｜ `python3 factory.py court resolve <ticket_id> --option A --rule "..." --scope "..."`
- 判例 Wiki 编译与体检：`python3 factory.py precedent compile-wiki|lint`
- 冻结集防篡改校验：`python3 factory.py holdout verify`（扩容确认后：`python3 factory.py holdout seal`）
- 真实表样资料库：`python3 factory.py template list [--staging]` ｜ `python3 factory.py template approve <id>`
- Git 棘轮：`python3 factory.py ratchet status|checkpoint|revert|log`
