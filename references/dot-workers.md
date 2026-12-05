# Dot 原生审核分身

主 Agent 将用户指定的分身数 N 写入计划顶层的 `subagent_count`。N 须为正整数，省略时保留原审核方式。同时提供 `parallel_pages` 时两者必须相等。固定清单需要至少 N 个不同来源，自适应计划可以先用 `set-keywords` 补充起始词。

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
