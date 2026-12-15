# Swarm-RSI 群体智能出题与 AI 训练工厂 · 系统架构与设计理念 (`v0.3.2`)

> **一句话定位**：一套**全相对路径、零宿主绑定、OS 内核与 HAL 驱动分离、Agent 属性与运行数据分离**的 Unix 通道多工厂底座——先用外源真实接地 + 物理隔离群体协作稳定产出 L3 级高信噪比财税审计难题，再通过**判例法三审法庭 + SFT / DPO / RLVR 混合可验证奖励**将群体智能持续编译进单体 AI 模型权重，实现垂直领域的可验证递归自提升（Domain-Bounded RSI）。

---

## 一、六大核心设计理念（为什么长成现在这个样子）

### 1. 群体智能内化，而非“老师蒸馏”（Swarm-to-Single Bootstrapping）
不存在一个能在单一上下文里同时记住最新税法、真实年报结构、5 个部门独立原始台账、40 行明细精确计算和评卷防作弊的“全知老师”。
我们采用类 AlphaZero 的不对称放大逻辑：
$$\text{单体模型 } M_t \xrightarrow{\text{上下文隔离多Agent协作 + 真实财报/法规接地 + Python 符号验算 + 对抗修正}} \text{群体产出 } Y^*_{\text{swarm}} \xrightarrow{\text{SFT / DPO / RLVR 权重内化}} M_{t+1}$$
只要群体系统 $S(M_t)$ 借助**隔离分工 + 外源真实证据 + 符号验证**持续强于单体 $M_t$，把更强的 $M_{t+1}$ 放回群体循环，就形成了不依赖固定老师上限的自进化闭环。

### 2. 三层操作系统解耦：OS 内核 → 容器运行时 → HAL 驱动
受操作系统架构启发，全仓仅保留 **4 个纯 Python 标准库文件**（零第三方 `pip` 依赖），严格划分职责与写权限：

| 层级 | 文件 | 职责边界 | 生命周期权限 |
| :--- | :--- | :--- | :--- |
| **OS 编排内核** | `factory.py` | 读取工厂 `pipeline.json`，驱动状态机 `while` 循环、白名单输入投影、磁盘工件交接、单线程记录判例命中、法庭队列与白名单 Git 棘轮；**永不 `import driver`**，强制经由 Unix 子进程调用运行时 | **运行期严格只读** |
| **容器运行时** | `agent_run.py` | 加载无状态 `agents/<name>/`，执行全文零截断 `denylist` 防火墙，在仓库外 `/tmp/rsi_sandboxes/` 按次建毁临时沙盒（只读输入 + SHA-256 防篡改），将结果回收至 `--out-dir` 并透出标准 Unix 退出码（`0/2/3/4`） | **运行期严格只读** |
| **只读标尺法庭** | `verifier.py` | 对标 Karpathy `prepare.py`：直接冷读磁盘 OOXML（`.xlsx` `<f>`/`<v>` 标签与 `.docx` 表格 XML），执行 13 项确定性硬门禁与 Python `Decimal` 杠杆封顶算分（`≤ 20 分`） | **运行期严格只读** |
| **HAL 宿主驱动** | `driver.py` | 唯一暴露 `call_agent()` 适配口；负责把具体宿主（Antigravity / DSH / Claude Code / 公司内网网关）的 CLI 或 API 映射为统一磁盘工件契约（优先读 `outputs/<result_file>`）与语义退出码（含 `TimeoutExpired → 2`、可选 OS 级 `sandbox-exec` 隔离） | **仅适配期经人工确认可改，运行期只读锁死** |

### 3. Agent 属性与业务数据彻底分离（Unix Filter 模式）
就像 `/usr/bin/grep` 绝不会把你的业务文件塞进 `/usr/bin/grep/workspace/` 一样：
- **`agents/<name>/` 是纯无状态、跨工厂复用的“静态程序包”**：里面**只有** `manifest.json`（含 `tier`、`denylist`、`result_file`）、`rules.md`、`prompt.md` 和可选 `tools/`，**零业务数据、零 `workspace/`**；
- **运行态沙盒建在仓库外部 `/tmp/rsi_sandboxes/`**：每次调用临时建、锁 `0444` 只读输入、校验 SHA-256、回收产物后立刻销毁；
- **业务数据按工厂独立隔离在 `factories/<factory_id>/`**：未来新增第二、第三座工厂（如企业实战审计工厂、合同法务工厂），只需新建一个 `factories/<new_id>/` 放自己的 `pipeline.json` 和数据目录，**零改造直接复用 `agents/` 和 `agent_run.py`**。

