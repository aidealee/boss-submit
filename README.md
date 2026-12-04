# boss-submit

[简体中文](README.md) / [English](README.en.md)

[![MIT License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](https://github.com/aidealee/boss-submit/pulls)

**boss-submit 1.7.0** 是一款在 Windows 11 上通过 WorkBuddy 使用的 BOSS 直聘求职 Skill。你设定岗位方向、工作地范围、薪资和累计成功目标，WorkBuddy 逐条阅读职位描述，给出筛选理由。你确认本次任务后，它通过 Chrome 中的 Kimi WebBridge 向符合条件的岗位发起沟通。报告记录每次岗位沟通的证据，区分页面确认和已观测到的发送点击。

## 安装

1. 在 Windows 11 上安装 WorkBuddy 桌面端并登录。使用 WorkBuddy 自带的 Python 3.9 或更高版本，或安装同版本要求的 Windows Python 并让 `python.exe` 在命令行可用。Skill 只依赖 Python 标准库。[WorkBuddy 官网](https://www.workbuddy.cn/) · [Python for Windows](https://www.python.org/downloads/windows/)
2. 在平时登录 BOSS 直聘的 Google Chrome 配置文件中启用 **Kimi 浏览器扩展（原 Kimi WebBridge）**，并登录 BOSS 直聘。首次配置时，从 Chrome 应用商店安装扩展，按 Kimi 官方指南的 Windows「搭配 Local Agent」步骤连接本机服务。已有本机服务可直接复用，确认连接的是当前求职账号所在的 Chrome 配置文件。Skill 只调用 WebBridge 普通接口，CDP 由现有扩展在内部管理。[Chrome 应用商店](https://chromewebstore.google.com/detail/kimi/fldmhceldgbpfpkbgopacenieobmligc) · [Kimi 配置指南](https://www.kimi.com/help/kimi-browser-extension/kimi-browser-extension-introduction)
3. 在本仓库选择 **Code → Download ZIP**，解压后进入含有 `install.ps1` 的目录，在 PowerShell 中运行以下命令。

   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
   ```

安装目录是 `%USERPROFILE%\.workbuddy\skills\boss-submit`。安装后打开新的 WorkBuddy 对话。若技能还未出现在列表中，重启 WorkBuddy 再打开新对话。

Dot 中可从技能目录用 `python3 scripts/serial_loop.py --step doctor` 核验已连接的 Chrome WebBridge。配置说明见 [Dot 连接方式](INSTALL.md#在-dot-中连接-chrome)。

## 第一次使用

> 使用 boss-submit，帮我建立求职画像。

填写搜索词、期望月薪下限（千元）和累计成功目标，可补充经历、同权求职方向、公司黑名单及兼职偏好。工作地不限时将 `location_mode` 设为 `any`。限定城市时设为 `target_city` 并填写城市名；如需限定关键词搜索，再填写该城市在 BOSS 网址中的九位城市码。推荐页可保留界面中选中的求职意向。限定工作地时，Skill 依据岗位自身的卡片和 JD 判断。[画像模板](user_profile.example.json)

本轮单独使用一份画像时，把它的路径告诉 WorkBuddy；原数据目录继续保存历史和去重记录。可用 `doctor` 查看输出顶层的 `profile_binding`，核对实际读取的文件、SHA-256 和生效的地点范围。上轮因城市不符暂停时，按本轮配置恢复即可重新核验页面。[配置与数据](INSTALL.md#配置与数据)

| 目的 | 在 WorkBuddy 中输入 |
| --- | --- |
| 确认 Chrome 能读取岗位 | 使用 boss-submit，只读核对一个岗位的卡片和完整 JD。 |
| 仅本轮不限工作地点 | 使用 boss-submit，本轮不限地点，沿用原台账，只读核对一条岗位。 |
| 整批先读完整 JD | 使用 boss-submit，本轮先读完整 JD，再筛选。 |
| 跨页优先找最高档 | 使用 boss-submit，按我本轮给出的档位和目标，从最高档关键词先搜，依据 JD 调词，推荐页补充。 |
| 开始实际沟通 | 使用 boss-submit，按我的画像开始今天的投递。 |
| 本轮新增确认送达 N 个 | 使用 boss-submit，再投 N 个。按本轮确认回执计数，沿用原画像与历史去重。 |
| 查看进度 | 查看 boss-submit 今天的进度。 |
| 继续已有任务 | 使用 boss-submit，从上次断点继续。 |
| 结束并查看报告 | 结束本次 boss-submit 任务，生成 HTML 汇报。 |

## 如何筛选和记录

- **普通模式找岗位。** 从推荐页开始，按列表顺序分批处理。每个页面搜完后，先取未试的预设词，再根据成功记录及画像生成新词。配置多个同权方向时，分别跟踪各方向的关键词覆盖和投递数。
- **先读完整 JD，再筛选（可选）。** 本轮用 `init --screening-mode full_jd_first` 开启，也可在画像设置 `"screening_mode": "full_jd_first"`。推荐页和关键词页逐个核查本批已加载的不同岗位，读完 JD 后按主要职责判断，普通完整 JD 模式在整批核查完成后按优先级投递。报告单列身份无法核实或未读完整的岗位及原因。
- **按本轮要求绑定页面。** 推荐页和关键词页可分别指定筛选组和选项。进入页面后，技能核对账号、标签页和关键词，确认所需筛选已经选中，再绑定最终列表网址。
- **跨页按档投递（可选）。** 给出本轮的方向、各档依据、档位顺序和新增确认送达目标。WorkBuddy 从最高档的起始词直接搜索，根据实际 JD 增补、替换或调整待搜词，推荐页作为补充。各来源按岗位 ID 去重。所有来源都已查完且本轮检索结束后，候选统一排序，从最高档开始投递。当前档受阻或有合格岗位尚未确认送达时暂停，达到本轮目标即停。[运行计划与调词方法](INSTALL.md#本轮页面筛选和跨页分档)
- **默认读岗流程。** 先用卡片信息排除明确不符的职位，再对其余岗位逐条读完整 JD。WorkBuddy 从当前岗位原文提取主要职能、薪资和方向的依据，限定工作地时还会核实实际岗位地址，并结合猎头、匿名雇主、保险和兼职等偏好作出判断。
- **区分实习与兼职。** 日薪卡片未说明用工性质时，先读完整 JD。JD 首行的实习岗位名、正文中明确的实习性质或实习补贴，都可作为审核依据。仅有日薪或过往实习经历要求时保留原限制。明确兼职的岗位按画像中的兼职条件审核。
- **核对送达。** 发送前再次核对岗位 ID，发送后检查页面回执。已沟通的岗位跨会话去重。结果不明的操作保留为待核对，待你查看原沟通记录后结算。遇到登录验证、验证码、平台限制或沟通限额时，流程暂停并保存断点。
- **查看报告。** 本机 HTML 报告区分今日、当前会话和累计结果，列出成功、失败、跳过、排除和待核对的岗位、原因及回执。今日按北京时间计算。字段 `daily_target` 按工作目录累计去重成功数停止，当日沟通上限单独计算。

画像、缓存、SQLite 台账、断点和 `投递汇总.html` 默认保存在 `%USERPROFILE%\.boss-submit`。可在启动 WorkBuddy 前用 `BOSS_WORK_DIR` 指定其他数据目录。Skill 免费使用，浏览器操作和筛选规则随包安装，无需激活码或付费指令服务。更新、迁移和中断恢复详见 [Windows 使用说明](INSTALL.md)。

## 核心文件

| 文件 | 用途 |
| --- | --- |
| [SKILL.md](SKILL.md) · [serial_loop.py](scripts/serial_loop.py) | WorkBuddy 调用说明与逐步执行入口 |
| [plan.json](plan.json) · [page-ops.js](page-ops.js) · [browser.py](browser.py) | 本地页面选择器、操作时序、页面动作与 Chrome WebBridge 连接 |
| [rules.json](rules.json) · [policy.py](policy.py) · [画像模板](user_profile.example.json) | 筛选规则、薪资解析、判断依据与个人偏好 |
| [独立工具](scripts/) · [使用说明](INSTALL.md#独立工具) | 按 ID 读岗、分批采集、离线初筛、读取旧台账、预审批批执行及指定报告输出 |
| [workflow.py](workflow.py) · [ledger.py](ledger.py) · [reporting.py](reporting.py) | 任务调度、岗位记录与 HTML 汇报 |

本项目的自有代码按 [MIT License](LICENSE) 发布，相关项目及署名见[第三方说明](THIRD_PARTY_NOTICES.md)。欢迎通过 [Pull Request](https://github.com/aidealee/boss-submit/pulls) 提交改进。
