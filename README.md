# kindle-macroquant

MacroQuant Intelligence：每日宏观与市场结构看板，显示在越狱 Kindle（8 代，600×800 墨水屏）上。

- `PROMPT.md` / `GEMINI.md`：每次定时生成时遵循的调研与发布规则
- `data/dashboard.json`：当期内容（五个模块）
- `render/render.py`：JSON → HTML → Playwright 或原生 Chromium (CDP) 截图 → 16 级灰度 PNG（已旋转 180° 适配倒置摆放），自动缩放到单屏
- `out/dashboard.png`、`out/meta.txt`：Kindle 拉取的成品；meta 里写着下次拉取时间（UTC epoch）
- `kindle/`：Kindle 端脚本
  - `mq.sh` → `/mnt/us/macroquant/mq.sh`
  - `MacroQuant_Test.sh`、`MacroQuant_Start.sh` → `/mnt/us/documents/`（在书库里点开运行）

发布时间（伦敦）：每日 06:06 AM 全量、每日 21:36 PM 全量（含周末地缘政治与宏观热点复盘）；工作日 08:36–20:36 及 22:36 每小时 LIVE 增量。每次发布同时写入 data/history（SQLite）。
Kindle 在每次发布后约 25 分钟唤醒拉图；电池模式下其余时间深度休眠。退出：长按电源键 20–40 秒重启。

## Gemini 架构（`main` 分支生产运行）
- **架构（Gemini 定时任务 + GitHub MCP + Actions 仅渲染）**：
  - Gemini 定时任务负责联网调研（含日历外突发地缘/宏观热点补充进 `review`）、在沙箱运行 `python3 render/render.py --no-history`（使用内置 Chromium CDP 预检排版与 `scale >= 0.90`），再通过 GitHub MCP 仅提交 `data/dashboard.json`。
  - `.github/workflows/render-on-json.yml` 监听 `data/dashboard.json` 变更，自动渲染 `out/dashboard.png`、`out/meta.txt` 并重建 `data/history/macroquant.db`，再推送回对应分支（无需 `GEMINI_API_KEY`）。
- **排期同步**：`render/render.py` 已同步为每日 AM `06:06` + PM `21:36`、工作日 LIVE 每小时（`08:36–20:36` + `22:36`）、`FETCH_LAG_MIN = 25`。