### 4. 无长上下文压缩：控制面精简 + 证据面无损挂载
摒弃“长对话滚动摘要压缩”（一压缩就丢边界与精度、串味剧透）：
- **控制面（Control Plane）**：`rules.md` + `prompt.md` 严守硬字数预算（`≤ 1,200 字`），避免提示词越打补丁越烂；
- **证据面（Evidence Plane）**：Top-K 活体判例（含完整 `scope_and_exceptions`）+ 通过 `--evidence` 无损挂载的外源现行法规原文与真实 ERP Schema 文件路径，**绝不暴力截断**，同时全量经过零截断 `denylist` 扫描。

### 5. 活体判例法与三审法庭（人类专业直觉的外部编译器）
- **一审（硬代码法庭 `verifier.py`）**：毫秒级拦截公式覆写、缓存缺失、剧透词、字数超限、分值不平、旧数残留；
- **二审（判例法检索 `precedents/ledger.jsonl` + Obsidian `wiki/`）**：按阶段与标签只读召回已验证先例（由 `factory.py` 主线程独占追加 `hits.jsonl`，并发扇出零竞态），先例命中直接结案，**不断收缩高阶仲裁边界**；
- **三审（高阶终裁 / 交流口 2 批量拍板）**：仅当遇到真新边界或新旧法规冲突时，按 `root_cause_key` 同源合并进 `court_inbox/` 导出“一页纸 A/B 批量勾选单”，拍板 1 次同步解锁关联多题、写入新判例并重编 Wiki（带 `superseded_by` 推翻链应对政策变动）。

### 6. 冷启动防过拟合 + Karpathy 式白名单 Git 棘轮
- **冷启动护栏**：回归集 `< 20` 题前**冻结全局 `prompt.md` 自动变异**，细碎财税边界只沉淀为带严格适用范围的局部判例；AI 提议的新校验规则先入 `shadow_gates/` 以 WARN 观察模式跑满 10 题零误杀，经人工批准方可升格进只读 `verifier.py`；
- **白名单无损 Git 棘轮**：`ratchet checkpoint` 仅暂存受控资产白名单（绝不误扫无关本地草稿）；`ratchet revert` 默认采用无损 `git revert` 保留完整审计轨迹（不破坏性覆盖工作区）。

---

## 二、全景系统架构与状态流转图

