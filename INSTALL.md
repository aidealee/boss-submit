# Dot 安装与使用（Windows）

适用于 boss-submit 1.12.0。执行 AI 负责阅读岗位和调度。Python 维护本地台账，通过 Chrome 的 Kimi WebBridge 与 BOSS 直聘交互。以下命令从 Dot 在已连接电脑上使用的技能目录运行。使用系统 Python 3.9 或以上版本，可将 `py -3` 换成对应解释器。

## 安装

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

限定岗位实际工作城市时填 `location_mode: "target_city"` 和 `target_city`。要同时限定搜索城市，再填 BOSS 城市选择器对应的九位 `city_code`。地点不限时使用 `location_mode: "any"`，也可仅给当轮命令传 `--location-mode any`。求职意向的城市描述界面设置。岗位所在地根据卡片地址及 JD 中的实际要求核对。

## 先读完整 JD，再筛选

限定工作地时，在本轮画像填写 `target_city`，需要允许的其他实际工作地写入 `location_allow`。兼职的雇主和方向要求可用本轮画像中的 `part_time_policy` 指定：`require_core` 核对专门方向，`min_company_years` 核对雇主成立年限，`require_background` 核对企业性质、融资或上市证据，`min_employees` 核对人数下限。只填写本人要求的条件；旧画像已保存的兼职要求继续生效。

用 `init --additional N` 指定本轮新增送达目标，或在本轮画像中填写本人指定的累计目标 `daily_target`。新模板将累计目标留空。默认情况下，执行 AI 逐个打开本批已加载的不同岗位，读完整个 JD 后，再按主要职责、地点、薪资和方向审核。身份或详情无法核实的条目单列为「未完成核查」。普通批次核查完毕后按 `priority` 从小到大复核批准项。已有画像可以继续使用；升级时保留本地台账和发送中的操作，尚未完成核实的旧审批需要重读。

## 修改进行中任务的要求

用户修改要求时，Dot 先停止旧条件下的派工和发送，读取同一数据目录的 `status`。以最新指示替换发生冲突的部分，保留其他约束和已确认的授权。如果一句新要求会影响旧的分档、关键词或筛选组合，Dot 将相应变化一并整理成修订，并向用户说明生效范围。

在本轮本地数据目录创建修订文件。例如，用户只修改职责要求时，用 `status` 返回的 `revision_round_id` 和 `latest_requirement_revision` 填写下列字段。`requirement_revision` 是已生效的版本，`latest_requirement_revision` 还包括因等待回执等原因暂未生效的更新。

```json
{
  "round_id": "<当前任务 ID>",
  "base_revision": 0,
  "plan": {"review_criteria": "<保留仍有效的条件并纳入用户最新要求的完整审核说明>"}
}
```

运行 `py -3 scripts/serial_loop.py --work-dir "<本轮数据目录>" --step revise-round --revision-file "<修订文件>"`。仅提供实际变更的字段。嵌套对象按字段合并，数组整体替换，所以新数组要包含用户仍然要求保留的项目。文本字段也应写出合并后的完整文本。可通过 `profile` 修改本轮有效画像，通过 `round_target` 修改本轮总确认送达目标。用户说“在当前基础上再投 N 个”时，把当前已确认数与 N 相加；用户说“本轮总共 N 个”时，直接用 N。用户要求本轮停止新增投递时可把目标改为 0，已经确认的送达照实保留。

有效修订遇上仍在处理的分身、未决回执或平台停机时，会保存在本轮断点。查看 `status.pending_revision` 和 `next`，先撤回旧工单、核对原操作号或等待人工解除限制。用户在等待期间继续修改时，把新更动叠加到最新已登记版本。恢复后按顺序合并并应用，过期修订不能回滚当前任务。账号和平台限制沿用原处理流程。已经确认送达的不同岗位继续占用本轮目标，同一个岗位只记一次。修订成功后按新的 `next` 继续。如修订撤回了活动工单，主 Agent 先确认旧分身退出，再按新工单派发给 Dot 分身，遵守最新并行度。同一时间只运行当前工单对应的审核分身。当前有效画像与修订前的断点证据保存在本轮数据目录的 `round_revisions/`。个人画像原件、历史台账和已有送达回执继续保留。

