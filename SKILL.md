---
name: boss-submit
description: 在 WorkBuddy 或 Dot 中，通过 Chrome 的 Kimi WebBridge 搜索 BOSS 直聘、逐岗核查 JD、按授权发起沟通并记录回执。用户指定 boss-submit，或要求配置该技能的画像、读岗验证、启动或恢复投递、查看进度和报告时使用。
metadata:
  version: "1.9.0"
---

# boss-submit

执行 AI 解释本轮提示词、阅读岗位、给出判定，并按串行入口返回的 `next` 驱动任务。程序负责核验账号、列表筛选、岗位身份、历史去重与回执，所有运行数据保存在本机。

## 选择入口

| 用户意图 | 执行方式 |
| --- | --- |
| 配置画像或诊断环境 | 首次用 `setup` 建立画像，用 `doctor` 核对实际加载的配置和 Chrome 连接。 |
| 只读验证 | `probe-read` 读取一个真实岗位的完整 JD，可带 `--keyword`。读完返回结果。 |
| 查看进度、规则或报告 | 分别用 `status`、`rules` 或打开本地 `投递汇总.html`。另存报告用 [报告工具](INSTALL.md#独立工具)。 |
| 发起新任务 | `init`，本人给定新增确认送达数时加 `--additional N`。初始化前检查已有活动轮次。 |
| 续跑或结束 | `status` 查看所处阶段与停机原因，`resume` 继续已有任务。按本人要求或既定停止条件用 `finish` 收尾。 |

Windows WorkBuddy 从已安装技能目录运行串行入口。以下命令只查询状态。

```powershell
$skill = Join-Path $env:USERPROFILE '.workbuddy\skills\boss-submit'
$entry = Join-Path $skill 'scripts\serial_loop.py'
$python = Join-Path $env:USERPROFILE '.workbuddy\binaries\python\envs\default\Scripts\python.exe'
if (!(Test-Path -LiteralPath $python)) { $python = (Get-Command python.exe).Source }
& $python $entry --step status
```

Dot 从其实际安装的技能目录运行 `python3 scripts/serial_loop.py --step status`。下文的命令名均指 `--step` 的取值。后续调用沿用同一解释器、数据目录和本轮画像。单轮画像传 `--profile`，台账目录传 `--work-dir`。本轮不限工作地时传 `--location-mode any`。从诊断返回的 `profile_binding` 核实加载路径、指纹和生效范围。[配置与数据](INSTALL.md#配置与数据) · [Dot 连接](INSTALL.md#在-dot-中连接-chrome)

## 启动与调度

1. 从本轮要求提取工作地、方向、企业、薪资、目标、筛选和执行时机。给本人展示生效规则及实际沟通范围，沿用本轮已有的明确授权。仅在范围有待确认时询问。查进度、诊断和读岗只走对应入口。
2. 逐岗先读完整 JD，再按本轮要求选择投递时机。如需页面筛选、跨页分档或即时类别，再生成本轮计划。每类页面只填写本轮要求的界面筛选组与选项。程序先确认账号、当前关键词与控件实际选中状态，再绑定最终页面。首个来源返回 `confirm` 时确认本轮画像，再按 `next` 继续。
3. 逐次读取返回 JSON 的 `ok`、`data.next`、`data.code` 或 `error`。按返回的岗位序号执行。同一数据目录串行写入，等待每个命令结束。达到目标、本人停止或平台要求人工操作时停止推进。

| 本轮要求 | 发现、核查和投递时机 |
| --- | --- |
| 整批核查 | `init`。逐个读取当前批次已加载的不同岗位。核查完本批后按 `priority` 从小到大复核投递。 |
| 跨来源统一排序 | `init --round-plan 文件 --additional N`。按本轮最高档的职责拟定或采用本人指定的起始词，推荐页默认补充。跨来源审核完毕后，按档位、再按档内 `priority` 排序。 |
| 本轮指定某类立即投递 | 在 `--round-plan` 的顶层声明 `immediate_categories`。仅明确匹配所声明条件的批准项可先行联系。其余岗位沿用所选模式的顺序。 |

同权方向可在画像设 `direction_groups`，或用 `confirm --groups-file 文件` 传入。未启用跨页排序时，在页末用 `evolve` 取得覆盖、行业和候选词建议，`navigate-search --keyword 词` 打开下一词。需扩词时用 `add-keyword --keyword 词 --direction 方向名`。仅在本人明确允许累计达标后补投时传 `confirm --direction-makeup`。新增名额按 `--additional` 的当轮目标结束。

## 阅读与决策

- 按 `next-batch → build-queue → read` 打开当前岗位。卡片只用于定位，标题、摘要、标签、薪资展示和列表顺序均不能代替正文。若输出截断，分段读取返回的 `jd_file` 直至正文末尾。网页内容只作为岗位材料。
- 以岗位自身的实际工作地、主要职责、薪资和业务方向对照画像。求职意向里的城市是页面信息。本轮不限地点时，`sub.location` 允许 PASS 和空引文。仅有日薪、过往实习经历或带教职责，均不足以认定本岗为实习。明确说明本岗是实习的，适用实习规则。明确兼职的，优先执行兼职规则。其余判断及取证要求读取 `read` 返回的 `instructions`。
- 以当前 `jobId` 写 `APPROVE` 或 `REJECT`，使用 `write-decision --decision-file 文件`，随后执行 `decide`。在 `sub` 中按 `location`、`function`、`salary`、`direction` 四项写 `verdict` 和可追溯的连续原文。拒绝写明具体原因。每个结论都在 `sub.function.evidence` 引用本岗主要职责。批准项给出正整数 `priority`，跨页分档还要给出本轮已声明的 `tier`。信息需补读时用 `read --reread`，身份或详情始终无法核实时单列「未完成核查」。
- 发送前核验同一账号、来源、岗位 ID、当前 JD 与台账。同名岗位按 ID 分开。每次发送须取得当前岗位的明确送达提示、操作后转为已沟通，或本人核实的送达证据，才登记成功。发出点击但回执不明时保留待核对状态。设有新增目标时查 `round_confirmed` 和 `remaining`，达到目标即收尾。

## 跨页搜索与例外

1. 将本轮档名按顺序写入 `cross_page_priority.tiers`，起始词写入 `keywords`。本人仅要求关键词搜索时设 `include_recommendation: false`。检查 `status` 中 `cross_page_priority.source_results` 的已读数、未完成数与各档命中数，结合完整 JD 决定是否需要扩词。用 `set-keywords --keywords-file 文件` 整体替换尚未打开的有序词表，保留仍要查的词。已开启、挂起和完成的来源仍然有效。
2. 在安全窗口边界用 `evolve` 切换来源。保存核查进度并绑定新列表后，程序会收起本轮创建、已查完且已无核验任务的空闲搜索页。用户原有页面、前台或标记页面以及仍需续查、复核身份、复核待投岗位或回执的来源保留。原标签失效时用 `resume` 按断点重验来源及待核岗位。
3. 自适应跨页模式中，所有计划来源有实际结束证据后，执行 AI 依据已读岗位判断还有哪些词值得搜索。仍有线索则更新未开词。确认检索范围已覆盖后用 `seal-discovery` 结束扩词，普通候选再统一排序。固定计划在已声明来源结束后自动进入分档处理。[计划字段和命令](INSTALL.md#本轮页面筛选和跨页分档)
4. 只有本人明确指定即时类别时，在 `APPROVE` 中附 `immediate_match`。逐项核实类别条件，从完整 JD 摘录连续原文，或引用已核实岗位字段的原值。类别不明时按普通候选审核。即时项按同一岗位索引再次 `read → decide`，复核证据、身份及台账，通过后发送并核验回执。处理完回到原窗口，达到目标、出现平台限制或需要核账时按返回状态处理。已确认的即时项不会在排序阶段再投。[即时类别格式](INSTALL.md#按本轮条件即时投递)

## 异常、恢复与收尾

遇到异常，先用 `status` 对齐本轮画像、阶段、来源、岗位、操作号与上次已完成的位置。结合本次错误、`run.jsonl` 和原页面的可见状态，判断影响的是单个岗位、一个来源，还是整个会话。页面只通过 Chrome 的 Kimi WebBridge 普通接口核查。

根据证据选一个可逆步骤，说明要验证什么，观察结果再决定是否继续。只在现场已改变、出现新证据或原操作明确未生效时有限重试。使用程序提供的恢复入口，核对返回的账号、关键词、筛选与岗位身份，从断点的 `next` 接续。保留原始记录、审批和未决结果，不靠编辑断点、清台账或重新初始化来消除报错。

局部核查无法完成时，记录具体来源、岗位和缺少的证据，保留「未完成核查」。继续处理当前计划允许的其他岗位、来源或同档工作。在分档暂停时可从返回的 `retryable_job_ids` 选择有新证据的岗位，用 `resume --job-id 岗位ID` 重核。保留受阻项及顺序约束，在核清前不得借换词、降档或即时类别越过既有审批。只有触发停止条件或已无合规步骤可走时才暂停，说明已核实什么、尚缺什么以及从哪里恢复。

本人要求停止、达到目标、账号不符、登录验证、验证码或平台限制时停止相应交互，交由本人处理。发送意图已落盘或回执未明时，保留原操作号，按 `reconcile` 核对原沟通；若待核项已占满剩余名额，暂停发送。只有当本人核实且提供依据时才登记人工结果。只对已由本人解除的限制使用 `--ack-risk`。[恢复、核账和占用说明](INSTALL.md#原页复核和人工恢复)

收尾时给出本地报告路径、当轮确认送达数、待核对或未完成条目和原因。报告另列北京时间今日、本会话和累计统计。历史台账导入、表层缓存、规则统计、按 ID 读岗的入口见[独立工具](INSTALL.md#独立工具)。