```mermaid
flowchart TB
    subgraph PORTS["4 个标准人机交流口（全客户端通用）"]
        P1["1. 指挥口 Mission\nfactory.py loop / audit"]
        P2["2. 法庭批量拍板口 Court\n同源去重 + 一页纸 A/B 单\n冷启动 25-40% -> 稳态 ~5%"]
        P3["3. 进化驾驶舱口 Evolution\nSTATE.md / 判例 Wiki / Git 棘轮"]
        P4["4. 实战业务口 Enterprise\n真实公司传表干活 + 返工脱敏回流"]
    end

    subgraph KERNEL["OS 编排内核：factory.py（运行期只读 · 零 import driver）"]
        LOOP["声明式状态机 Loop\npipeline.json 白名单投影\n仅传 stdin_keys + 磁盘目录挂载"]
    end

    subgraph RUNTIME["容器运行时：agent_run.py + 驱动：driver.py"]
        RUN["无状态容器运行时\n全文零截断 denylist + 外部临时沙盒\nSHA-256 防篡改 + 只读查判例"]
        DRV["HAL 宿主驱动 driver.py\n仅适配期可改 · 磁盘工件优先\n语义退出码 0/2/3 + 超时转重试"]
        VER{"只读 13 项硬门禁\nverifier.py\n磁盘 OOXML 冷读"}
    end

    subgraph POOL["共享无状态子 Agent 池：agents/（零业务数据 · 全工厂复用）"]
        A1["01_planner\n选题与摩擦"]
        A2["02_cfo\nDecimal精算与切片"]
        A3["03_dept_sim\n多部门并行隔离"]
        A4["04_teacher\n洗稿/底稿/细则"]
        A5["05_blind_solver\n隔离盲测解题"]
        A6["06_adjudicator\n复盘与冲突仲裁"]
    end

    subgraph FACTORY_DATA["工厂数据域：factories/finance_bench/（与 agents/ 彻底解耦）"]
        D_ANC[("anchors/\n真实问询函/税案/年报\n摩擦算子与剧透库")]
        D_PREC[("precedents/\nledger.jsonl + hits.jsonl\n+ Obsidian Wiki")]
        D_RUNS[("runs/<run_id>/\n每步磁盘工件 + state.json")]
        D_POOL[("golden_pool/\nS/A 黄金池 + 只读 frozen_holdout/")]
    end

    subgraph TRAIN["AI 能力训练闭环（群体认知编译进单体）"]
        TR["群体协作解题 95+ -> 工具轨迹 SFT\n-> A类硬伤与判例胜败对 DPO\n-> 沙盒混合可验证奖励 GRPO/RLVR\n-> 冻结集验收 + 提示词消融减负"]
    end

    P1 --> LOOP
    LOOP -- "Unix 子进程管道\n白名单 stdin + --in-dir" --> RUN
    RUN --> DRV
    DRV -. "加载静态 rules/prompt/manifest" .-> POOL
    DRV -- "优先读 outputs/<result_file>\n返回退出码 0/2/3" --> RUN
    RUN -- "回收产物 & 销毁临时沙盒" --> D_RUNS
    RUN -- "stdout JSON + precedent_ids" --> LOOP
    LOOP -- "单线程独占追加命中日志" --> D_PREC
    LOOP -- "gate_13 校验" --> VER
    VER -- "exit 2 打回返修" --> LOOP
    VER -- "exit 0 放行盲测" --> LOOP
    LOOP -- "exit 3 挂起同源合并" --> P2
    P2 -- "拍板写入新判例 & 重编 Wiki" --> D_PREC
    LOOP -- "60-75分 且 A类>=75%\n四维体检通过" --> D_POOL
    D_ANC -. "无损 --evidence 挂载" .-> RUN
    D_PREC -. "只读 Top-K 召回" .-> RUN
    D_POOL --> TR
    TR -- "新一代单体 M_t+1 放回群体\n暴露新盲区反馈选题" --> P1
    TR --> P3
    TR -- "达标发布" --> P4
    P4 -. "真实企业返工单脱敏" .-> D_ANC
```

---

## 三、完整目录结构说明

```text
./ (Swarm-RSI 仓库根目录，全相对路径可移植)
├── AGENTS.md                        ← 跨客户端总控规范（Antigravity / DSH / Claude Code 0 秒接管）
├── ARCHITECTURE.md                  ← 本文件（整体架构、设计理念与接缝保障说明）
├── STATE.md                         ← 自动刷新的实时监控面板（阶段/题池/判例/法庭/Git棘轮）
│
├── factory.py                       ← 【OS 内核 · 只读】多工厂状态机 Loop + 判例/法庭/白名单 Git 棘轮
├── agent_run.py                     ← 【容器运行时 · 只读】无状态 Agent Unix 过滤器 + 全文防火墙 + 外部临时沙盒
├── verifier.py                      ← 【只读标尺 · 只读】13 项确定性 OOXML 硬门禁 + Decimal 杠杆封顶算分器
├── driver.py                        ← 【HAL 驱动 · 适配期可改】唯一宿主调用适配层（--selftest 冒烟自检）
│
├── agents/                          ← 【共享无状态子 Agent 池 · 零业务数据！】
│   ├── 01_planner/                  ← manifest.json (tier/result_file/denylist) + rules.md + prompt.md + tools/
│   ├── 02_cfo/
│   ├── 03_dept_sim/                 ← isolated=true，按部门并行拉起独立临时沙盒
│   ├── 04_teacher/
│   ├── 05_blind_solver/             ← isolated=true，inject_precedents=false，物理仅见公开输入
│   └── 06_adjudicator/
│
└── factories/                       ← 【可横向扩展的多工厂数据域】
    └── finance_bench/               ← 财税审计 L3 难题生产与 AI 训练工厂
        ├── pipeline.json            ← 声明式状态机拓扑（白名单 stdin_keys + mount_from_states + 条件路由）
        ├── precedents/              ← ledger.jsonl（16 条种子判例）+ hits.jsonl（单线程追加）+ wiki/（Obsidian）
        ├── anchors/                 ← taxonomy.json / friction_operators.json / spoiler_patterns.json / raw / compiled
        ├── court_inbox/             ← 待拍板案卷（含真实 Q13 案卷 COURT-2026-0001）
        ├── shadow_gates/            ← 新校验脚本 WARN 观察区（满 10 题零误杀再升格）
        ├── golden_pool/             ← 成品黄金题池（含 13/13 实测通过的 DS_Q01 + 只读 frozen_holdout/）
        └── runs/                    ← 每次 Loop 的磁盘工件与断点续跑 state.json（已入 .gitignore）
```

