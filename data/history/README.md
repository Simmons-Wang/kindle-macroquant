# MacroQuant 历史库（SQLite）

- `macroquant.db`：SQLite 数据库，每次发布后由 `render/history.py build` 从快照**全量重建**（确定性，可随时重建）。
- `snapshots/YYYY/MM/<generated_utc>.json`：每次发布的完整看板 JSON，一次一个文件，是数据的原始来源；内容未变化的发布不重复保存。
- 2026-11-05 至 2026-12-05 的历史由 git 提交记录回填（`_meta.source_commit` 记录来源提交）。
- 2026-12-15 13:14 至 2026-12-16 10:37 两条流水线并行：Claude（当时的线上版本）和 Gemini（测试）。两边的快照都保留，用 `snapshots.producer` 区分。Claude 2026-12-15 22:37 那版与 Gemini 同一分钟，文件名加了 `-claude` 后缀。2026-12-16 10:37 之后只有 Gemini。

本地使用：

```bash
curl -LO https://raw.githubusercontent.com/Simmons-Wang/kindle-macroquant/main/data/history/macroquant.db
sqlite3 macroquant.db
# 或从快照重建：python3 render/history.py build
```

## 表

| 表 | 粒度 | 说明 |
|---|---|---|
| `snapshots` | 每次发布 1 行 | `generated_utc`、`generated_ldn`、`session_date`、`edition`（AM/PM/LIVE）、`regime`、`alert`、`producer`（claude / gemini） |
| `review_rows` | 每次发布 × 每条复盘 | 原样保留：`event_date`、`when_label`、`cat`、`imp`、`event`、`result`（实际 vs 共识）、`impact`（市场反应）；`date_method` = carried（沿用同一流水线上一版的日期）/ review_date / weekday（取发布当天或之前最近的该星期几） |
| `events` | 每个已发生事件 1 行 | 按 (`event_date`, `event_key`) 去重，取**最后一次发布**的版本（通常最完整），附 `first_seen_utc`、`last_seen_utc`、`n_versions` |
| `calendar_rows` | 每次发布 × 每条日历 | 原样保留：`event_date`、`time_ldn`、`time_ny`、`cat`、`imp`、`event`、`notes`（共识/前值） |
| `schedule` | 每个日程事件 1 行 | 按 (`event_date`, `event_key`) 去重，最后一次列出时的时间与备注 |
| `levels_text` | 每次发布 × RATES/FX/VOL… | 现价原文 |
| `level_points` | 数值点 | `instrument`（UST2Y、UST10Y、UST30Y、UST2S10S、UST10Y_REAL、GILT2Y、GILT10Y、BUND10Y、EURUSD、GBPUSD、USDJPY、AUDUSD、DXY、VIX、VIX3M、SKEW、MOVE、WTI、BRENT、GOLD…）、`value`、`unit`、`approx`（原文带 ~）、`as_of_label`、`source` |
| `v_level_daily` | 视图 | 每个品种每个伦敦日最后一个值 |
| `v_events_by_cat` | 视图 | 各类别事件数量 |

`cat`：CB 央行 · ECO 经济数据 · EARN 财报 · RISK 系统性/结构性。`imp = 'H'` 为高影响。

## 注意

- schema v2（2026-12-16）：新增 `snapshots.producer`；修正星期几解析：此前遇到“Tue 15–Wed 16”这类复盘标题时，会把“Wed”解析成上一周，共 263 行早了 7 天，现已全部更正。
- 事件去重按名称（小写、去标点）。同一事件在不同版本里措辞变化时可能出现近似重复，`review_rows` 保留了全部原始记录。
- `level_points.source`：`parsed` = 从现价原文保守解析（区间、百分比变动、`n/v` 一律跳过，并做合理区间检查）；`structured` = 发布时直接输出的结构化数值（`levels_data` 字段，2026-12-05 起）。
- 所有数值都是看板发布时记录的值，精度和时点以 `as_of_label` / 原文为准，不是逐笔行情。

## 示例查询

```sql
-- 最近 20 个已发生事件
SELECT event_date, when_label, cat, event, result, impact
FROM events ORDER BY event_date DESC, when_label DESC LIMIT 20;

-- 所有 CPI 公布：实际 vs 共识 与市场反应
SELECT event_date, event, result, impact FROM events
WHERE event LIKE '%CPI%' ORDER BY event_date;

-- 高影响央行事件
SELECT event_date, event, result, impact FROM events WHERE cat = 'CB' AND imp = 'H';

-- 美债 10 年期日度序列（每日最后一次记录）
SELECT day_ldn, last_value FROM v_level_daily WHERE instrument = 'UST10Y' ORDER BY day_ldn;

-- 某天 VIX 的盘中记录
SELECT lp.generated_utc, lp.value, lp.as_of_label
FROM level_points lp WHERE instrument = 'VIX' AND generated_utc LIKE '2026-11-20%' ORDER BY 1;

-- 只看某条流水线（并行期两边都有）
SELECT generated_utc, edition, regime FROM snapshots WHERE producer = 'gemini' ORDER BY 1;

-- 日程变动：某事件在日历上被列过几次、时间是否改过
SELECT s.generated_utc, c.time_ldn, c.time_ny, c.notes
FROM calendar_rows c JOIN snapshots s USING (snapshot_id)
WHERE c.event_key LIKE 'us cpi%' ORDER BY 1;
```
