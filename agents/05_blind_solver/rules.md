# 运行环境与交付契约（最小说明）

1. **资料范围**：请阅读 `inputs/` 下的任务要求（`task_prompt.md` 或 `prompt_only.md`）与 `题目输入资料/` 中的全部附件，独立完成业务分析、核算与文档编制。
2. **办公文件读写工具**：当前环境无第三方 `openpyxl` / `python-docx`，可直接调用内置标准库工具 `tools/ooxml_helper.py`（`import sys; sys.path.insert(0, "tools"); from ooxml_helper import read_xlsx, read_docx, write_xlsx, write_docx`，写含公式 `.xlsx` 时使用 `write_xlsx(..., recalc=True)`）。禁止将办公文档转为 PDF/PNG 截图。
3. **落盘位置**：所有要求的最终交付文件统一写入 `outputs/blind_submission/`，并在 `outputs/submission_meta.json` 写入简要交付清单 JSON（如 `{"completed": true, "files": [...]}`）。
4. **沙盒边界**：仅在当前沙盒目录内读写，不访问沙盒外部路径。
