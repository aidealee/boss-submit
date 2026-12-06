# 修订、恢复与本地工具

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

## 明确结束旧轮与重新开始

用户明确说“结束上一轮”时执行 `end-round`。它撤回未完工单，将来不及核实的发送按原操作号记作待核，并把原断点归档到本地 `ended_rounds/`。正在执行的最后一次只读操作返回 `worker_draining` 时，按返回步骤再尝试。需要人工核查的页面予以保留。

用户随后说“重新开始”时，用同一个 `--work-dir`、最新画像和本轮计划执行 `init --new-round --additional N`。这也适用于用户已在聊天中明确结束，但旧版断点仍显示暂停或派工中的情形。新画像可放在单独的目录，通过 `--profile` 指定。新轮有自己的任务号、页面绑定和新增计数，历史成功及待核操作继续参与去重。日后核实旧回执时，指定原岗位和操作号，确认数归原轮。新轮如需继续，读取 `status` 后使用 `resume`。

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

搜索页暂未提供能证明身份的账号信息时，`account_unverified` 表示当前来源仍待核实。可恢复该页账号控件或由协调入口继续其他已核实来源。明确登录、账号不符或平台验证仍须处理。原验证页已关闭或失去绑定时，在 Chrome 中展示当前已登录的同账号页面。职位列表、BOSS 首页和公司列表可提供身份及平台状态证据；读 JD 时仍须恢复绑定原岗位来源。按返回步骤使用 `resume` 或在人工处理后用 `init --ack-risk` 读取现场，再恢复原来源及其筛选。

### 归档失败记录与查看占用

已明确未送达的定位或连接错误在下轮仍可进入候选。成功、已沟通和职位已下线等结果继续参与去重。曾经点击沟通而送达情况不明的岗位保留待核对状态。用 `status` 查看进度和占用信息。空闲时 `status` 刷新统计和 HTML。已有写入步骤占用时，它读取最近提交的状态。每个审核步骤都保存断点；查看最新汇总时执行 `status`，也可按需单独生成报告。

- `py -3 .\scripts\serial_loop.py --step reset-failed` 将可重试的失败事件先归档到数据目录，再从活动记录中移除。保存归档失败时，中止清理。只有主动指定 `--include-terminal` 才一并清理终止类失败。成功记录和未核实的发送有独立保护。
- `py -3 .\scripts\run_lock.py --info` 显示持有者、步骤和开始时间。进程退出后 Windows 自动释放互斥锁。可用 `--clear` 清理残留的占用说明。
- `py -3 .\scripts\run_lock.py --clear --force` 请求当前版本的持有者在安全边界退出。已发出的沟通优先核对回执，再释放锁。命令返回 `pending` 时可用 `--info` 查看进展。旧版进程没有停止令牌时，需等待它退出。

## 离线验证

从 GitHub 源码根目录运行 `py -3 -B -m unittest discover -s tests -q`。这些用例使用临时台账和模拟页面，覆盖派工、审核、修订、发送和回执的程序逻辑。Dot 原生分身的实际启动需要宿主提供句柄。`probe-read` 会读取真实 Chrome 页面；本轮要求离线时只使用源码测试。

## 独立工具

让 Dot 从安装目录调用以下入口。各工具的 `--help` 列出完整参数。

| 用途 | PowerShell 调用 |
| --- | --- |
| 按当前列表中的岗位 ID 读取详情并保存 | `py -3 scripts/jd_reader.py JOB_ID --output jd.json` |
| 按批采集推荐页并保存进度；缺少页尾证据时返回未完成，下次继续 | `py -3 scripts/recommend_loader.py --batch-size 50`，加 `--reset` 从头采集 |
| 按导出卡片的来源列表读取岗位详情 | `py -3 scripts/jd_reader.py JOB_ID --cards-file cards.json --output jd.json` |
| 导出当前列表卡片及薪资摘要 | `py -3 scripts/surface_cache.py --output cards.json` |
| 查看选词依据、下一个词或重置换词状态 | `py -3 scripts/keyword_evolver.py --action evaluate`，可换成 `next-keyword` 或 `reset` |
| 合并指定目录的旧版双台账，可重复执行 | `py -3 scripts/serial_loop.py --step import-history --source-dir .\old-data` |
| 查看统一统计、选择进度源并生成报告 | `py -3 scripts/stats_core.py`。`py -3 scripts/report_builder.py --progress stream_progress.json --output report.html` |
| 诊断规则、环境与当前职位页 | `py -3 scripts/selfcheck.py`。`py -3 scripts/env_check.py --snapshot page.json --screenshot page.png` |

这些工具用于采集、阅读、诊断或管理本地记录。实际沟通统一经过串行入口的完整 JD 审核、去重、发送前复核和回执登记。
