# Dot 原生审核分身

主 Agent 将用户指定的分身数 N 写入计划顶层的 `subagent_count`。N 须为正整数，省略时保留原审核方式。同时提供 `parallel_pages` 时两者必须相等。仅推荐轮次开局各槽各领一页，停滞的槽可以续领新推荐来源。新来源使用同槽分身和新的工单，其他分身继续各自的审核。搜索或混合轮次按计划提供足够的来源，允许扩词时可用 `set-keywords` 补充。[多推荐页选项](round-plan.md#多个推荐页)

此模式面向 Dot。主 Agent 使用当轮 Dot 实际提供的原生分身工具，核对已启动分身的真实句柄。每个分身须能访问同一台已连接电脑上的技能和本轮数据目录。保持电脑在线、ChatGPT 桌面客户端登录，并保持 Chrome 的 Kimi WebBridge 已连接。无需打开 Work 或 Codex。[Dot 连接本机技能](https://learn.chatgpt.com/docs/dots/computers-and-apps) · [本地任务的连接条件](https://learn.chatgpt.com/docs/enterprise/cloud-local-access)

**首批派工**。主 Agent 执行 `subagent-dispatch`，按 `tickets` 为每个槽并发启动一个 Dot 原生分身。每个分身只拿自己的工单路径、令牌、技能目录和本轮判据。等待结果前，先完成全部启动。主 Agent 能从 Dot 取得运行中分身句柄时，立即把本批 `wave_id` 和每个槽的 `slot`、真实 `agent_id` 写为 `{"wave_id":"…","agents":[…]}`，用 `subagent-register --agents-file 文件` 登记；若有主 Agent 的身份也填写 `parent_id`。

**分身审核与续领**。从安装目录用同一台电脑上的 Python 执行以下步骤。已登记模式中，先用 `identity` 等待登记，拿到自己的 ID 再读页。每次等待支持 0 至 60 秒。

```powershell
py -3 scripts/review_worker.py --ticket "<本槽工单路径>" --lease="<本槽令牌>" --step identity --wait-seconds 15
py -3 scripts/review_worker.py --ticket "<本槽工单路径>" --lease="<本槽令牌>" --agent-id "<返回的 ID>" --step read
```

主 Agent 随查随投时，其他页上的有效工单可继续读页、交卷和续领。若 `read` 或 `submit` 返回 `wait`，保留工单和已有判断，待主 Agent 核账后重试返回的步骤。须取得工单回执后才执行 `next`。若提交结果在返回途中丢失，同一分身可用相同判断取回本槽最近已汇总的原回执。

返回 `review` 时读完 `job` 或 `jd_file`，按返回的规则判断，将决策 JSON 写入 `decision_file`，用同一组身份参数执行 `--step submit`。也可用 `--decision-file -` 从标准输入提交。若读页已经给出完成回执，直接进入续领。读到账号或平台异常并返回异常工单回执时，将原因报告给主 Agent，立即停止页面操作。单岗复核工单只审核指定岗位 ID。其他来源已经交回的审核仍按各自的工单、页签和岗位归档。分身回传的 `receipt` 只用于核实工单，投递计数由主 Agent 核对 BOSS 的消息回执。

分身保持运行，用原工单及身份执行 `--step next --wait-seconds 15`。返回 `assigned` 时使用下发的 `ticket`、`lease` 和 `next`。通常 `next=read`。若同批已触发限制，`reason=record_wave_stop` 与 `next=submit` 要求执行不带决策文件的 `submit`，在本地登记本槽受阻回执；`wait` 时保留原工单，结合 `reason` 等待；等待人工解除平台限制期间仅轮询本地工单，浏览器操作保持暂停。收到 `done` 或 `halted` 时退出并告知主 Agent 原因。若 Dot 仅在分身完成后返回句柄，且支持恢复同一分身，可在首批读岗时省略未知的 ID，向主 Agent 交回工单回执，由主 Agent 汇总时绑定；后续新工单均派给原 ID 并携带 `--agent-id`。无法取得实际句柄或维持、恢复对应分身时报告宿主限制和断点。

**随到随收**。登记成功后，主 Agent 用 `subagent-pump --wave-id 当前标识 --wait-seconds 20` 推进本轮。已有工单可用 `resume` 找回标识。每个分身提交后即可领取同槽新工单，其他分身继续自己的页面。命令在等待期间释放协调锁，最长可服务 60 秒。每次按返回的 `next` 继续，避免反复运行 `status` 生成全量报告。

- 本轮指定 `immediate_tiers` 或可核实的 `immediate_categories` 时，按 `pump` 返回的 `deliver-reviewed --job-id …` 立即处理已交卷且配额允许的岗位。原来源仍由分身使用时等它交回；原任务页已关闭时，协调入口在本轮页面上限内重新定位该岗。其他分身可继续读各自的页面；主 Agent 核账后按 `next` 续派。
- 普通数值开投条件触发时，协调器停止补发，收齐已派工单，再按所有已到结果重新检查条件和档序。未配置提前开投时，仍按原有来源覆盖和排序规则执行。
- 用户给出文字换词或开投条件时，`control_point` 提示主 Agent 结合各来源的产出和新审核现场判断。继续检索就再执行 pump。需要调整时用同一命令加 `--drain`，按返回步骤收齐在途工作，再用既有换词或开投命令登记依据。收回工单保留各来源的未查范围。
- 出现平台停机信号时，停止补派和页面操作，等待已派分身提交受阻记录，按返回的 `next` 处理。已有审批仅在发送阶段由主 Agent 复核。每次 `deliver-reviewed --job-id 岗位ID` 只处理当前排定的一个岗位，回执不明时先核账。

**宿主在分身结束后才返回身份**。首批用真实身份和审核回执生成以下清单，执行 `subagent-join --agents-file 文件`。后续工单如已绑定同一分身，按 `next` 进入滚动调度。对于此前已登记的整批工单，仍可用 `subagent-inbox --wave-id 当前标识` 查看原回执，收齐后保存返回的 `join_manifest` 并执行 join。

```json
{
  "wave_id": "<本批标识>",
  "agents": [
    {"slot": 1, "agent_id": "<宿主返回的分身 ID>", "receipt": "<该分身实际回传的工单回执>"}
  ]
}
```

有工单未完成时继续等待原分身；实际失败或取消时记录槽位、真实 ID、`status`（`failed` 或 `cancelled`）和 `reason`。已续派过的槽还须在失败记录中附上发生失败的当前 `lease`。不得编造身份或回执。未获得全部必需的宿主句柄时保留活动批次，必要时停止已启动的分身，再用 `subagent-cancel --reason 原因` 撤回。重复执行 `resume` 可以找回活动工单。旧工单撤回后不能继续操作页面。已汇总的审核和历史台账保留。
