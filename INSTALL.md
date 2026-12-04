# boss-submit 在 Windows 11 上的安装与使用

本文适用于 boss-submit 1.7.0。WorkBuddy 负责读 JD、判断岗位和调度每一步。Python 管理本地记录，并把浏览器操作交给 Chrome 中现有的 Kimi WebBridge。需要 Python 3.9 或更高版本，运行依赖均在 Python 标准库内。

## 安装

1. 解压完整压缩包，进入含有 `SKILL.md` 和 `install.ps1` 的目录。
2. 在该目录打开 PowerShell，运行下面的命令。安装位置是当前 Windows 用户的 `~\.workbuddy\skills\boss-submit`。

   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
   ```

3. 打开一个新的 WorkBuddy 对话，输入「使用 boss-submit，帮我建立求职画像」。若 WorkBuddy 尚未发现技能，重新启动 WorkBuddy 后再打开新对话。已同时安装原版的用户可直接在对话中指定 `boss-submit`。

这条命令中的执行策略仅适用于该 PowerShell 子进程。安装器只处理随包列出的技能文件。更新时先结束正在运行的步骤，再从新解压的目录运行同一条命令。遇到改过的本地程序或规则文件，安装器会在复制前指出冲突文件并停止。请对照新旧文件合并改动，将两处的该文件同步为自己确认的版本，再运行安装器。遇到同名且没有本安装器记录的目录会保留现场。

## 首次使用

在 Google Chrome 中打开求职时使用的浏览器配置文件，登录 BOSS 直聘。在同一配置文件启用 Kimi WebBridge 并连接本机服务。首次安装请使用官方 Chrome 扩展和 Kimi 指南中的 Windows「搭配 Local Agent」步骤。已有服务可以沿用。Skill 只调用普通 WebBridge 接口，扩展在内部执行所需的 CDP 操作。[Chrome 应用商店](https://chromewebstore.google.com/detail/kimi/fldmhceldgbpfpkbgopacenieobmligc) · [Kimi 配置指南](https://www.kimi.com/help/kimi-browser-extension/kimi-browser-extension-introduction)

WorkBuddy 可以代为执行以下命令。手动运行时，先切换到已安装的技能目录；若电脑使用 `python` 命令，请把下面的 `py -3` 替换成相应的 Python 3.9+ 解释器。

```powershell
Set-Location (Join-Path $env:USERPROFILE '.workbuddy\skills\boss-submit')
py -3 .\scripts\serial_loop.py --step setup
py -3 .\scripts\serial_loop.py --step doctor
```

`setup` 可从模板建立个人画像，默认文件是数据目录内的 `user_profile.json`。填写搜索词列表 `search_keywords`、月薪下限 `min_salary_k`（千元/月）和累计成功目标 `daily_target`。示例中的偏好开关也会生效，尤其要核对猎头、匿名雇主、保险和兼职条件。可在 `role_summary`、`experience`、`domain_description` 中补充个人经历和职能边界，`prefer`、`avoid` 及黑名单用于具体偏好。`doctor` 用于检查环境，按返回的原因处理连接或配置问题。

要确认 Chrome 能读到真实职位，在 WorkBuddy 说「使用 boss-submit，只读核对一条岗位卡片和完整 JD」。也可在技能目录运行 `py -3 .\scripts\serial_loop.py --step probe-read`，需要关键词搜索时追加 `--keyword "搜索词"`。该步骤打开职位详情、核对岗位身份和正文，读完即结束，不发送招呼或写入投递记录、断点。遇到登录或安全验证时，在 Chrome 中处理后再运行。

不带搜索词时从推荐页开始，可以保留当前求职意向和页面筛选。按岗位实际工作城市筛选时，填 `"location_mode": "target_city"` 和 `target_city`；关键词搜索也需限定城市时，填城市选择器对应的九位 `city_code`。工作地点不限时填 `"location_mode": "any"`，保留旧城市名或编码也可以。此模式下关键词搜索不附加城市参数，岗位地址缺失、异地或驻场本身均不会淘汰岗位。旧画像未填 `location_mode` 时，依据 `target_city` 判断；空值、「不限」和「全国」均表示地点不限。

画像填好后，可在 WorkBuddy 说「使用 boss-submit，按我的画像开始今天的投递」。技能会先展示目标和方向供确认。推荐页和搜索词构成外层循环，各页面分批加载，批内依照卡片顺序逐岗处理。默认模式按岗位 ID 对齐卡片、筛查明确排除项；其余岗位由 WorkBuddy 读取详情、核对证据并写下判定。批准的岗位通过页面沟通流程尝试投递，以页面回执记录结果。

## 先读完整 JD，再筛选

向 WorkBuddy 说「使用 boss-submit，本轮先读完整 JD，再筛选」。在技能目录可用以下命令初始化本轮模式。

```powershell
py -3 scripts/serial_loop.py --step init --screening-mode full_jd_first
```

要作为长期偏好，在画像设置 `"screening_mode": "full_jd_first"`。旧画像默认 `card_first`，也可在新一轮用 `init --screening-mode card_first` 选择卡片初筛。继续已启动的任务用 `resume`。

推荐页和关键词搜索页都逐条核查本批已加载的不同岗位。卡片用于定位。WorkBuddy 读完完整正文后，以主要职责原文核对方向，按已有薪资等条件和投递优先级写下判定。身份无法核实或 JD 未读全的条目在本机单列「未完成核查」并记录原因。普通完整 JD 模式在整批核查完成后按批准项的 `priority` 从小到大投递，同级保持核查顺序。跨页分档模式在所有来源核查完毕并结束探索后统一排序。发送前再次核对岗位、账号及去重台账。此模式使用串行入口完成核查和发送，独立批投脚本会提示回到串行流程。

## 本轮页面筛选和跨页分档

把推荐页和搜索页各自需要的筛选写在本轮提示词中。启用跨页分档时，给出各档的判断依据、顺序和本轮新增确认送达目标。WorkBuddy 或 Dot 使用你指定的词，也可以根据最高档的职责要求自行拟定起始词，再生成本地 JSON。下例的尖括号内容是待替换的占位符。

```json
{
  "page_filters": {
    "recommend": [{"group": "<推荐页筛选组>", "value": "<该组选项>"}],
    "search": [{"group": "<搜索页筛选组>", "value": "<该组选项>"}]
  },
  "cross_page_priority": {
    "tiers": ["<先处理的档名>", "<随后处理的档名>"],
    "keywords": ["<最高档的起始搜索词>"],
    "include_recommendation": true
  }
}
```

- 仅需页面筛选时，提供 `page_filters`，用 `init --round-plan 文件`。可只指定一种页面；同一页面有多项要求时逐项列出。进入推荐页、切换搜索词或恢复时，技能核对标签、账号、搜索词和实际选中状态，再绑定最终网址。若筛选控件关联的查询参数需要显式声明，给该条件加 `query_key`，内容为界面实际使用的单一参数名。关键词、城市和跟踪参数由原有页面校验处理。
- 跨页执行用 `init --round-plan 文件 --additional N`，将 N 换成本轮新增确认送达目标。`tiers` 按先后列出档名，`keywords` 按预期匹配度列出起始词。新计划默认使用 `"source_strategy": "adaptive"`。有起始词时从首词搜索页开始，首个来源通过页面筛选校验后执行 `confirm`。推荐页默认作为补充，`include_recommendation: false` 表示只查搜索页。要沿用先推荐、后按固定词表搜索的流程，可在 `cross_page_priority` 设置 `"source_strategy": "fixed"`。固定模式沿用原有的页面顺序和投递时机。升级前的断点按原有流程恢复。
- 本轮确认送达数达到 N 时结束。当前档有合格岗位尚未确认送达、核查受阻或页面范围未能核实穷尽时，查看 `status` 的原因并按 `next` 处理。续跑使用同一数据目录的 `resume`。筛选和档位计划随本轮断点保存。

### 依据搜索结果调整下一页

执行 AI 逐岗读完 JD，按实际主要职责和本轮提示词判断档位、档内顺序及哪些相关词值得再搜。查看 `status` 的 `cross_page_priority.pending_keywords`，把仍要打开的词按新顺序写入本地 UTF-8 JSON 数组，例如 `["<下一搜索词>", "<保留的待搜词>"]`。随后从技能目录执行下面两步。

```powershell
py -3 scripts/serial_loop.py --step set-keywords --keywords-file .\待搜词.json
py -3 scripts/serial_loop.py --step evolve
```

`set-keywords` 整体替换尚未打开的词表。原来未打开的词若仍需搜索，应一起列出。只想保留已经打开的来源时，将数组设为 `[]`。已打开的来源、岗位 ID 和 JD 判定会保留。`evolve` 在安全切换点打开下一来源。当前页有待判断的岗位时先完成该条及所在核查窗口，稍后从原标签和绑定网址继续处理该页。每次打开或恢复来源都复核账号、标签、关键词和本轮指定的筛选。

单个搜索词查完后可继续扩词，推荐页查完后也可追加搜索。待所有计划来源都具有实际结束依据，执行 AI 确认本轮没有值得追加的词时，运行 `py -3 scripts/serial_loop.py --step seal-discovery`。封口后词表固定。此前跨来源收集的不同岗位进入统一排序，档位最高且档内顺序最靠前的候选先处理。身份不清、JD 不完整或回执待核实的情况仍按原分档规则暂停。

## 查看进度、续跑与汇报

| 目的 | WorkBuddy 指令示例 | 对应步骤 |
| --- | --- | --- |
| 开始新会话，重置当轮页面、队列与换词进度 | 使用 boss-submit 开始今天的任务 | `--step init` |
| 本轮新增确认送达 N 个岗位 | 使用 boss-submit，再投 N 个 | `--step init --additional N` |
| 查看今日、会话及累计数量 | 查看 boss-submit 进度 | `--step status` |
| 接着上一次的岗位处理 | 使用 boss-submit 从断点继续 | `--step resume` |
| 结束并生成 HTML | 结束本次 boss-submit 投递并生成汇报 | `--step finish` |

定量追加任务使用原画像，从本轮 0 个开始计数，沿用全部历史去重。送达提示、沟通按钮在本次操作后变为已沟通，或人工核实成功可计入。单独点击发送和普通弹窗保留在待核对列表。若这些发送占满剩余名额，先核对回执；核实失败后腾出名额继续。同名岗位按各自 ID 处理，无法确认身份的单条会跳过。`status`、`resume` 可查看或继续这轮任务。

上表的步骤参数均接在 `py -3 .\scripts\serial_loop.py` 后。每条命令只负责一个步骤，完整执行由 WorkBuddy 根据返回的 `next` 调度。登录验证、验证码、平台安全限制和明确的沟通限额会暂停流程并保留状态。请在原 Chrome 标签处理，看过停机原因后再让 WorkBuddy 继续。若投递过程中断，应核对原页面或沟通记录，由 `reconcile` 处理已登记的操作；待确认岗位会阻止重复联系。

从旧浏览器切换时，在 Chrome 登录原来的 BOSS 直聘账号，沿用原数据目录。先用 `status` 查看断点，再用 `resume` 继续。浏览器标签编号只对原浏览器有效，恢复任务时需要重新定位 Chrome 中的目标列表和岗位。若上次已有沟通待核对，先查看该账号的沟通记录，再用 `reconcile` 登记结果。

旧版本可能把「页面未显示画像的目标城市」记作 `account_mismatch`。继续任务时用 `resume --profile 本轮画像路径`，开始新任务时用 `init --profile 本轮画像路径`；独立采集工具可带同一画像重新运行。程序读取本轮规则后，在已核验的账号和页面上重新检查，城市条件通过即可解除原城市停机。真正的账号不符、登录验证和平台限制仍需本人处理，待确认的送达仍先核对。保留停机文件和台账供程序恢复。

### 归档失败记录与查看占用

已明确未送达的定位或连接错误在下轮仍可进入候选。成功、已沟通和职位已下线等结果继续参与去重。曾经点击沟通而送达情况不明的岗位保留待核对状态。用 `status` 查看进度和占用信息；空闲时 status 刷新统一统计；有写入步骤正在执行时读取已提交的快照。

- `py -3 .\scripts\serial_loop.py --step reset-failed` 将可重试的失败事件先归档到数据目录，再从活动记录中移除。保存归档失败时，中止清理。只有主动指定 `--include-terminal` 才一并清理终止类失败。成功记录和未核实的发送有独立保护。
- `py -3 .\scripts\run_lock.py --info` 显示持有者、步骤和开始时间。进程退出后 Windows 自动释放互斥锁。可用 `--clear` 清理残留的占用说明。
- `py -3 .\scripts\run_lock.py --clear --force` 请求当前版本的持有者在安全边界退出。已发出的沟通优先核对回执，再释放锁。命令返回 `pending` 时可用 `--info` 查看进展。旧版进程没有停止令牌时，需等待它退出。

## 独立工具

在安装目录运行以下入口，或让 WorkBuddy 调用相应脚本。各工具的 `--help` 列出完整参数。画像模板中的城市、方向和词表示例供首次填写时参考。

| 用途 | PowerShell 调用 |
| --- | --- |
| 按当前列表中的岗位 ID 读取详情并保存 | `py -3 scripts/jd_reader.py JOB_ID --output jd.json` |
| 从推荐页按指定批大小加载至穷尽，在完成每批后保存进度 | `py -3 scripts/recommend_loader.py --batch-size 50`，加 `--reset` 从头采集 |
| 按导出卡片的来源列表读取岗位详情 | `py -3 scripts/jd_reader.py JOB_ID --cards-file cards.json --output jd.json` |
| 导出当前列表卡片及薪资摘要 | `py -3 scripts/surface_cache.py --output cards.json` |
| 在本地初筛一个岗位或岗位数组 | `py -3 scripts/job_filter.py --input cards.json --profile user_profile.json --json` |
| 限定串行队列的长度 | `py -3 scripts/serial_loop.py --step build-queue --index 10` |
| 查看选词依据、下一个词或重置换词状态 | `py -3 scripts/keyword_evolver.py --action evaluate`，可换成 `next-keyword` 或 `reset` |
| 合并指定目录的旧版双台账，可重复执行 | `py -3 scripts/serial_loop.py --step import-history --source-dir .\old-data` |
| 查看统一统计、选择进度源并生成报告 | `py -3 scripts/stats_core.py`；`py -3 scripts/report_builder.py --progress stream_progress.json --output report.html` |
| 诊断规则、环境与当前职位页 | `py -3 scripts/selfcheck.py`；`py -3 scripts/env_check.py --snapshot page.json --screenshot page.png` |
| 发送已审批的岗位批次，限制本次处理数并保存进度 | `py -3 scripts/deliver_engine.py approved.json --max 3 --progress batch.json` |

最后一项会实际联系招聘方。只读核验、采集或筛选时请使用对应的读岗入口。审批时保留读岗返回的完整 `jd`，其中的 `source_url` 和 `source_tab_id` 用于重新绑定当时的列表。同一批的岗位可以来自不同列表。旧审批仅记录地址时，Chrome 中须有唯一匹配的来源页；连地址也没有时，仅能使用已绑定的串行断点或唯一打开的 BOSS 职位列表。若原标签已关闭、改了筛选条件，或有多个可能的来源，请重新读取并审批。岗位确实已离开绑定列表时仍跳过，已沟通的岗位继续参与去重。

## 在 Dot 中连接 Chrome

使用 Dot 已连通的 Kimi WebBridge 回环端点。在技能目录运行 `python3 scripts/serial_loop.py --step doctor`。如端口不同，将 `KIMI_WEBBRIDGE_URL` 设置为 Dot 内可达的 `http://127.0.0.1:端口`。在 Dot 与 WorkBuddy 中继续同一任务时，应指向同一份可访问的数据目录及画像。

