# kindle-macroquant

MacroQuant Intelligence：每日宏观与市场结构看板，显示在越狱 Kindle（8 代，600×800 墨水屏）上。

- `PROMPT.md` / `GEMINI.md`：每次定时生成时遵循的调研与发布规则
- `data/dashboard.json`：当期内容（五个模块）
- `render/render.py`：JSON → HTML → Playwright 或原生 Chromium (CDP) 截图 → 16 级灰度 PNG，自动缩放到单屏
- `out/dashboard.png`、`out/meta.txt`：Kindle 拉取的成品；meta 里写着下次拉取时间（UTC epoch）
- `kindle/`：Kindle 端脚本
  - `mq.sh` → `/mnt/us/macroquant/mq.sh`
  - `MacroQuant_Test.sh`、`MacroQuant_Start.sh` → `/mnt/us/documents/`（在书库里点开运行）

发布时间（伦敦）：工作日 06:06 AM 全量、08:36–22:36 每两小时 LIVE 增量；周日至周四 21:36 PM 全量；周六不更新。每次发布同时写入 data/history（SQLite）。
Kindle 在每次发布后约 25 分钟唤醒拉图；电池模式下其余时间深度休眠。退出：长按电源键 20–40 秒重启。

## 迁移到 Gemini（分支 `gemini`）
- **架构（Gemini 定时任务 + GitHub MCP + Actions 仅渲染）**：
  - Gemini 定时任务负责联网调研、在沙箱运行 `python3 render/render.py --no-history`（使用内置 Chromium CDP 预检排版与 `scale >= 0.90`），再通过 GitHub MCP 仅提交 `data/dashboard.json`。
  - `.github/workflows/render-on-json.yml` 监听 `data/dashboard.json` 变更，自动渲染 `out/dashboard.png`、`out/meta.txt` 并重建 `data/history/macroquant.db`，再推送回对应分支（无需 `GEMINI_API_KEY`）。
- **排期同步**：`render/render.py` 已更新为 LIVE 每两小时（`08:36–22:36`）、`FETCH_LAG_MIN = 25`。
- **灰度与切换**：先在 `gemini` 分支测试定时任务与自动渲染闭环；确认无误后将 `gemini` 合并至 `main`，把定时任务目标分支切到 `main`，再停用 Claude 定时任务。
