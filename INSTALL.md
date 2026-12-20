# Dot 安装与使用（Windows）

适用于 boss-submit 2.5.14。执行 AI 负责阅读岗位和调度。Python 维护本地台账，通过 Chrome 的 Kimi WebBridge 与 BOSS 直聘交互。以下命令从 Dot 在已连接电脑上使用的技能目录运行。使用系统 Python 3.9 或以上版本，可将 `py -3` 换成对应解释器。

## 安装

升级前等当前写操作、工单和发送结束；保留原任务目录和配置。升级本身不恢复投递、不改回执，也不证明站方限制已解除。

1. 将 Windows 11 电脑连接到 Dot，确认 Dot 能调用同一台电脑上的 Python 3.9 或以上版本。技能运行只需要标准库。
2. 下载并解压完整仓库。在含 `SKILL.md` 和 `install.ps1` 的目录打开 PowerShell，运行 `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1`。该执行策略仅适用于本次子进程。
3. 首次安装的默认目录是 `%USERPROFILE%\.boss-submit\dot\runner`。检测到唯一既有 Dot 安装时，安装器使用原位置。存在多个位置时，指定要升级的一份。在安装器输出的目录找到 `SKILL.md`，将该目录作为 Dot 的本地技能入口。已有指定安装位置时使用 `-Destination "原有技能目录"` 原位升级。