## 本轮页面筛选和跨页分档

执行 AI 将当轮筛选和档位整理成本机 UTF-8 JSON。顶层可用 `review_criteria` 保存职责、雇主和档位判据原文，以便换词、续跑时仍可读取。画像中的地点、金额等硬条件应与当轮提示一致，发生变化时使用独立 `--profile`。为所需页面列出界面实际显示的筛选组和选项。只要求页面筛选时，计划只需 `page_filters`。下例使用占位符。

```json
{
  "review_criteria": "<本轮职责、实际雇主条件和档位定义>",
  "page_filters": {
    "recommend": [{"group": "<推荐页筛选组>", "value": "<该组选项>"}],
    "search": [{"group": "<搜索页筛选组>", "value": "<该组选项>"}]
  },
  "cross_page_priority": {
    "tiers": ["<首档名称>", "<下一档名称>"],
    "keywords": ["<首个搜索词>"],
    "include_recommendation": true
  }
}
```

用 `init --round-plan 文件` 加载计划，跨页分档还需 `--additional N` 指定本轮新增确认送达目标。筛选控件有明确的查询字段时，可附 `query_key`。关键词、城市和跟踪字段由页面核验处理。进入新页或恢复时，须同时核对账号、来源、关键词与实际选中项，最终绑定本次筛选完成后的网址。

| 计划项 | 用途 |
| --- | --- |
| `tiers` | 按投递顺序排列的档名。批准项须填写其中的 `tier` 和正整数 `priority`。 |
| `keywords` | 按本轮最高档职责选定的起始词。执行 AI 可采用用户指定的词，或根据本轮条件拟词。 |
| `include_recommendation` | 默认 `true`，将推荐页作为补充来源。`false` 表示只查关键词页。 |
| `source_strategy` | 新计划默认 `adaptive`，先开首个搜索词。显式 `fixed` 沿用固定词表和来源顺序。包含推荐页时先查推荐。 |

### 并行页面

在计划顶层填写 `"parallel_pages": N`，其中 N 是用户要求的正整数。N=1 或省略该字段时，现有串行任务和历史断点沿用原流程。N 大于 1 时，用同一个数据目录启动一个协调入口。N 限定同时采集的来源数，实际数量取决于还有多少不同的搜索词和推荐页可查。每页由本机 Python 工作线程通过 Chrome 的 Kimi WebBridge 读取。由 Dot 的执行 AI 审核；需要每个页面各有一个审核分身时使用下方的 `subagent_count`。

沿用上方计划格式，在 `cross_page_priority.keywords` 中放入起始搜索词，按本轮需要设置 `tiers`、`include_recommendation` 和发送条件。未指定档位时，程序用一个队列按每岗批准的 `priority` 排序。用 `init --round-plan 文件 --additional 数量` 开始，确认后按 `next` 调用 `parallel-discover`、核查决策及后续步骤。页面数和目标送达数分别设置。

每个来源保存独立页签、筛选和读取进度。同一时间只有协调入口更新跨页审核、排序和投递台账。按岗位 ID 合并各页的候选；发送前仍回到对应来源，复核完整 JD、账号和岗位。按 `status` 查看局部受阻的来源，从同一轮断点继续。所有浏览器操作都经 Kimi WebBridge，遇到平台验证时暂停。清理时保留用户页面和仍要核账的页面。

在 `status.parallel.sources` 中，`active` 表示可继续采集，`parked` 会附上暂停原因，`exhausted` 表示已核实页尾。达标时再查看 `round_confirmed` 和 `remaining`。并行轮次也支持这些按需操作。