诊断结果 `bridge.chrome_identity` 为 `webbridge_page` 时，程序已通过扩展读取实际浏览器的 Google Chrome 品牌。它优先借用已开的 BOSS 职位页，只读取浏览器标记。如当前没有可核实的页面，可在连接扩展的 Chrome 打开一个 HTTPS 职位页后重试。`windows_peer` 表示使用了本机 Windows 的 Chrome 连接证据。程序分别核对登录账号、目标页、搜索条件、岗位 ID 和详情，工作地条件按本轮画像执行。

## 配置与数据

显式 `--work-dir` 优先，其次为环境变量 `BOSS_WORK_DIR` 或 `BOSS_SUBMIT_DATA_DIR`。在能识别旧画像或旧台账的工作目录运行时可直接复用该目录；其余情况使用 `~\.boss-submit`。需要改位置时，在启动 WorkBuddy 前设置 `BOSS_WORK_DIR` 并重启 WorkBuddy。若只通过当前 PowerShell 调用，可设置当前进程的环境变量。

```powershell
$env:BOSS_WORK_DIR = Join-Path $env:LOCALAPPDATA 'boss-submit\data'
```

同一份历史台账可以配合不同轮次的画像。从首次诊断起，可用 `--profile` 指定本轮画像，也可设置 `BOSS_SUBMIT_PROFILE`。`--profile` 优先于环境变量。若两者均未指定，从批次目录或它的子目录运行时，技能会在台账目录范围内寻找最近的 `profile.json`。进入另一个含画像的批次目录会选用新批次的文件。在同一批次继续时，技能可以沿用该轮已绑定的画像。以下例子假定本轮文件是 `round\profile.json`，两条命令均只核对环境和配置。

