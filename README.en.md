# boss-submit

[简体中文](README.md) / [English](README.en.md)

[![MIT License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](https://github.com/aidealee/boss-submit/pulls)

**boss-submit 1.7.0** is a WorkBuddy skill for job seekers on BOSS Zhipin (BOSS 直聘) using Windows 11. You choose the roles, work locations, minimum salary and cumulative success target. WorkBuddy reads job descriptions one at a time and records why each vacancy fits or falls outside your criteria. Once you confirm the scope, it contacts matching employers through Kimi WebBridge in Chrome. Each contact records its basis, including a site acknowledgement or a completed click on the send button.

## Install

1. Install the WorkBuddy desktop app on Windows 11 and sign in. Use WorkBuddy’s bundled Python if it is version 3.9 or later, or install Python 3.9+ for Windows with `python.exe` on your PATH. The skill uses the Python standard library. [WorkBuddy](https://www.workbuddy.cn/) · [Python for Windows](https://www.python.org/downloads/windows/)
2. Enable **Kimi Browser Extension (formerly Kimi WebBridge)** in the Google Chrome profile you use for BOSS Zhipin, and sign in to the job site. For a first installation, get the extension from the Chrome Web Store and follow the Windows instructions under “Pair with Local Agents” in Kimi’s guide to connect its local service. You can reuse an existing local service by connecting the Chrome profile where you use your job seeker account. The skill uses only the standard WebBridge interface. The extension manages its own CDP use internally. [Chrome Web Store](https://chromewebstore.google.com/detail/kimi/fldmhceldgbpfpkbgopacenieobmligc) · [Kimi setup guide](https://www.kimi.ai/help/kimi-browser-extension/kimi-browser-extension-introduction)
3. Choose **Code → Download ZIP** in this repository. Extract the archive, open PowerShell in the directory that contains `install.ps1`, and run the following command.

   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
   ```

The installer places the skill in `%USERPROFILE%\.workbuddy\skills\boss-submit`. Open a new WorkBuddy conversation. If the skill still does not appear, restart WorkBuddy and open a new conversation.

In Dot, run `python3 scripts/serial_loop.py --step doctor` from the skill directory to verify the connected Chrome browser. The skill can read the browser brand through WebBridge when host processes are inaccessible. [Dot connection guide (Chinese)](INSTALL.md#在-dot-中连接-chrome)

## First use

> Use boss-submit to set up my job search profile.

Enter your search terms, minimum monthly salary (in thousands of yuan) and cumulative target. You can also specify experience, equally important career directions, employers to exclude and conditions for part-time work. Set `location_mode` to `any` to consider jobs in all locations. To screen by a specific work city, use `target_city` for the mode and fill in the city name. To restrict keyword searches to that city, supply its nine-digit code from the BOSS URL. The skill checks work locations against the listing and full job description. A saved recommendation preference can stay selected during a nationwide search. [Profile template](user_profile.example.json)

If a run has its own profile, give WorkBuddy the file path and keep the data directory that holds your contact history. The top-level `profile_binding` in the `doctor` output identifies the profile it loaded, its SHA-256 and the effective location mode. To recover from an earlier city mismatch, resume with the current profile and let the skill check the page again. [Configuration and data (Chinese)](INSTALL.md#配置与数据)

| Goal | Ask WorkBuddy |
| --- | --- |
| Check that Chrome can read a vacancy | Use boss-submit to read one job card and its full description without contacting the employer. |
| Consider any location for this run | Use boss-submit to read one vacancy in any location this time. Keep the existing contact history. |
| Review each full JD before screening | Use boss-submit to read every full job description in this batch before screening. |
| Search for the highest tier first | Use boss-submit with my tiers and target for this run. Start with the highest-tier terms, refine them using full job descriptions, and use recommendations as a supplement. |
| Start contacting employers | Use boss-submit to start today’s applications using my profile. |
| Check progress | Show today’s boss-submit progress. |
| Request additional confirmed contacts | Use boss-submit to reach the additional contact target given for this run. The round starts at zero and keeps the existing profile and contact history. |
| Continue an existing run | Resume boss-submit from the last checkpoint. |
| Finish and read the report | Finish this boss-submit run and generate the HTML report. |

## How it selects and tracks jobs

For this run, use `init --screening-mode full_jd_first` to review every distinct loaded vacancy on recommendation and search pages. To save this preference, set `"screening_mode": "full_jd_first"` in the profile. WorkBuddy compares the role’s main duties with your profile after reading the full description. In ordinary full-JD mode, approved jobs are contacted in priority order once the batch review is complete. The report lists vacancies whose identity or full description could not be verified, with the reason for each. The default `card_first` mode keeps the existing card screening workflow.

A run can request separate filter groups and options for the recommendation page and keyword pages. The skill verifies the account, tab, keyword and selected controls before binding the resulting list URL.

For cross-page priority tiers, give the agent your criteria, tier order and confirmed-delivery target for this run. It opens a keyword search for the highest tier first. As it reads full job descriptions, it can add, replace or reorder pending terms and return to an unfinished source. Recommendations supplement the search by default. The skill deduplicates jobs across sources. Once all sources have reached a verified end and the agent closes discovery, it ranks the candidates together and processes the highest tier first. An unresolved review or an eligible job awaiting confirmed delivery holds the affected tier. Reaching the run target ends the round. [Round plan and keyword controls (Chinese)](INSTALL.md#本轮页面筛选和跨页分档)

- **Find vacancies in ordinary mode.** The skill starts with recommendations and processes listings in batches, in page order. After exhausting a page, WorkBuddy uses the titles and duties of jobs where a greeting was delivered, together with your profile, to choose the next search term. For equally important career directions, it tracks keyword coverage and applications separately.
- **Read vacancies in the default mode.** Listing cards identify clear exclusions. WorkBuddy reads the full description of each remaining vacancy, cites evidence for duties, pay and career direction, checks the vacancy’s work address when you specify a city, and applies your preferences for recruiters, anonymous employers, insurance and part-time work.
- **Distinguish internships from part-time jobs.** When a card quotes daily pay without identifying the employment type, the skill reads the full job description. A position heading on the first line of the description can identify an internship, as can a role declaration or an internship stipend. Daily pay alone or a request for previous internship experience leaves the usual restrictions in place. Explicitly part-time roles follow the part-time criteria.
- **Confirm delivery.** The skill checks the job ID before contact and looks for a receipt on the page afterward. It remembers previous contacts across runs. An uncertain outcome stays pending until you check the original conversation. Login challenges, CAPTCHAs, platform restrictions and contact limits pause the run and preserve the checkpoint.
- **Review results.** The local HTML report shows results for today (Beijing time), the current session and the full history. The `daily_target` setting uses distinct successful jobs across the data directory. The platform’s daily contact cap is checked separately. It lists delivered greetings, failures, skips, exclusions and pending outcomes with their recorded reasons and receipts.

The profile, cache, SQLite records, checkpoints and Chinese-language HTML report (`投递汇总.html`) live in `%USERPROFILE%\.boss-submit` by default. To use another data directory, set `BOSS_WORK_DIR` before starting WorkBuddy. The skill is free to use. Its browser actions and filtering rules ship with it and require no activation code or paid instruction service. The [Windows guide (Chinese)](INSTALL.md) covers upgrades, data migration and recovery.

## Core files

| Files | Purpose |
| --- | --- |
| [SKILL.md](SKILL.md) · [serial_loop.py](scripts/serial_loop.py) | WorkBuddy instructions and command entry point |
| [plan.json](plan.json) · [page-ops.js](page-ops.js) · [browser.py](browser.py) | Local selectors, timing, page actions and Chrome WebBridge connection |
| [rules.json](rules.json) · [policy.py](policy.py) · [profile template](user_profile.example.json) | Filtering rules, salary parsing, decision criteria and preferences |
| [Standalone tools](scripts/) · [Usage guide](INSTALL.md#独立工具) | Read a job by ID, collect batches, screen offline, import historical records, process preapproved jobs and choose a report destination |
| [workflow.py](workflow.py) · [ledger.py](ledger.py) · [reporting.py](reporting.py) | Task scheduling, job records and HTML reporting |

Original project code is available under the [MIT License](LICENSE). See the [third-party notices](THIRD_PARTY_NOTICES.md) for related projects and attribution. Contributions are welcome via [pull request](https://github.com/aidealee/boss-submit/pulls).