- 更新尚未开启的词用 `set-keywords --keywords-file 文件`。满足自定义换词条件时，用 `evolve --keyword 原词 --reason 依据` 指明对应页面；有新依据可用 `revisit-source --keyword 原词 --reason 依据` 恢复。
- 没有提前发送条件时，所有来源核清后统一排序，自适应计划还要用 `seal-discovery` 确认检索范围。若当轮明确指定了即时类别或提前转投条件，协调入口会先汇总并审核本组已经读到的 JD，再处理符合条件的候选。遇到缺少页尾证据、未核实身份或回执时，按 `next` 续查或核账。

### 宿主分身与工单

直接告诉主 Agent「本轮用 N 个真实分身，每人一页，按这些条件读岗和审核」。它会把 `subagent_count` 写入本轮计划顶层。N 须为正整数，省略时保留原审核方式。同时提供 `parallel_pages` 时两者必须相等。固定清单需要至少 N 个不同来源，自适应计划可以先用 `set-keywords` 补充起始词。

此模式面向 Dot。主 Agent 使用当轮 Dot 实际提供的原生分身工具，核对已启动分身的真实句柄。每个分身须能访问同一台已连接电脑上的技能和本轮数据目录。保持电脑在线、ChatGPT 桌面客户端登录，并保持 Chrome 的 Kimi WebBridge 已连接。无需打开 Work 或 Codex。[Dot 连接本机技能](https://learn.chatgpt.com/docs/dots/computers-and-apps) · [本地任务的连接条件](https://learn.chatgpt.com/docs/enterprise/cloud-local-access)

**首批派工**。主 Agent 执行 `subagent-dispatch`，按 `tickets` 为每个槽并发启动一个 Dot 原生分身。每个分身只拿自己的工单路径、令牌、技能目录和本轮判据。等待结果前，先完成全部启动。主 Agent 能从 Dot 取得运行中分身句柄时，立即把本批 `wave_id` 和每个槽的 `slot`、真实 `agent_id` 写为 `{"wave_id":"…","agents":[…]}`，用 `subagent-register --agents-file 文件` 登记；若有主 Agent 的身份也填写 `parent_id`。

**分身审核与续领**。从安装目录用同一台电脑上的 Python 执行以下步骤。已登记模式中，先用 `identity` 等待登记，拿到自己的 ID 再读页。每次等待支持 0 至 60 秒。

```powershell
py -3 scripts/review_worker.py --ticket "<本槽工单路径>" --lease "<本槽令牌>" --step identity --wait-seconds 15
py -3 scripts/review_worker.py --ticket "<本槽工单路径>" --lease "<本槽令牌>" --agent-id "<返回的 ID>" --step read
```

返回 `review` 时读完 `job` 或 `jd_file`，按返回的规则判断，将决策 JSON 写入 `decision_file`，用同一组身份参数执行 `--step submit`。也可用 `--decision-file -` 从标准输入提交。若读页已经给出完成回执，直接进入续领。读到账号或平台异常并返回异常工单回执时，将原因报告给主 Agent，立即停止页面操作。审核工单的 `receipt` 与求职平台的送达回执分别核验。

分身保持运行，用原工单及身份执行 `--step next --wait-seconds 15`。返回 `assigned` 时使用下发的 `ticket`、`lease` 和 `next`。通常 `next=read`。若同批已触发限制，`reason=record_wave_stop` 与 `next=submit` 要求执行不带决策文件的 `submit`，在本地登记本槽受阻回执；`wait` 时保留原工单，结合 `reason` 等待；等待人工解除平台限制期间仅轮询本地工单，浏览器操作保持暂停。收到 `done` 或 `halted` 时退出并告知主 Agent 原因。若 Dot 仅在分身完成后返回句柄，且支持恢复同一分身，可在首批读岗时省略未知的 ID，向主 Agent 交回工单回执，由主 Agent 汇总时绑定；后续新工单均派给原 ID 并携带 `--agent-id`。无法取得实际句柄或维持、恢复对应分身时报告宿主限制和断点。

**主 Agent 收齐再汇总**。已预登记时执行 `subagent-inbox --wave-id 本批标识`。按 `waiting_for_slots` 等待，收齐后将返回的 `join_manifest` 原样保存到本轮数据目录的 `subagent-replies.json`，执行 `subagent-join --agents-file 文件`。本批汇总后按 `next` 继续派发或处理投递队列。若使用分身结束后交回的宿主记录，按真实身份和回执生成同格式文件。例如一条成功回复的格式如下，按实际槽位补全 `agents` 数组。能从宿主取得主 Agent 的 ID 时也填写 `parent_id`。

```json
{
  "wave_id": "<本批标识>",
  "agents": [
    {"slot": 1, "agent_id": "<宿主返回的分身 ID>", "receipt": "<该分身实际回传的工单回执>"}
  ]
}
```

有工单未完成时继续等待原分身；实际失败或取消时记录槽位、真实 ID、`status`（`failed` 或 `cancelled`）和 `reason`。不得编造身份或回执。未获得全部必需的宿主句柄时保留活动批次，必要时停止已启动的分身，再用 `subagent-cancel --reason 原因` 撤回。重复执行 `resume` 可以找回活动工单。旧工单撤回后不能继续操作页面。已汇总的审核和历史台账保留。

### 调整搜索词与切页

在 `status` 的 `cross_page_priority` 查看 `source_results`（各来源已核实数、未完成数及各档匹配数）、`pending_keywords`（尚未打开的词）、`parked_sources`（暂停待续的来源）和 `finished_pages`（已有结束证据的来源）。执行 AI 根据实际 JD 和各词命中情况更新队列。

```powershell
py -3 scripts/serial_loop.py --step set-keywords --keywords-file .\待搜词.json
py -3 scripts/serial_loop.py --step evolve
```

文件内容为有序 JSON 数组，例如 `["<下一个词>", "<仍要查的词>"]`。该步骤替换全部未开词。保留已打开和已完成来源的核查记录。在可切换的窗口边界调用 `evolve`。程序先保存旧词进度和来源绑定，再核验并保存新页。旧搜索页由本轮创建、处于后台且可以恢复时，即使仍有岗位候选或待续查范围，也可收起。来源完成状态单独记录。用户原有或标记的页面、未保存进度及还要核对送达回执的页面保留。回访时按原关键词、账号、网址与筛选重新绑定，恢复游标和待查岗位。

搜索页已核实账号、关键词和本轮筛选时，若多次采集仍无岗位卡和明确的无结果提示，技能保存已有核查和候选，将该词列为未查完。连续滚动无新增或达到滚动上限、又无法核实页尾时也按未查完处理。旧断点因 `empty_list` 或 `tier_hold / coverage_hold` 暂停时，可执行 `resume` 从现场重新核验。登录、验证码、账号不符和平台限制仍按各自的暂停流程处理。还有其他来源时，按返回的 `evolve` 继续。若只剩暂缓的词，可用 `revisit-source --keyword "原词" --reason "续查依据"` 续查；自适应计划也可用 `set-keywords` 增加新词。

未提前转投时，所有纳入本轮的来源都有真实结束依据、执行 AI 确认没有值得追加的搜索词时，用 `seal-discovery` 结束扩词。固定模式在声明来源完成后按原分档规则推进。

### 换词与转投条件

条件位于 `cross_page_priority`，用于自适应跨页计划。数值、档名、顺序和判据均取自当轮要求；省略相应字段就沿用原来的查完再排流程。

| 当轮意图 | 计划字段与执行方式 |
| --- | --- |
| 一个词连续核查若干不同岗位，仍无新可投首档就换词 | `switch_after_no_new_top` 填本轮指定的正整数。默认 `switch_count_basis: "screened"` 计入有确证的名片排除；`"full_jd"` 只计实际完成 JD 判定的岗位。重复结果、局部未读全及身份未核实不会充数。 |
| 首档可投数达到启动条件 | 在 `start_delivery_when` 中填 `top_ready_count` 或 `top_ready_percent`。后者以本轮新增目标乘该百分比并向上取整；可投数按已核 JD、符合首档且通过历史去重的不同岗位计算。 |
| 允许按其他档位补足剩余名额 | `start_delivery_when.fill_tiers` 填本人允许的后续档位，顺序与 `tiers` 一致。省略表示提前转投时只处理首档。复核和回执仍逐岗完成。 |
| 按现场事实决定时机 | 换词使用 `switch_when` 条件文本和 `evolve --reason "现场依据"`；转投使用 `start_delivery_when.condition` 和 `start-delivery --reason "现场依据"`。每种动作只选一种触发方式，理由不能代替未满足的数值条件。 |

切词会保存当前词与未审队列；转投时还会保留各来源已审候选。通过 `status` 的 `cross_page_priority` 查看触发记录、候选和暂缓范围。提前离开的来源始终保留未完成状态。还有值得查的新词时用 `set-keywords`；有新依据要回到某个因条件暂缓的词时，使用 `revisit-source --keyword "原词" --reason "续查依据"`。待查岗位会从断点继续并跨来源去重。首批候选不足以完成本轮时，程序继续搜索。数值条件已触发过，后续已审候选凑齐剩余名额即可再次转投，无须重新凑齐首档启动数。补位始终遵循本轮档序：若中间档已有尚未解决的候选，就不能跳过该档先投更低档。回执不明时先核账，达到本轮目标即停止。

### 按名片确证排除

只有本人明确授权时才在计划顶层声明 `card_exclusions`。每项给出 `reason` 和可由名片直接核实的条件。例中的文字均为占位符。

```json
{
  "card_exclusions": [
    {
      "reason": "<本人明确要求排除该实际雇主>",
      "equals_any": {"company": ["<该雇主的完整名称>"]}
    }
  ]
}
```

可精确比较 `company`、`city`、`industry`、`stage`、`scale`、`degree`、`experience`。同一字段可列几个确切值，同一条规则内的字段必须同时匹配。仅在本人授权依据名片月薪排除时，可设 `monthly_max_below_k`（千元/月）；须看清月薪单位与完整金额，区间上限严格低于门槛才排除。面议、未写明周期、奖金口径不清或等于门槛均进入 JD 核查。名片排除分别保存岗位 ID、来源、原始字段及排除理由。所有拟投岗位继续完整 JD 审核和发送前复核。

### 按本轮条件即时投递

在本人明确授权的轮次，可在计划顶层添加 `immediate_categories`。键是本人指定或确认的类别名，值是这次判断该类别的具体条件。例如，单独启用时使用以下计划。

```json
{
  "immediate_categories": {
    "<本轮类别名>": "<该类别必须同时满足的完整条件>"
  }
}
```

用 `init --round-plan 文件` 启动。可以与 `page_filters`、固定或自适应 `cross_page_priority` 同用。启用跨页分档时仍需 `--additional N`。未声明类别时自动沿用普通投递时机。

执行 AI 在完整 JD 里逐项核对所有条件。满足条件的 `APPROVE` 决策附以下字段，`priority`、分项证据和跨页计划要求的 `tier` 照常填写。

```json
{
  "immediate_match": {
    "category": "<已声明的本轮类别名>",
    "evidence": ["<该岗位 JD 连续原文>", "<已核实岗位字段的完整值>"]
  }
}
```

`evidence` 是非空数组，引用应能覆盖类别条件。可引用的岗位字段包括名称、公司、工作地、薪资、行业、发展阶段和规模。其余岗位省略 `immediate_match`。在核查时的 `decide` 后，匹配岗位会保留原索引，按 `next` 再次执行 `read` 和 `decide`。程序在原岗位复核正文、审批条件、账号和历史记录，登记发送意图后沟通。仅一次点击不足以确认即时投递，回执不明时保留为待核对。已登记的操作不会因续跑或统一排序而再次发送。

## 查看进度、续跑与汇报

| 意图 | 串行步骤 |
| --- | --- |
| 开始新任务 | `init`，仅当用户授权的范围可确认时继续处理批准项 |
| 新增 N 个确认送达 | `init --additional N`，保留同一数据目录的历史台账 |
| 查看运行进度、当前判断规则或缓存 | `status`、`rules`、`rule-stats`、`plan-status` 或 `cache` |
| 继续已保存的任务 | `resume`，根据 `next` 处理 |
| 只看报告或重建报告 | 打开本地 `投递汇总.html`，或运行 `scripts/report_builder.py` |
| 结束本次任务并汇报 | `finish`，需要记录原因时加 `--reason` |

累计任务将画像的 `daily_target` 与历史去重成功数比较。新增目标以当轮 `round_confirmed` 和 `remaining` 为准。平台送达提示、当次操作后转为已沟通、本人核实成功的不同岗位计数。仅点击发送、普通浮层和不明回执留待核对。如果待核对发送已占满剩余名额，先核账，再决定是否继续。报告给出北京时间今日、本会话和累计统计及证据。

### 原页复核和人工恢复

- 按 `status` 核对来源、阶段和当前画像，用 `resume` 重新核验。筛选使搜索页补全城市参数时，程序对照原关键词、选中控件、当前账号和页面中的城市证据。若原标签已关闭，程序从断点核实原来源，在通过相同检查后继续；待投岗位须重新挂载并复核。
- 按影响范围选择恢复动作。单个岗位证据不足时保留原因并核查其他工作；分档暂停返回可独立重核的岗位 ID 时，可用 `resume --job-id 岗位ID` 指定其中一个。按本轮授权范围排序，当前高档已有岗位待核或回执未明时保留下档。
- 遇到登录、验证码、平台安全限制或沟通限额时，向本人说明停机原因与需要处理的页面。本人处理后依 `next` 复核，提示需要确认时使用 `init --ack-risk`。当日硬上限等下一自然日。
- 发送中断、断点仍有 `inflight` 时，先用 `reconcile` 查明原岗位。本人核对后可传 `--outcome success|failed|unknown` 和 `--reason`。若台账已经记作 `unknown`，用 `reconcile --job-id 岗位ID --operation-id 原操作号` 选择原记录，查明结果后传 `--outcome success` 或 `failed` 并说明依据。分档流程中，既有沟通须取得本人确认送达的依据才能计为成功；尚未查清时保留原记录。
- 恢复旧浏览器断点时，确认 Chrome 登录原 BOSS 账号，沿用数据目录。先查看 `status`，再按 `resume` 对原列表和岗位重新核验，保留已有沟通记录和去重索引。

### 归档失败记录与查看占用

已明确未送达的定位或连接错误在下轮仍可进入候选。成功、已沟通和职位已下线等结果继续参与去重。曾经点击沟通而送达情况不明的岗位保留待核对状态。用 `status` 查看进度和占用信息。空闲时 status 刷新统一统计。有写入步骤正在执行时读取已提交的快照。

- `py -3 .\scripts\serial_loop.py --step reset-failed` 将可重试的失败事件先归档到数据目录，再从活动记录中移除。保存归档失败时，中止清理。只有主动指定 `--include-terminal` 才一并清理终止类失败。成功记录和未核实的发送有独立保护。
- `py -3 .\scripts\run_lock.py --info` 显示持有者、步骤和开始时间。进程退出后 Windows 自动释放互斥锁。可用 `--clear` 清理残留的占用说明。
- `py -3 .\scripts\run_lock.py --clear --force` 请求当前版本的持有者在安全边界退出。已发出的沟通优先核对回执，再释放锁。命令返回 `pending` 时可用 `--info` 查看进展。旧版进程没有停止令牌时，需等待它退出。

## 独立工具

让 Dot 从安装目录调用以下入口。各工具的 `--help` 列出完整参数。

| 用途 | PowerShell 调用 |
| --- | --- |
| 按当前列表中的岗位 ID 读取详情并保存 | `py -3 scripts/jd_reader.py JOB_ID --output jd.json` |
| 从推荐页按指定批大小加载至穷尽，在完成每批后保存进度 | `py -3 scripts/recommend_loader.py --batch-size 50`，加 `--reset` 从头采集 |
| 按导出卡片的来源列表读取岗位详情 | `py -3 scripts/jd_reader.py JOB_ID --cards-file cards.json --output jd.json` |
| 导出当前列表卡片及薪资摘要 | `py -3 scripts/surface_cache.py --output cards.json` |
| 查看选词依据、下一个词或重置换词状态 | `py -3 scripts/keyword_evolver.py --action evaluate`，可换成 `next-keyword` 或 `reset` |
| 合并指定目录的旧版双台账，可重复执行 | `py -3 scripts/serial_loop.py --step import-history --source-dir .\old-data` |
| 查看统一统计、选择进度源并生成报告 | `py -3 scripts/stats_core.py`。`py -3 scripts/report_builder.py --progress stream_progress.json --output report.html` |
| 诊断规则、环境与当前职位页 | `py -3 scripts/selfcheck.py`。`py -3 scripts/env_check.py --snapshot page.json --screenshot page.png` |

这些工具用于采集、阅读、诊断或管理本地记录。实际沟通统一经过串行入口的完整 JD 审核、去重、发送前复核和回执登记。

## 在 Dot 中连接 Chrome

使用 Dot 已连通的 Kimi WebBridge 回环端点。在技能目录运行 `python3 scripts/serial_loop.py --step doctor`。如端口不同，将 `KIMI_WEBBRIDGE_URL` 设置为 Dot 内可达的 `http://127.0.0.1:端口`。在 Dot 中继续同一任务时，沿用该任务的数据目录和画像。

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

## 规则来源与维护

Dot 是本项目唯一维护的执行宿主。发行包、安装器和离线回归均按 Dot 配置核对。

本版的公开功能参考是 [boss-zhipin-assistant 的 20261126-b 发行版](https://github.com/taohuajianxian/boss-zhipin-assistant/releases/tag/20261126-b)。该版本公开的页面指令包是占位文件，云端使用的选择器、脚本和操作时序无法逐项核实。本技能在本地读取 [plan.json](plan.json) 中的网址、选择器和时序，通过 [page-ops.js](page-ops.js) 执行页面动作，按 [rules.json](rules.json) 中的词表和参数筛选岗位。网站改版时可更新这三份文件。[来源与署名](THIRD_PARTY_NOTICES.md)

串行 `read` 返回当前决策规则和证据要求。`sub` 包含 `location`、`function`、`salary` 和 `direction`，每项使用 `verdict` 和连续原文 `evidence`。四项最低规范化引文长度依次为 4、10、5、10 个字符。本轮不限工作地时地点项免引文。任何生效分项为 `REJECT` 或 `UNKNOWN` 时，总体审批均不能通过。默认 `shadow` 记录证据审核意见。可设环境变量 `BOSS_DECISION_GATE=enforce` 强制执行批准项的证据校验。每条决策都核实主要职责引文。程序自动登记提示版本、规则版本及决策时间。

薪资筛选取月薪区间的上限。日薪卡片未说明用工性质时，技能读取正文，发送前复核同一岗位的 JD。JD 首行是独立的实习岗位名，或正文明确写有本岗位的实习性质或实习补贴及金额时，按画像中的地点、职责、薪资和方向审核。可在 `black_title` 或 `t_exclude` 中填写要排除的实习职位。明确兼职或读完仍无法确认性质的岗位沿用非月薪排除及兼职审核规则。

所有新发送均须取得当前岗位的独立送达提示、沟通状态变化或本人核实的送达证据。只有点击或普通浮层时，台账保留为待确认。原有历史统计与回执原样保留。

多方向投递默认遵守累计目标。本人允许在达标后给尚未覆盖的同权方向补投时，Dot 在画像确认步骤传入 `confirm --direction-makeup`。没有匹配岗位的方向由报告列出剩余缺口。
