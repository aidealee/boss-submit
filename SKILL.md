---
name: boss-submit
description: 在 Dot 中通过 Chrome 的 Kimi WebBridge 搜索和审核 BOSS 直聘岗位。用户指定 boss-submit，或需要用其本地画像读岗、按授权联系招聘方、修改或恢复已有任务、核对送达或生成报告时使用。
metadata:
  version: "2.3.0"
---

# boss-submit

Dot 主 Agent 解释本轮要求、驱动协调入口并负责实际沟通。所有网页操作均经本技能的 Chrome Kimi WebBridge。使用已连接电脑上的同一安装目录和本轮数据目录，台账按岗位 ID 跨来源、跨会话去重。

## 选择入口

从安装目录运行 `py -3 scripts/serial_loop.py --step <步骤>`。读取返回的 `ok`、`data.next`、`error` 和 `profile_binding`。后续步骤沿用实际绑定的台账与画像。

| 任务 | 入口与所需资料 |
| --- | --- |
| 首次配置或只读读岗 | `setup` 建立画像，`doctor` 核查配置与连接，`probe-read` 核实一个完整 JD 并返回岗位与正文字数，可指定 `--keyword`。[安装、配置与数据目录](INSTALL.md) |
| 开始投递 | 先用 `status` 识别已有断点。首次任务使用 `init`。用户明确结束旧轮后要求重新开始时，沿用原台账目录，以 `init --new-round --additional N` 载入最新画像和计划。需要页面筛选、分档、换词条件、提前投递或并行时，按[本轮计划及审核格式](references/round-plan.md)传入 `--round-plan 文件`。 |
| 本轮要求 N 个真实分身 | 将 N 写入 `subagent_count`，由 Dot 原生启动 N 个独立审核分身，各负责一个页面。主 Agent 按到件顺序合并审核并给空闲分身续派。[派工、续领与汇总](references/dot-workers.md) |
| N 个分身只刷推荐页 | 用 `subagent_count: N` 和 `cross_page_priority.recommendation_only: true`。把本轮求职意向（含城市）和用工类型写入 `page_filters.recommend`。每个分身使用独立标签，逐页核验实际选中项，按岗位 ID 汇总新增。[来源配置与覆盖统计](references/round-plan.md#多个推荐页) |
| 中途改要求、续跑、核账、查看报告 | 先读 `status`。用 `revise-round` 更新整轮要求；单岗补充用 `recheck-job`。用户要求“把已有合格岗位投完再结束”时执行 `drain-approved`，随后 `resume` 接回原名单，按 `next` 发送或核账，最后 `finish`。用户明确终止该轮用 `end-round`，含仍有工单或待核回执的轮次。[修订、故障恢复与独立工具](references/operations.md) |

## 审核与投递

1. 从用户本轮要求提取职责、雇主、地点、薪资、档序、数量与发送条件。核对实际生效的画像和任务范围。验证真实页面时使用只读入口；要求离线时按[离线验证](references/operations.md#离线验证)操作。得到本轮实际沟通授权后才进入发送流程。
2. 按 `next` 推进。推荐页与搜索页分别完成本轮指明的筛选；核实账号、关键词及实际选中控件后绑定最终页面。页面稳定前、身份冲突或详情未读全时，保存证据并列为未完成核查。
3. 默认逐岗读完整 JD。若输出截断，从返回的 `jd_file` 读至末尾。按实际职责、工作对象与交付结果判断语义相近的岗位，按已核实的真实雇主分档。搜索词只用于发现职位。仅当本轮明确授权且名片提供可直接核实的排除证据时，才可以跳过 JD；单列记录依据。
4. 逐岗提交与当前 `jobId` 对应的判断及引文。主 Agent 的审核走 `write-decision → decide`，分身走自己的 `submit`。普通批次核查完再排序。用户要求某些档位随查随发时，将档名写入 `cross_page_priority.immediate_tiers`；要求实际确认数占比严格超过某比例时，同时填写 `confirmed_share`。可投岗按档序逐个放行，额度不足保留。单岗冲突或未读全单列复核。主 Agent 在允许实际沟通且进入发送阶段后，按返回的 `deliver-reviewed --job-id …` 逐岗复核、沟通和核账。只读任务到已审队列即停。
5. 本轮目标只计不同岗位的**新增确认送达**。仅看到点击或回执不明时保留原操作号，先核账。达到目标、用户要求停止、账号变化、登录验证、验证码或平台限制时停止对应操作，不换工具、不绕过限制。

## 修订和收尾

同一任务收到更新时，先停旧条件下的派工和发送。仅替换发生冲突的要求，其他要求继续有效。使用本轮 ID 与 `latest_requirement_revision` 登记修订；已经确认送达的岗位继续计数和去重。待核回执先核账，活动工单按返回步骤撤回。

遇到局部异常，结合错误码、来源、当前岗位与日志选择有依据的恢复动作。保存未完成范围，让仍可执行的来源继续。汇报本轮确认送达数、完成 JD 核查数、暂缓来源、待核回执及本地报告位置。
