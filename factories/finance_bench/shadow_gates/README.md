# Shadow Gates（新门禁影子观察区）

> 防过拟合红线：凡由 Meta-Optimizer 或 Agent 自动提议的新 Python 校验规则，**严禁直接合入只读 `verifiers/` 充当阻断门禁**。

## 升格标准（Shadow WARN → Hard Gate）
1. 新脚本先落盘本目录，仅输出 `WARN` 告警、不阻断流水线；
2. 必须在历史题库与新产出至少 **10 道跨行业题目** 上完成回放验证；
3. 经人工确认 **误杀率（False Positive）= 0** 后，方可由人工批准迁入 `verifiers/` 升级为硬门禁。