---

## 四、接缝级工程安全保障（`v0.3.2` 堵死的 5 个关键隐患）

1. **消灭全局 `payload` 滚雪球，实现白名单投影 + 磁盘工件闭环**：`factory.py` 不再把上游输出合并传给全链；每个节点严格按 `pipeline.json` 的 `stdin_keys` 与 `mount_from_states` 取数——`05_blind_solver` 仅收到 `["industry", "run_id"]` 和 `04_teacher/题目输入资料/`，物理杜绝上游账套/答案泄漏。
2. **全文零截断防火墙 + OS 隔离钩子**：`agent_run.py` 取消一切截断上限，对 `stdin`、挂载的文本输入与证据文件做 100% 全文 `denylist` 扫描；`driver.py` 预留 `RSI_OS_SANDBOX=seatbelt`（macOS `sandbox-exec`）及生产 Docker 挂载接口，将“防偷看”下沉至操作系统层。
3. **磁盘工件优先协议 + 语义退出码翻译 + 超时兜底**：`driver.py` 优先读取 `workdir/outputs/<result_file>` 结构化 JSON（不依赖易脏的 CLI `stdout`），统一将 `verdict/contradiction_flag/escalate_court` 翻译为 `0/2/3` 语义退出码，并捕获 `TimeoutExpired` 转为可重试的退出码 `2`。
4. **子 Agent 严格只读，内核独占写命中日志**：`agent_run.py` 对 `precedents/ledger.jsonl` 绝对只读，彻底消除并发扇出写覆盖竞态；命中统计由单线程 `factory.py` 追加至 `precedents/hits.jsonl`。
5. **白名单 Git 棘轮 + 无损回滚**：`ratchet checkpoint` 仅暂存受控资产白名单（不误扫本地无关改动）；`ratchet revert` 默认执行无损 `git revert`（仅显式 `--hard` 才执行 `reset --hard`）。

---

## 五、快速操作手册（适配新宿主 & 日常使用）

### 1. 迁移到任意新宿主启动器（3 步原地复活）
```bash
# Step 1：新宿主读 AGENTS.md，与用户确认后仅改写 driver.py::call_agent()
# Step 2：运行驱动契约与语义退出码冒烟自检
python3 driver.py --selftest
# Step 3：用户确认后用 Git 棘轮锁定驱动（进入运行期只读保护）
python3 factory.py ratchet checkpoint --allow-protected -m "adapt driver for <host>"
```

### 2. 日常运行与治理命令
```bash
python3 factory.py status                                          # 刷新监控面板 STATE.md
python3 verifier.py factories/finance_bench/golden_pool/DS_Q01     # 13 项只读硬门禁体检
python3 factory.py loop --run-id demo_01 --backend mock \
  --seed-json '{"industry":"制造业","domain":"税务/研发费用"}'      # 跑通完整状态机 Loop（实跑切 --backend dsh）
python3 factory.py court batch-sheet                               # 导出法庭一页纸 A/B 批量拍板单
python3 factory.py precedent compile-wiki                          # 重编 Obsidian 判例 Wiki
python3 factory.py precedent lint                                  # 判例健康度与冷启动防过拟合门槛检查
python3 factory.py ratchet log -n 10                               # 查看 Git 棘轮演进史
```
