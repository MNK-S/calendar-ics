# HANDOFF — 项目维护与交接说明

> 目的：后续需要增减订阅目标、补团体或时区规则时，新对话读完本文件即可直接按约定修改仓库，无需翻旧聊天记录。

## 一句话现状

本项目是一个零第三方依赖的 Python 脚本 + GitHub Actions 仓库：每天定时两次（以及配置修改推送时）抓取 Eventernote 艺人页，生成 `feed.ics`，供 ICSx⁵ 订阅进 Android 系统日历。**活动不写死**，每次运行重新抓取。

## 日常增改方式

直接修改仓库中的配置文件并提交到 `main`（或提 PR），GitHub Actions 会自动：
1. `ci.yml`：校验 `targets.json` / `groups.json` / `timezones.json` 并运行 `tests/` 单元测试；
2. `update.yml`：监听到配置或主脚本变更后自动抓取并更新 `feed.ics`（以及清 jsDelivr 缓存）。

### 增删订阅目标（`targets.json`）

格式：`[{"name": "艺人名", "id": "纯数字ID"}]`

- `id` 取自 Eventernote 艺人页 URL：`https://www.eventernote.com/actors/<名称>/<id>`
- 修改后提交推送即可，约 1–2 分钟后 `feed.ics` 自动更新，订阅链接不变。

## 数据流

```
targets.json（订阅名单）
  → https://www.eventernote.com/actors/<id>/events（按日期倒序，20 条/页）
  → 保留最近 7 天及未来活动（单目标失败时自动回退 actors_cache.json 快照）
  → 解析：日期 / 标题 / 会场 / 開場・開演・終演（支持 24:00+）/ 出演者
  → 按 event id 去重合并并稳定排序
  → 会场页取地址 → 时区（日本 Asia/Tokyo；海外 UTC Z）
  → 活动页取「関連リンク」→ 官方链接（官网优先、X/Twitter 兜底，最多 2 条）
  → 生成 feed.ics（保留未变事件 DTSTAMP，无实质变化跳过写入）
  → GitHub Actions 每天 08:00 & 20:00 UTC（北京时间 16:00 & 04:00）+ 配置推送自动提交
```

## 文件职责

| 文件 | 改不改 | 说明 |
|---|---|---|
| `targets.json` | **加/减订阅时改这里** | `[{"name": "...", "id": "..."}]`，`id` 必须为纯数字 |
| `groups.json` | 加团体或子团关系时改 | `{"overall_subunits": {...}, "groups": {...}}` |
| `timezones.json` | 海外会场识别不出时改 | 会场/城市/州/国家 → IANA 时区 |
| `eventernote_ics.py` | 一般不动 | 主程序（仅使用 Python 3.10+ 标准库） |
| `tests/test_eventernote_ics.py` | 改逻辑时同步补充 | 离线单元测试 |
| `.github/workflows/update.yml` | 一般不动 | 定时 + 配置推送更新 |
| `.github/workflows/ci.yml` | 一般不动 | 配置校验 + 单元测试 |
| `feed.ics` | **不要手改** | 自动生成物 |
| `actors_cache.json` / `links_cache.json` / `places_cache.json` | 一般不动 | 自动维护缓存；删条目可强制刷新 |
| `make_sample.py` | 可选 | 生成本地 `sample.ics` 预览格式（已 gitignore） |

## 加团体成员（`groups.json`）

```json
{
  "overall_subunits": {
    "作品总团名": ["子团A", "子团B"]
  },
  "groups": {
    "示例团体": [
      ["声优A", "角色A"],
      ["声优B"]
    ]
  }
}
```

规则（代码已实现，不要重写）：

- 只有**场次出演者里出现**的成员才会写进括号；没出现的不补。
- 角色名和声优名都参与匹配（忽略空格差异）。
- 角色和声优同时出现 → 显示 `角色/声优`；同团内一人多角（如双胞胎角色）若只出现声优名不重复输出。
- 同一人属于多个团 → **每个团都完整列出**，允许重复，不做全局去重。
- `overall_subunits` 中的作品总条目与**它自身对应的子团**同时出现 → **只写子团**；没被子团覆盖的人落回个人行。拼盘场出现无关作品的团体时不会误抑制总团。
- 角色换过声优 → **只保留最新一任**；旧 CV 不会匹配，出现旧 CV 的场次会当个人处理。
- 团体名出现在出演者里才展开括号；不在表里的团体和纯个人一起放最后一行。
- 键名必须和 Eventernote 艺人页显示名逐字一致（全角 `＊` `！`、`μ’s` 的 U+2019、SideM 的 `(SideM)` 后缀等）。

## 加时区（`timezones.json`）

优先级：`venues`（会场 ID）→ 会场地址与场馆名（`cities` → `us_states` → `countries`）→ 活动标题兜底（`cities` → `countries`）。

- 日本会场自动 `Asia/Tokyo`，不用填。
- 所有时区值会在启动时用 `ZoneInfo` 校验，拼错会直接报配置错误。
- 海外会场第一次遇到会抓 `/places/<id>` 取地址；抓取失败不会写入缓存；地址识别不出 → 按 JST 写，描述里标“时区未识别”。

## 不能改的格式约定

- 日本场次：`开场 J10:00（B09:00）`、`开演 J12:00（B11:00）`、`终演 …`，顺序固定 **开场 → 开演 → 终演**，以 `DTSTART;TZID=Asia/Tokyo:` 写入。
- 海外场次：`开演 当地20:00`，**不写 B**，以 UTC（`DTSTART:...Z`）写入。
- 事件块 `DTSTART` 用**开演**时间；没有开演时间 → 全天事件 + “时间未定”。
- 日历名 `推し活`；不写 `VALARM`（提醒交给 ICSx⁵ 默认设置）。
- 出演者：`出演：` 后分团换行 `・団体（a、b）`，纯个人最后一行。
- 链接：正文与第一条链接之间**空两行**，链接之间**空一行**，官方链接在 Eventernote 链接**上面**（最多 2 条，官网优先、X/Twitter 兜底）。
- `UID` 固定 `eventernote-<event id>@eventernote-ics`——**不要改**，改了会在日历里出现重复。
- 不写“来源”行。

## 缓存

- `actors_cache.json`：`actor id → 最近一次成功抓取的活动快照`。单艺人失败时自动回退；若全部艺人失败则报错退出，保护原 `feed.ics`。
- `links_cache.json`：`event id → 官方链接列表`（空结果记录 `checked_at`，超过 3 天自动复查；抓取失败不写入缓存；过期活动自动清理）。
- `places_cache.json`：`会场 id → {address, overseas}`（抓取失败不写入缓存；删条目可重抓）。

## 验证清单

- [ ] `python eventernote_ics.py --validate-only` 通过
- [ ] `python -m unittest discover -s tests -v` 全部通过
- [ ] `python make_sample.py` 生成的 `sample.ics` 格式正确，无超过 75 字节的行
- [ ] （有网环境）`python eventernote_ics.py` 无异常，`feed.ics` 中 UID 唯一、官方链接在 Eventernote 链接上面

## 不要做

- 不要把活动列表写死进代码或 JSON。
- 不要改 `UID` 格式。
- 不要加 `VALARM`。
- 不要提交 `sample.ics`、`*_preview.txt`、`search_sample.html`、`tz_report.txt` 这类调试文件。
- 不要在 CI 里设 `EVENTERNOTE_INSECURE=1`（仅用于本地调试）。
- 不要用批量并发抓取；脚本自带 0.8s 限速间隔，保持。
