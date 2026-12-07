# 本轮计划与岗位审核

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
| `source_strategy` | 含搜索词的新计划默认 `adaptive`，先开首个搜索词。`fixed` 使用固定来源顺序，包含推荐页时先查推荐。仅推荐模式按并发槽派发推荐页。 |

### 并行页面

在计划顶层填写 `"parallel_pages": N`，其中 N 是用户要求的正整数。N=1 或省略该字段时，现有串行任务和历史断点沿用原流程。N 大于 1 时，用同一个数据目录启动一个协调入口。N 限定同时采集的来源数，实际数量取决于还有多少不同的搜索词和推荐页可查。每页由本机 Python 工作线程通过 Chrome 的 Kimi WebBridge 读取。由 Dot 的执行 AI 审核；需要每页各有一个审核分身时，使用 `subagent_count` 并按[分身工单协议](dot-workers.md)执行。

沿用上方计划格式，在 `cross_page_priority.keywords` 中放入起始搜索词，按本轮需要设置 `tiers`、`include_recommendation` 和发送条件。未指定档位时，程序用一个队列按每岗批准的 `priority` 排序。用 `init --round-plan 文件 --additional 数量` 开始，确认后按 `next` 调用 `parallel-discover`、核查决策及后续步骤。页面数和目标送达数分别设置。

每个来源保存独立页签、筛选和读取进度。同一时间只有协调入口更新跨页审核、排序和投递台账。按岗位 ID 合并各页的候选；发送前仍回到对应来源，复核完整 JD、账号和岗位。按 `status` 查看局部受阻的来源，从同一轮断点继续。所有浏览器操作都经 Kimi WebBridge，遇到平台验证时暂停。清理时保留用户页面和仍要核账的页面。

在 `status.parallel.sources` 中，`active` 表示可继续采集，`parked` 会附上暂停原因，`exhausted` 表示已核实页尾。达标时再查看 `round_confirmed` 和 `remaining`。并行轮次也支持这些按需操作。

- 更新尚未开启的词用 `set-keywords --keywords-file 文件`。满足自定义换词条件时，用 `evolve --keyword 原词 --reason 依据` 指明对应页面；有新依据可用 `revisit-source --keyword 原词 --reason 依据` 恢复。
- 没有提前发送条件时，所有来源核清后统一排序，自适应计划还要用 `seal-discovery` 确认检索范围。若当轮指定了即时档位，可在其他分身仍审核时先投已交卷的合格岗位。仅指定基于证据的即时类别或提前转投条件时，协调入口会先汇总并审核本组已经读到的 JD，再处理符合条件的候选。遇到缺少页尾证据、未核实身份或回执时，按 `next` 续查或核账。

### 多个推荐页

用户要求「N 个分身只刷推荐页」时，填顶层 `subagent_count` 和 `cross_page_priority.recommendation_only: true`。开局派发 N 个推荐来源。每个槽同时只审一页，同一轮可以依次使用更多推荐页。`page_filters.recommend` 需列出本轮要求的全部筛选项。省略 `keywords`，画像中的历史搜索词也不会启动搜索。以下是三分身示例，执行时按当轮替换人数、筛选值与审核条件。

```json
{
  "subagent_count": 3,
  "page_filters": {
    "recommend": [
      {"group": "<求职意向控件名称>", "value": "<本轮意向职位及城市>"},
      {"group": "<用工类型控件名称>", "value": "<本轮指定类型>"}
    ]
  },
  "cross_page_priority": {"recommendation_only": true}
}
```

**停滞和补位。** 已绑定的来源经现有滚动或空列表复查仍没有新卡片，同时缺少明确页尾证据时，保存该来源的岗位、审核、游标和待核范围。按返回的 `next` 推进，协调器可将新推荐页派给原槽，同时让其他分身继续。新页须重新核实账号和本轮指定的筛选，才能读取 JD。旧任务页在断点落盘且没有活动工单、岗位复核、待核回执或保留要求时释放。旧来源仍列为未查完。

**尝试上限。** 需要控制开页次数时，在 `cross_page_priority` 设置 `recommendation_replacement_limit` 为全轮最多可额外分配的推荐来源数，0 表示只用开局页面。省略时取初始推荐页数与本轮目标中的较大值作为上限，并为仍在工作的初始页面预留首次补位机会。补位页若再次停滞且没有贡献全轮首次出现的岗位 ID，该槽停止自动补位。显式设置上限时可继续尝试到该上限。分配新来源时即计次，绑定失败及重启都保留已用次数。达到送达目标或改为只处理已有名单时停止发现。账号、筛选、身份及平台异常按原有核验流程处理。

