# boss-submit

[简体中文](README.md) / [English](README.en.md)

[![MIT License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](https://github.com/aidealee/boss-submit/pulls)

**boss-submit 2.5.11** 是在 Dot 中运行的 BOSS 直聘个人求职技能。你给出条件，执行 AI 阅读职位描述、记录匹配依据，并在你授权的范围内联系招聘方。技能通过已登录 Google Chrome 的 Kimi WebBridge 操作页面，画像、岗位缓存、台账、断点和 HTML 报告保存在本机。技能免费使用，规则与页面指令随包提供。

## 安装与首次使用

1. 将 Windows 11 电脑连接到 Dot，确保 Dot 能调用本机 Python 3.9 或以上版本。技能只使用 Python 标准库。[Dot 连接电脑](https://learn.chatgpt.com/docs/dots/computers-and-apps) · [Python for Windows](https://www.python.org/downloads/windows/)
2. 在登录 BOSS 的 Chrome 配置文件启用 Kimi 浏览器扩展，按「搭配 Local Agent」连接本机 WebBridge。已有连接可直接使用。[Chrome 应用商店](https://chromewebstore.google.com/detail/kimi/fldmhceldgbpfpkbgopacenieobmligc) · [Kimi 配置指南](https://www.kimi.com/help/kimi-browser-extension/kimi-browser-extension-introduction)
3. 在仓库选择 **Code → Download ZIP** 并解压。在包含 `install.ps1` 的目录打开 PowerShell，执行下列命令。记下安装器输出的技能目录。

   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
   ```

在 Dot 中使用安装目录里的 `SKILL.md`，从该目录运行 `py -3 scripts/serial_loop.py --step doctor` 核查 Chrome 连接。[Windows 安装与升级](INSTALL.md#安装) · [Dot 配置](INSTALL.md#在-dot-中连接-chrome)

首次可以说「使用 boss-submit，帮我建立求职画像，再只读验证一个岗位的完整 JD」。需要实际投递时，告诉执行 AI 本轮条件和新增确认送达目标。随时可说「查看 boss-submit 进度」或「从上个断点继续」。[画像模板](user_profile.example.json)

同一任务可以中途改要求。告诉 Dot 需要改哪几项，其余条件继续生效。已确认送达的岗位保留在台账中；待核回执先核账，待投岗位按最新条件处理。

## 选择本轮工作方式

| 本轮要求 | 实际流程 |
| --- | --- |
| 默认逐岗读完整 JD | 阅读当前批次已加载的不同岗位，按主要职责判断。整批核查后按优先级处理。 |
| 跨页先搜最高档 | 从本轮高优先级词搜索起步，根据实际 JD 调整未开词，可补查推荐页。默认各来源结束后统一排序。也可按本轮连续核查结果切词，或在已审首档达到本轮门槛时转投，并保留未查范围。 |
| 指定页面并行找岗 | 告知本轮页面数和搜索范围。各页同时读取、分别保存进度，执行 AI 审核完整 JD 后，协调入口按岗位 ID 去重、统一排序并逐个发送和核账。默认单页。[并行页面配置](references/round-plan.md#并行页面) |
| Dot 原生子智能体并行审核 | 说「本轮用 N 个真实子智能体，每人一页」。每个子智能体读取完整 JD，按本轮条件审核并回传。主 Agent 随到随收，给空闲子智能体续派。主 Agent 统一去重、排序和发送。指定即时档位时，有额度且原页可复核的岗位可以先发，其他子智能体继续审核。省略子智能体数量时沿用原方式。[子智能体使用说明](references/dot-workers.md) |
| 只刷多个推荐页 | 说「本轮用 N 个 Dot 子智能体，只刷推荐页。每页确认我指定的求职意向和用工类型，读完整 JD」。N 限定同时使用的页数，换页前先保存进度并确认旧任务页已关闭。一路停滞时可在同一槽补开新推荐页。每页重新核验筛选，按岗位 ID 汇报跨页覆盖。主 Agent 按本轮授权统一投递。[多推荐页配置](references/round-plan.md#多个推荐页) |
| 可选名片快筛 | 只按本人明确授权的名片事实排除，依据单列。其余岗位与所有拟投项仍读完整 JD，按实际雇主和职责审核。 |
| 指定档位随查随发 | 当轮可声明即时档位和按实际确认送达数计算的严格占比。可用额度恢复后继续处理原候选。用户要求投完已有名单时，停止新增检索，恢复后继续核账和发送。 |
| 本轮指定类别立即投递 | 执行 AI 按本人指定的条件核查完整 JD，匹配项复核身份、完整证据和当前平台沟通按钮后先行联系，并核验回执。其他岗位照常排序。 |

跨页搜索遇到持续空白、无法核实页尾的列表时，会保留已审结果，将该词标为未查完并继续其他词。待投岗位按已存来源和岗位 ID 回访，岗位页有明确送达回执时直接记账，缺少回执时保留原操作号并继续其他可投岗位。核账不切换或刷新页面。用户原有页面和明确要求保留的页面均受保护。

使用「本轮新增 N 个」时，每个不同岗位须有 BOSS 的消息已发送提示，或经本人核实本次消息后才计入 N。发送前已显示“已沟通过”的岗位直接跳过。发起沟通后仅看到点击或按钮变为“继续沟通”时保留原操作，等待核账。遇到登录、验证码或平台限制时暂停。默认数据目录为 `%USERPROFILE%\.boss-submit`，可打开其中的 `投递汇总.html` 查看结果。[计划格式和运行说明](references/round-plan.md)

同负载离线基准可比较旧版整批汇总与新版滚动调度，从启动一直计时到首笔模拟送达。包含合成岗位、固定审核结论及回执不明场景。[运行基准](https://github.com/aidealee/boss-submit/blob/main/benchmarks/native_pipeline.py)

独立分工的任务由唯一执行者通过 `executor-next` 接断点，原生独审、候选、配额与平台保护以实际证据为准。当轮固定配额不会因旧未决或浏览器换页被改写。离线回归使用合成任务和模拟 WebBridge，不代表真实投递验证。

## 核心文件

| 文件 | 内容 |
| --- | --- |
| [SKILL.md](SKILL.md) · [协调入口](scripts/serial_loop.py) | 执行 AI 的调用流程和可用步骤 |
| [round_plan.py](round_plan.py) · [round_revision.py](round_revision.py) · [full_jd.py](full_jd.py) · [tiers.py](tiers.py) | 计划与任务修订、完整 JD 核查、跨页排序 |
| [plan.json](plan.json) · [page-ops.js](page-ops.js) · [browser.py](browser.py) | 本地选择器、页面操作和 Chrome WebBridge |
| [rules.json](rules.json) · [policy.py](policy.py) | 筛选、薪资解析和决策取证 |
| [workflow.py](workflow.py) · [ledger.py](ledger.py) · [reporting.py](reporting.py) | 调度、去重、回执和报告 |
| [独立工具](references/operations.md#独立工具) | 按 ID 读岗、缓存、历史导入和统计 |

本项目独立实现采用 [MIT 许可证](LICENSE)。相关项目署名见 [第三方声明](THIRD_PARTY_NOTICES.md)。欢迎提交 [Pull Request](https://github.com/aidealee/boss-submit/pulls)。