升级已有安装时，先等待当前步骤结束，再从新解压的包执行同一命令。本机定制的 `plan.json` 继续原样使用。安装器按清单更新，并通过安装回执识别本地修改。如果提示受管文件有改动，先对照新旧文件处理冲突。画像、台账和断点使用[数据目录](#配置与数据)。

## 连接 Chrome 并首次读岗

在求职使用的 Chrome 配置文件中登录 BOSS 直聘，启用 Kimi 浏览器扩展，按官方 Windows「搭配 Local Agent」说明连接本机服务。已有连接可继续使用。技能通过扩展普通接口操作。底层浏览器操作由扩展管理。[Chrome 应用商店](https://chromewebstore.google.com/detail/kimi/fldmhceldgbpfpkbgopacenieobmligc) · [Kimi 配置指南](https://www.kimi.com/help/kimi-browser-extension/kimi-browser-extension-introduction)

```powershell
# 在安装器输出的 Dot 技能目录中执行
py -3 .\scripts\serial_loop.py --step setup
py -3 .\scripts\serial_loop.py --step doctor
py -3 .\scripts\serial_loop.py --step probe-read
```

`setup` 将[模板](user_profile.example.json)复制为本机画像。核对其中会生效的方向、`search_keywords`、`min_salary_k`（千元/月）、`daily_target`、偏好开关及排除项，用自己的要求填写。可在 `role_summary`、`experience` 和 `domain_description` 补充职能边界和经历。`doctor` 检查环境及已加载的配置，`probe-read` 只读一条完整 JD。要验证关键词页，给 `probe-read` 加 `--keyword "本轮搜索词"`。

额外可接受的实际工作地写入 `location_allow`。兼职条件由本轮画像的 `part_time_policy` 提供，可设置 `require_core`、`min_company_years`、`require_background`、`min_employees`。

限定岗位实际工作城市时填 `location_mode: "target_city"` 和 `target_city`。要同时限定搜索城市，再填 BOSS 城市选择器对应的九位 `city_code`。地点不限时使用 `location_mode: "any"`，也可仅给当轮命令传 `--location-mode any`。求职意向的城市描述界面设置。岗位所在地根据卡片地址及 JD 中的实际要求核对。

## 在 Dot 中连接 Chrome

使用 Dot 已连通的 Kimi WebBridge 回环端点。在技能目录运行 `python3 scripts/serial_loop.py --step doctor`。如端口不同，将 `KIMI_WEBBRIDGE_URL` 设置为 Dot 内可达的 `http://127.0.0.1:端口`。

诊断结果 `bridge.chrome_identity` 为 `webbridge_page` 时，程序已通过扩展读取实际浏览器的 Google Chrome 品牌。它优先借用已开的 BOSS 职位页，只读取浏览器标记。如当前没有可核实的页面，可在连接扩展的 Chrome 打开一个 HTTPS 职位页后重试。`windows_peer` 表示使用了本机 Windows 的 Chrome 连接证据。程序分别核对登录账号、目标页、搜索条件、岗位 ID 和详情，工作地条件按本轮画像执行。

## 配置与数据

显式 `--work-dir` 优先，其次为环境变量 `BOSS_WORK_DIR` 或 `BOSS_SUBMIT_DATA_DIR`。在能识别旧画像或旧台账的工作目录运行时可直接复用该目录。其余情况使用 `~\.boss-submit`。需要切换数据位置时，给本轮协调入口传入 `--work-dir`，或在 Dot 调用脚本的环境中设置 `BOSS_WORK_DIR`。

```powershell
$env:BOSS_WORK_DIR = Join-Path $env:LOCALAPPDATA 'boss-submit\data'
```

同一份历史台账可以配合不同轮次的画像。从首次诊断起，可用 `--profile` 指定本轮画像，也可设置 `BOSS_SUBMIT_PROFILE`。`--profile` 优先于环境变量。若两者均未指定，从批次目录或它的子目录运行时，技能会在台账目录范围内寻找最近的 `profile.json`。进入另一个含画像的批次目录会选用新批次的文件。在同一批次继续时，技能可以沿用该轮已绑定的画像。以下例子假定本轮文件是 `round\profile.json`，两条命令均用于诊断环境和配置。

```powershell
$records = Join-Path $env:USERPROFILE '.boss-submit'
$roundProfile = Join-Path $records 'round\profile.json'
py -3 .\scripts\serial_loop.py --step doctor --work-dir $records --profile $roundProfile --location-mode any
py -3 .\scripts\env_check.py --work-dir $records --profile $roundProfile --location-mode any
```

`--location-mode any` 只覆盖本轮生效的工作地条件。用 `--work-dir` 继续指定既有台账目录，`--profile` 单独选择画像。活动断点可以恢复其绑定的画像，显式指定的文件读不到时命令返回错误。串行和浏览器命令在顶层 `profile_binding` 中给出 `data_dir`、所选文件 `profile_path` 和选择依据 `profile_source`。成功读取时 `profile_loaded` 为真，`profile_sha256` 标识文件原文，`profile_hash` 标识实际使用的规范化配置，`location_mode` 和 `location_mode_source` 给出生效的工作地范围及其来源。遇到启动或恢复问题时，请对照此次返回值和 `run.jsonl` 中的配置读取记录。早期版本的停机时间和报错文字无法证明当时读过哪份文件。

| 文件 | 内容 |
| --- | --- |
| `user_profile.json` | 默认画像。每轮可通过 `--profile` 指向其他文件。随包的 `user_profile.example.json` 是初始模板。 |
| `serial_progress.json` | 运行断点、会话、画像绑定、待核对操作与停止原因。 |
| `standalone_profile_binding.json`、`batch_delivery_stop.json` | 独立工具的画像绑定和需要复核的停机记录。 |
| `page_state.json`、`batch_state.json`、`page_window.json`、`jd_to_read.json` | 关键词、批次、卡片索引及本批队列。 |
| `surface_cache.json`、`current_jd.json`、`decision.json` | 表层岗位缓存、当前详情与当前判定。 |
| `job_records.sqlite3` | 岗位与操作编号索引、每次判定、证据和回执。跨会话查重以此为准。 |
| `run.jsonl`、`rule_audit.jsonl`、`decision_audit.jsonl` | 运行事件、旧批次规则统计与逐岗决策证据。 |
| `delivery_unified.json`、`投递汇总.html` | 按岗位 ID 汇总的同源统计、明细和可离线打开的中文网页。 |
| `stream_progress.json` | 从同一次统计快照导出的兼容视图，成功和失败列表沿用原版的 `delivered`、`failed` 字段。跳过、排除及待确认结果各列一组。 |

迁移时先结束当前步骤，再将整个数据目录复制到新位置并让 Dot 指向该目录。只迁移 HTML 或单个进度文件会丢失去重与恢复所需的信息。更换 `BOSS_WORK_DIR` 会切换正在使用的历史记录。画像目标使用工作目录内累计去重成功数。北京时间的自然日用于今日统计和平台限额。报告分别展示今日、当前会话与跨会话累计数。设有多个方向时，报告还会列出各方向当天已搜、完整搜毕和仍需补足的关键词数量，以及这些搜索带来的成功投递数。

完整决策与本轮规则见[计划和审核](references/round-plan.md)。任务运行中改变条件、核账、查进度或重建 HTML，见[任务操作](references/operations.md)。公开上游的来源与署名见[第三方声明](THIRD_PARTY_NOTICES.md)。

主 Agent 使用 `deliver-reviewed` 时，每岗送达回执和断点立即保存。运行 `status` 可刷新全量 HTML 和 JSON 报告；停机、达标及结束时也会生成报告。
