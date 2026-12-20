# boss-submit

[简体中文](README.md) / [English](README.en.md)

[![MIT License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](https://github.com/aidealee/boss-submit/pulls)

**boss-submit 2.5.12** is a personal job-search skill for BOSS Zhipin (BOSS 直聘) in Dot. You choose the criteria. The agent reads job descriptions, records evidence for its decisions and contacts recruiters within the scope you authorize. It uses the standard Kimi WebBridge interface in your signed-in Google Chrome profile. The skill is free, ships with its own rules and page instructions, and stores your profile, history, cache, checkpoints and HTML reports locally. Dot records an explicit delivery notice on the current job page. An inconclusive attempt stays pending under its original operation ID while other eligible jobs can proceed. Do not proactively chase an inconclusive attempt or resend it. A previously captured acknowledgement can be recovered locally; a separate receipt investigation must stay bound to the original operation.

## Install and get started

1. Connect your Windows 11 computer to Dot. Make Python 3.9 or later available on that computer. The skill uses the standard library. [Connect a computer to Dot](https://learn.chatgpt.com/docs/dots/computers-and-apps) · [Python for Windows](https://www.python.org/downloads/windows/)
2. Enable the Kimi extension in the Chrome profile where you are signed in to BOSS Zhipin. Follow Kimi’s “Pair with Local Agents” instructions to connect the local WebBridge service, or use your existing connection. [Chrome Web Store](https://chromewebstore.google.com/detail/kimi/fldmhceldgbpfpkbgopacenieobmligc) · [Kimi setup guide](https://www.kimi.ai/help/kimi-browser-extension/kimi-browser-extension-introduction)
3. Choose **Code → Download ZIP** in this repository and extract it. Open PowerShell in the directory containing `install.ps1`, run the command below and note the installation directory it prints.

   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
   ```

Point Dot to `SKILL.md` in the installation directory. Run `py -3 scripts/serial_loop.py --step doctor` there to check the Chrome connection. [Windows installation and upgrades](INSTALL.md#安装) · [Dot setup](INSTALL.md#在-dot-中连接-chrome)

For a first run, ask “Use boss-submit to set up my profile and read one full job description without contacting anyone.” When ready to apply, give the agent the scope and the number of additional confirmed contacts you want. To check or continue an existing run, ask for its status or ask it to resume from the checkpoint. [Profile template](user_profile.example.json)

You can change requirements mid-task. Tell Dot what changed. Earlier instructions still apply wherever they agree with the update. Confirmed contacts stay in the ledger. Dot retains pending receipts by their original operation ID and applies the latest criteria to pending jobs.

## Choose how to review jobs

| Request | What the skill does |
| --- | --- |
| Default review | Read each distinct loaded job in the batch, assess the main duties, then process approved jobs in priority order. |
| Search across sources by priority tier | Start with search terms for the highest tier, revise unopened terms using the jobs reviewed, and optionally inspect recommendations. By default, rank candidates when the planned sources are complete. A round can instead define when to switch search terms and when its pool of reviewed jobs is sufficient to start contacting recruiters. The checkpoint retains the unfinished scope. |
| Search several pages in parallel | Specify the number of pages and the sources for this round. Pages read independently and keep separate checkpoints. One coordinator deduplicates candidates by job ID, ranks them, sends one at a time and verifies receipts. The default is one page. [Configuration (Chinese)](references/round-plan.md#并行页面) |
| Review with native Dot subagents | Request N subagents with one page each. The coordinator accepts completed reviews and refills free slots while other pages continue. It ranks candidates and verifies each contact individually. For immediate tiers, an approved job can be contacted while other agents continue their reviews. [Worker protocol (Chinese)](references/dot-workers.md) |
| Browse recommendations only | Specify the number of concurrent Dot agents and the filters to verify on each recommendation tab. An idle agent can take a fresh feed when its previous one stalls. The coordinator saves unfinished sources, caps replacements for the round and reports distinct job IDs across all feeds. [Configuration (Chinese)](references/round-plan.md#多个推荐页) |
| Optional card exclusions | Skip a description only when verified card fields satisfy an explicit exclusion for this round. Record the evidence separately. Review all other jobs by their actual employer and full duties, including matches expressed in different terms or languages. |
| Contact approved tiers as reviews arrive | Set eligible tiers and an optional strict share of this round’s confirmed deliveries. Held jobs stay queued until credit becomes available. Ask Dot to finish the existing shortlist to stop discovery and resume pending contacts and receipt checks. |
| Contact a specified category immediately | Give the category and its criteria for this run. After reviewing the full description, the skill rechecks the matching job, supporting evidence and contact history, then contacts the recruiter and checks the receipt. Other jobs keep their usual ordering. |

If a search stays blank after bounded retries and the page has no verified end marker, the skill saves the unfinished search and continues with another term. Before opening a replacement, the coordinator saves progress and confirms closure of the retiring task tab. It enforces the round’s page limit, preserves user-owned and explicitly retained tabs, restores shortlisted jobs by source and job ID, and reconciles pending messages by their original operation ID.

A target of N additional deliveries counts distinct jobs with a BOSS message-sent acknowledgement or a manually verified outgoing message. A job already marked as contacted before sending is skipped. If the button changes to “Continue chat” after contact was initiated, the attempt stays pending. Uncertain receipts stay pending for reconciliation. Login challenges, CAPTCHAs and platform limits pause the run. The default data directory is `%USERPROFILE%\.boss-submit`; open `投递汇总.html` there to read the Chinese-language report. [Round plans and usage guide (Chinese)](references/round-plan.md)

The offline benchmark times startup through the first simulated receipt for both coordinators, using identical jobs and review decisions. It also supports uncertain receipts. [Run the benchmark](https://github.com/aidealee/boss-submit/blob/main/benchmarks/native_pipeline.py)

In the optional separated workflow, one executor drives `executor-next` and alone may contact a recruiter after an independent audit. The role rules, exact account and job identity, fixed quotas, no-duplicate protections, and platform limits still apply. Offline fixtures and benchmarks are not live contact validation.

## Core files

| Files | Purpose |
| --- | --- |
| [SKILL.md](SKILL.md) · [coordinator entry point](scripts/serial_loop.py) | Instructions for the executing agent and available steps |
| [round_plan.py](round_plan.py) · [round_revision.py](round_revision.py) · [full_jd.py](full_jd.py) · [tiers.py](tiers.py) | Round configuration and revisions, full-JD review and cross-source ranking |
| [plan.json](plan.json) · [page-ops.js](page-ops.js) · [browser.py](browser.py) | Local selectors, page actions and Chrome WebBridge |
| [rules.json](rules.json) · [policy.py](policy.py) | Screening, salary parsing and decision evidence |
| [workflow.py](workflow.py) · [ledger.py](ledger.py) · [reporting.py](reporting.py) | Scheduling, deduplication, delivery records and reports |
| [Standalone tools](references/operations.md#独立工具) | Read by job ID, collect cards, import history and inspect reports |

The independent implementation is released under the [MIT License](LICENSE). See [third-party notices](THIRD_PARTY_NOTICES.md) for attribution. Contributions are welcome via [pull request](https://github.com/aidealee/boss-submit/pulls).