```powershell
$records = Join-Path $env:USERPROFILE '.boss-submit'
$roundProfile = Join-Path $records 'round\profile.json'
py -3 .\scripts\serial_loop.py --step doctor --work-dir $records --profile $roundProfile --location-mode any
py -3 .\scripts\env_check.py --work-dir $records --profile $roundProfile --location-mode any
```

`--location-mode any` 只覆盖本轮生效的工作地条件。用 `--work-dir` 继续指定既有台账目录，`--profile` 单独选择画像。活动断点可以恢复其绑定的画像，显式指定的文件读不到时命令返回错误。串行和浏览器命令在顶层 `profile_binding` 中给出 `data_dir`、所选文件 `profile_path` 和选择依据 `profile_source`。独立初筛脚本将此信息写入标准错误，标准输出仍可用作岗位数组。成功读取时 `profile_loaded` 为真，`profile_sha256` 标识文件原文，`profile_hash` 标识实际使用的规范化配置，`location_mode` 和 `location_mode_source` 给出生效的工作地范围及其来源。遇到启动或恢复问题时，请对照此次返回值和 `run.jsonl` 中的配置读取记录。早期版本的停机时间和报错文字无法证明当时读过哪份文件。

| 文件 | 内容 |
| --- | --- |
| `user_profile.json` | 默认画像。每轮可通过 `--profile` 指向其他文件；随包的 `user_profile.example.json` 是初始模板。 |
| `serial_progress.json` | 运行断点、会话、画像绑定、待核对操作与停止原因。 |
| `standalone_profile_binding.json`、`batch_delivery_stop.json` | 独立工具的画像绑定和需要复核的停机记录。 |
| `page_state.json`、`batch_state.json`、`page_window.json`、`jd_to_read.json` | 关键词、批次、卡片索引及本批队列。 |
| `surface_cache.json`、`current_jd.json`、`decision.json` | 表层岗位缓存、当前详情与当前判定。 |
| `job_records.sqlite3` | 岗位与操作编号索引、每次判定、证据和回执。跨会话查重以此为准。 |
| `run.jsonl`、`rule_audit.jsonl`、`decision_audit.jsonl` | 运行事件、每批筛选分布和逐条证据检查的原始记录。 |
| `delivery_unified.json`、`投递汇总.html` | 按岗位 ID 汇总的同源统计、明细和可离线打开的中文网页。 |
| `stream_progress.json` | 从同一次统计快照导出的兼容视图，成功和失败列表沿用原版的 `delivered`、`failed` 字段。跳过、排除及待确认结果各列一组。 |

