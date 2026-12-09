# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 准备度复查

`run-caption-readiness-review` 按场馆和左闭右开固件窗批量复查字幕屏（1–48 块），
在单个本地事务内逐屏实查当前已发布版次，5 秒以内返回。请求字段：

| 字段 | 含义 |
| --- | --- |
| `shelf`、`batch` | 资料架标识与批次标识；同批次重跑不新增记录 |
| `actor`、`channel` | 复查操作员与交付渠道，沿用受众资料鉴权 |
| `venue`、`control`、`stage` | 场馆、控件（touch/remote/wheel）与操作阶段 |
| `locale`、`languages` | 首选语言与 1–4 个备用语言，二者不可重复 |
| `window` | 固件窗 `[start, until)`，取值 0–200，左闭右开 |
| `screens` | 1–48 个屏标识，逐屏实查且不可重复 |
| `words` | 检索词，可为空字符串，最长 160 字符 |

响应回读 `screen_total`、`readable_screens`、`switchable_screens`、`readable_ratio`
（四位小数）、`readable_percent`（两位小数）、按步骤汇总的 `gap_steps` 与
`conflict_steps`，以及逐屏 `screens` 结果（`ready`/`switchable`/`incomplete`/
`conflict`/`unavailable`、缺口步骤、冲突步骤和 `switch_locale`）。`policy` 块写明
选定口径 `preferred_locale_only`、备选口径 `alternative_language_complete` 及其代价。
一屏在一批中只有一种结果；整屏只按一套完整步骤计一次，不跨来源拼补。

同批次同输入重跑返回原报告且 `replayed` 为 true，不新增记录；同批次不同输入返回
409 `review_batch_conflict` 并保留旧报告。执行失败整体回滚，不留存批次。
`read-caption-readiness-review` 接收 `shelf` 与 `batch` 读回留存报告，未知批次
返回 404 `review_unknown`。两个动作都属于易变读取，不使用 Idempotency-Key。
