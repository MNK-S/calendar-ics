# Eventernote → ICS

把 [Eventernote](https://www.eventernote.com) 上关注的声优、偶像、团体的活动日程，生成一条可订阅的 iCalendar（`.ics`）订阅源。

配合 Android 的 [ICSx⁵](https://icsx5.bitfire.at/)，事件会写入系统日历数据库，系统日历、桌面小部件和提醒都能直接用，不需要额外的日历 App。

## 特性

- 零第三方依赖，仅用 Python 3.10+ 标准库即可运行
- 从 Eventernote 艺人页抓取最近 7 天及未来的活动场次，按活动 ID 去重
- 支持同时订阅多个艺人/团体，同一活动只出现一次
- 出演者按团体分组显示，角色名与声优名可以对应，支持总团/子团层级去重
- 日本场次按 `Asia/Tokyo` 写入（附带 `VTIMEZONE`），海外场次自动换算为标准 UTC（`Z`）写入，无夏令时与客户端兼容风险
- 自动抓取活动页的官方链接（官网优先，X/Twitter 兜底），支持失败不缓存、空结果定期复查和过期自动清理
- 单个艺人抓取失败时自动回退到该艺人上次快照，不影响其余目标更新
- `DTSTAMP` 按事件稳定保留，无实质变更不产生无意义的 Git 提交
- GitHub Actions 每天定时更新两次，修改配置文件后也会自动触发更新

## 工作原理

```
targets.json（订阅名单）
  → Eventernote 艺人页（失败时回退 actors_cache.json 快照）
  → 解析：日期 / 开场·开演·终演（支持 24:00+）/ 会场 / 出演者
  → 按活动 ID 去重 → 海外会场时区 → 官方链接（官网优先，X/Twitter 兜底）
  → feed.ics（仅在有实质变化时覆盖）
  → GitHub Actions 每天 2 次 + 配置改动自动提交并清 jsDelivr 缓存
  → 日历客户端订阅 feed.ics 的 URL
```

## 快速开始

1. 新建一个 **public** 仓库，把本项目文件按原路径上传
2. 编辑 `targets.json`，填入要订阅的艺人和 ID
3. 仓库 **Settings → Actions → General → Workflow permissions** 选 **Read and write permissions**
4. 推送 `targets.json`（或手动 **Actions → update-feed → Run workflow**），等 1–2 分钟
5. 订阅 `https://cdn.jsdelivr.net/gh/<用户名>/<仓库>@main/feed.ics`

## 配置

### `targets.json`

订阅名单，一个对象一个目标：

```json
[
  {"name": "示例艺人", "id": "12345"},
  {"name": "示例团体", "id": "67890"}
]
```

`id` 是 Eventernote 艺人页 URL 的最后一段：

```
https://www.eventernote.com/actors/示例艺人/12345
                                      └── 12345
```

### `groups.json`

团体 → 成员/角色对照表，以及作品总团与子团的层级关系：

```json
{
  "overall_subunits": {
    "作品总团": ["子团A", "子团B"]
  },
  "groups": {
    "示例团体": [
      ["声优A", "角色A"],
      ["声优B"]
    ]
  }
}
```

- 只有活动出演者里出现的成员才会写进括号
- 角色名和声优名都参与匹配，忽略空格差异
- 两者同时出现时显示 `角色/声优`
- 同一人属于多个团体时，每个团体都会完整列出
- 当 `overall_subunits` 中的总团与**它自身名下的子团**同时出现时，只写子团（拼盘场中与其他无关作品的团体同场时不会误隐藏）；没被子团覆盖到的人仍按个人列在最后一行
- 角色换过声优时只保留最新一任；表里是旧 CV 就不会匹配到新演出
- 不在表里的团体不展开括号，和纯个人一起放在最后一行
- 键名要和 Eventernote 艺人页的显示名**逐字一致**（含 `＊` `！` `μ’s` 这类全角/特殊字符），差一个字符就不会触发分组

### `timezones.json`

海外会场 → IANA 时区对照表，匹配优先级：`venues`（会场 ID）→ 会场地址/名称（`cities` → `us_states` → `countries`）→ 活动标题兜底（`cities` → `countries`）。

```json
{
  "venues": {"1234": "America/Los_Angeles"},
  "cities": {"Seoul": "Asia/Seoul", "ソウル": "Asia/Seoul", "서울": "Asia/Seoul"},
  "us_states": {"CA": "America/Los_Angeles"},
  "countries": {"Republic of Korea": "Asia/Seoul", "韓国": "Asia/Seoul"}
}
```

日本会场自动按 `Asia/Tokyo` 处理，不需要配置。海外会场第一次遇到时会抓会场页取地址，识别不出会按 JST 写入并在描述里标注“时区未识别”。

## 订阅

订阅地址二选一：

| 方式 | 地址 | 说明 |
|---|---|---|
| jsDelivr | `https://cdn.jsdelivr.net/gh/<用户名>/<仓库>@main/feed.ics` | 国内一般可访问，有新提交时会自动清缓存 |
| GitHub Pages | `https://<用户名>.github.io/<仓库>/feed.ics` | 更新更快，需要开启 Pages，国内访问不一定稳 |

在 ICSx⁵ 中添加订阅：

1. 点 `+`，粘贴上面的 URL
2. 设置名称、颜色和同步间隔（建议 1–4 小时）
3. 保存后，在系统日历的「要显示的日历」里勾选它

> 如果之前用 Eventernote 自带的日历同步，记得删掉旧订阅，避免同一活动出现两次。

## 输出格式

- **日本场次**：`开演 J20:00（B19:00）`，按 `Asia/Tokyo` 写入，手机在北京自动显示北京时间
- **海外场次**：`开演 当地20:00`，不写北京时间，事件时间自动换算为 UTC（`Z`）写入
- **时间顺序**：开场 → 开演 → 终演；事件块从开演开始，支持 `24:00`+ 深夜时间与跨午夜终演
- **保留窗口**：默认保留过去 7 天及所有未来场次（可通过 `--keep-days` 调整）
- **没有开演时间**：全天事件，备注“时间未定”
- **没有场地**：`LOCATION` 留空
- **出演者**：分团换行，团内用 `、`，纯个人放最后一行，不截断
- **链接**：正文与第一条链接之间空两行，链接之间空一行，官方链接在上（官网优先，X/Twitter 兜底，最多 2 条）
- **提醒**：不写入 `VALARM`，由日历客户端自行设置

## 本地运行与测试

需要 Python 3.10+，无需安装任何第三方依赖：

```bash
python eventernote_ics.py                 # 完整抓取并生成 feed.ics
python eventernote_ics.py --no-details    # 跳过官方链接抓取
python eventernote_ics.py --keep-days 7   # 调整过去活动保留天数
python eventernote_ics.py --validate-only # 仅校验 JSON 配置文件
python make_sample.py                     # 生成 sample.ics 预览格式
python -m unittest discover -s tests -v   # 运行离线单元测试
```

## 目录结构

```
.
├── eventernote_ics.py             # 主程序（零第三方依赖）
├── targets.json                   # 订阅名单
├── groups.json                    # 团体成员与总团/子团对照表
├── timezones.json                 # 海外时区对照表
├── make_sample.py                 # 生成格式样例
├── tests/
│   └── test_eventernote_ics.py    # 离线单元测试
├── .github/workflows/
│   ├── update.yml                 # 定时（每日 2 次）与配置变动自动更新
│   └── ci.yml                     # 配置校验与单元测试 CI
├── feed.ics                       # 生成物
├── actors_cache.json              # 按艺人快照缓存（单目标失败兜底）
├── links_cache.json               # 官方链接缓存（空结果 3 天复查，过期清理）
└── places_cache.json              # 会场地址缓存
```

## 常见问题

| 症状 | 排查 |
|---|---|
| Actions 失败 | 看运行日志；确认 Workflow permissions 是 Read and write，或配置 JSON 校验未通过 |
| 订阅 404 | 仓库是否 public；第一次 workflow 是否跑完 |
| 同一活动出现两次 | 是否还留着 Eventernote 自带的订阅 |
| 更新没出现 | 客户端同步间隔；先在 ICSx⁵ 里强制同步一次 |
| 时间差 1 小时 | 手机时区设置；日本和中国都没有夏令时 |
| 海外时间不对 | 描述里是否有“时区未识别”，有就补 `timezones.json` |
| 某个艺人 0 场 | 检查 `targets.json` 里的 ID 是否正确 |

## 已知限制

- 数据来自 Eventernote，由网友众包维护，可能漏、错、重复；重要场次以官方页面为准
- 订阅是只读的，事件不能在日历里修改
- 已有官方链接的活动页若后来更换链接不会自动覆盖（空链接会按 3 天 TTL 自动复查）；需要强制刷新可删掉 `links_cache.json` 中对应条目
- GitHub Actions 定时任务可能延迟几分钟到几十分钟
- 请控制请求频率，个人订阅量级即可