迁移时先结束当前步骤，再将整个数据目录复制到新位置并让 WorkBuddy 指向该目录。只迁移 HTML 或单个进度文件会丢失去重与恢复所需的信息。更换 `BOSS_WORK_DIR` 会切换正在使用的历史记录。画像目标使用工作目录内累计去重成功数。北京时间的自然日用于今日统计和平台限额。报告分别展示今日、当前会话与跨会话累计数。设有多个方向时，报告还会列出各方向当天已搜、完整搜毕和仍需补足的关键词数量，以及这些搜索带来的成功投递数。

## 规则来源与维护

本版的公开功能参考是 [boss-zhipin-assistant 的 20261126-b 发行版](https://github.com/taohuajianxian/boss-zhipin-assistant/releases/tag/20261126-b)。该版本公开的页面指令包是占位文件，云端使用的选择器、脚本和操作时序无法逐项核实。本技能在本地读取 [plan.json](plan.json) 中的网址、选择器和时序，通过 [page-ops.js](page-ops.js) 执行页面动作，按 [rules.json](rules.json) 中的词表和参数筛选岗位。网站改版时可更新这三份文件。[来源与署名](THIRD_PARTY_NOTICES.md)

薪资筛选取月薪区间的上限。日薪卡片未说明用工性质时，技能读取正文，发送前复核同一岗位的 JD。JD 首行是独立的实习岗位名，或正文明确写有本岗位的实习性质或实习补贴及金额时，按画像中的地点、职责、薪资和方向审核。可在 `black_title` 或 `t_exclude` 中填写要排除的实习职位。明确兼职或读完仍无法确认性质的岗位沿用非月薪排除及兼职审核规则。

常规累计模式中，平台回执、已沟通按钮、确认浮层或当前岗位已完成发送点击均可进入成功统计。最后一种依据仅证明发送动作。点击是否发生也无法判明时，账本将该条列为待核对。本人核实后可用 `--step reconcile --job-id 岗位ID --outcome success --reason "依据"` 更新结果。已明确失败的记录使用 `--outcome failed`。

多方向投递默认遵守累计目标。本人允许在达标后给尚未覆盖的同权方向补投时，WorkBuddy 在画像确认步骤传入 `confirm --direction-makeup`。没有匹配岗位的方向由报告列出剩余缺口。