同时检索关键词和推荐页时，保留 `keywords`，用 `cross_page_priority.recommendation_pages` 指定推荐来源数。混合模式沿用本轮来源顺序，自适应检索优先派发关键词。每个推荐来源绑定独立标签、账号和该页实际选中的筛选。各分身在自己的页面读取岗位，主 Agent 合并同一 ID 的审核。身份或可影响审核的字段冲突时保留来源供复核。开投条件和档序沿用本轮计划。

`parallel.recommendation_coverage` 和 HTML 报告给出各推荐页的不同岗位数、仅该页出现的岗位数，以及按页码依次合并后的新增数。`unique_ids` 是所有推荐页的并集，`overlapping_ids` 只数出现在至少两页的不同 ID，`extra_vs_first` 是所有推荐页合并后比第一页多覆盖的不同岗位数。同页反复出现的卡片只算一次。这些数字反映已观察窗口的覆盖，完整 JD 审核和确认送达另行计数。若平台给各页相同的岗位，按实际数字汇报。

并行轮次可在 `parallel.recommendation_rotation` 查看已用、剩余及本轮上限，HTML 报告还列出新旧来源的对应关系。返回 `revisit-source` 时，先看目标页暂停的原因。现场有新的续查依据时，使用 `revisit-source --reason "依据"` 恢复推荐页 1；恢复其他页时，加上 `--keyword` 和该页在 `pages[].source_key` 中的原值。该参数只用于定位保存的来源。

### 调整搜索词与切页

在 `status` 的 `cross_page_priority` 查看 `source_results`（各来源已核实数、未完成数及各档匹配数）、`pending_keywords`（尚未打开的词）、`parked_sources`（暂停待续的来源）和 `finished_pages`（已有结束证据的来源）。并行运行还返回 `source_yields`。每个来源列出已发现的不同岗位数、也在其他来源出现的岗位数（`overlap_ids`）、完整审核数、按实际岗位认定的档位命中数及已审岗位的实际雇主种数。新版开始处理工单后，`reader_events` 单独累计完整 JD 读取、已审结果复用、名片排除及未完成事件。一次复用或一张未审名片不会新增档位命中。

自适应检索时，结合上述分母、实际职责及雇主观察决定下一个未开启的关键词。同类词反复返回同一批岗位、某个组合词覆盖许多不同雇主又少有匹配时，可在本轮允许的范围内换用职责同义词、更具体的任务描述或调整词的组合。样本少时保留不确定性。低收益只影响下一步如何检索；切换当前来源、提前投递和降档仍须满足本轮相应条件。

```powershell
py -3 scripts/serial_loop.py --step set-keywords --keywords-file .\待搜词.json
py -3 scripts/serial_loop.py --step evolve
```

文件内容为有序 JSON 数组，例如 `["<下一个词>", "<仍要查的词>"]`。该步骤替换全部未开词。保留已打开和已完成来源的核查记录。在可切换的窗口边界调用 `evolve`。程序先保存旧词进度和来源绑定，再核验并保存新页。根据已保存的来源进度和岗位复核、回执依赖，及时释放本轮创建的闲置页。来源完成状态单独记录。用户原有或标记的页面、未保存进度及还要核对送达回执的页面保留。回访时按原关键词、账号、网址与筛选重新绑定，恢复游标和待查岗位。

搜索页已核实账号、关键词和本轮筛选时，若多次采集仍无岗位卡和明确的无结果提示，技能保存已有核查和候选，将该词列为未查完。连续滚动无新增或达到滚动上限、又无法核实页尾时也按未查完处理。旧断点因 `empty_list` 或 `tier_hold / coverage_hold` 暂停时，可执行 `resume` 从现场重新核验。登录、验证码、账号不符和平台限制仍按各自的暂停流程处理。还有其他来源时，按返回的 `evolve` 继续。若只剩暂缓的词，可用 `revisit-source --keyword "原词" --reason "续查依据"` 续查；自适应计划也可用 `set-keywords` 增加新词。

未提前转投时，所有纳入本轮的来源都有真实结束依据、执行 AI 确认没有值得追加的搜索词时，用 `seal-discovery` 结束扩词。固定模式在声明来源完成后按原分档规则推进。

### 指定档位随查随发

在 `cross_page_priority.immediate_tiers` 列出本轮允许即时发送的档名，均须出现在 `tiers`。只有完整 JD 通过审核、原页可以复核、历史台账允许且符合配额时，主 Agent 才能发送。其余档位沿用原排序；按类别的 `immediate_categories` 仍适用于需要额外证据的个别岗位。用户没有要求攒够一批时，不要额外设置 `start_delivery_when`。用户要求先积累再转投时，使用下一节的开投条件。

当用户明确要求“一组档位合计严格超过实际送达数的某个百分比”，填写 `confirmed_share.tiers`（分子中的档位）和 `confirmed_share.gt_percent`（百分数）。按此次发送也确认送达计算，恰好等于边界时，组外候选继续排队。只计本轮、每个 ID 一次，使用回执对应的投递档位；待核的组内发送不增加可用名额，组外待核发送保留可能占用的名额。收到确认或完成核账后重新计算。可在 `status.cross_page_priority.confirmed_share_progress` 查看确认数、预留名额和暂缓岗位。所有档名和比例取自当轮提示词。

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

用 `init --round-plan 文件` 启动。可以与 `page_filters`、固定或自适应 `cross_page_priority` 同用。启用跨页分档时仍需 `--additional N`。未声明类别时，按本轮即时档位或普通投递顺序处理。

执行 AI 在完整 JD 里逐项核对所有条件。满足条件的 `APPROVE` 决策附以下字段，`priority`、分项证据和跨页计划要求的 `tier` 照常填写。

```json
{
  "immediate_match": {
    "category": "<已声明的本轮类别名>",
    "evidence": ["<该岗位 JD 连续原文>", "<已核实岗位字段的完整值>"]
  }
}
```

`evidence` 是非空数组，引用应能覆盖类别条件。可引用的岗位字段包括名称、公司、工作地、薪资、行业、发展阶段和规模。其余岗位省略 `immediate_match`。主 Agent 按 `next` 处理已排定的岗位。原分步入口用 `read` 和 `decide`；原生分身流程用 `deliver-reviewed --job-id …` 在同一协调步骤完成复核和送达核账。程序在原岗位复核正文、审批条件、账号和历史记录，登记发送意图后沟通。仅一次点击不足以确认即时投递，回执不明时保留为待核对。已登记的操作不会因续跑或统一排序而再次发送。

## 完整 JD 的决策格式

串行 `read` 返回当前决策规则和证据要求。`sub` 包含 `location`、`function`、`salary` 和 `direction`，每项使用 `verdict` 和连续原文 `evidence`。以 `read` 返回的当前规则为准。完整详情中已核实的实际工作地、薪资字段允许直接引用完整短值。本轮不限工作地时地点项免引文。任何生效分项为 `REJECT` 或 `UNKNOWN` 时，总体审批均不能通过。默认 `shadow` 记录证据审核意见。可设环境变量 `BOSS_DECISION_GATE=enforce` 强制执行批准项的证据校验。每条决策都核实主要职责引文。程序自动登记提示版本、规则版本及决策时间。

薪资筛选取月薪区间的上限。日薪卡片未说明用工性质时，技能读取正文，发送前复核同一岗位的 JD。JD 首行是独立的实习岗位名，或正文明确写有本岗位的实习性质或实习补贴及金额时，按画像中的地点、职责、薪资和方向审核。可在 `black_title` 或 `t_exclude` 中填写要排除的实习职位。明确兼职或读完仍无法确认性质的岗位沿用非月薪排除及兼职审核规则。

总决策使用当前 `jobId`、`decision` 和理由。批准项填正整数 `priority`（小值优先），跨页多档时填本轮声明的 `tier`。所有结论在 `sub.function.evidence` 中引用本岗位主要职责原文。仅有单个相似词或任职者的过往经历不足以认定本岗方向或性质。

批准项示例，尖括号内容由执行 AI 按当前岗位替换。多档计划另填 `tier`，涉及企业分档时将本岗显示的真实公司原值填入 `employer`。

```json
{
  "jobId": "<当前岗位 ID>",
  "decision": "APPROVE",
  "reason": "<依据本轮条件说明通过原因和排序>",
  "priority": 1,
  "sub": {
    "location": {"verdict": "PASS", "evidence": "<实际工作地原文，本轮不限时可为空>"},
    "function": {"verdict": "PASS", "evidence": "<完整 JD 内连续的主要职责原文>"},
    "salary": {"verdict": "PASS", "evidence": "<本岗薪资原文>"},
    "direction": {"verdict": "PASS", "evidence": "<能够支持方向判断的连续原文>"}
  }
}
```

主 Agent 用 `write-decision --decision-file 文件` 保存判定，再执行返回的 `next`。`decide` 使用当前已保存的决策，传给其他步骤的决策选项会报错。分身按自己的工单提交同格式判定。

多方向投递默认遵守累计目标。本人允许在达标后给尚未覆盖的同权方向补投时，Dot 在画像确认步骤传入 `confirm --direction-makeup`。没有匹配岗位的方向由报告列出剩余缺口。
