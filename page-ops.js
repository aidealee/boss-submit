// Called by the local WebBridge adapter with a JSON argument; no network or storage APIs.
(function runPageOperation(plan, op, job, browserKind, windowsChromePeer) {
  "use strict";
  const s = plan.selectors, w = plan.words;
  // The two site labels are aliases of the same exact control. Reuse the
  // allowlist for both contact identification and stripping UI from a JD.
  const contactStarts = [...new Set([...w.start, "立刻沟通", "立即沟通"])];
  const plain = x => String(x ?? "").trim();
  const displayNameKey = x => plain(x).replace(/\s+/gu, " ").replace(/(?<=[\u3400-\u9fff]) | (?=[\u3400-\u9fff])/gu, "");
  const compact = x => plain(x).normalize("NFKC").replace(/\s+/g, "").toLowerCase();
  const text = el => plain(el?.innerText);
  const all = (selector, scope = document) => Array.from(scope.querySelectorAll(selector));
  const visible = el => el?.getClientRects().length > 0 && getComputedStyle(el).visibility !== "hidden";
  const first = (selector, scope = document) => all(selector, scope).find(visible);
  const word = (str, terms) => terms.find(term => str.toLowerCase().includes(term.toLowerCase()));
  const exact = (el, terms) => terms.includes(text(el));
  const values = (sel, scope) => all(sel, scope).map(text).filter(Boolean);
  const failure = (error, detail) => ({error, detail});
  if (browserKind !== "chrome" && !(browserKind === "unbranded" && windowsChromePeer === true))
    return failure("bridge_error", "当前页面没有可核实的 Google Chrome 身份标记");
  const path = location.pathname, url = location.href;
  if (plan.urls.verification_paths.some(p => path.toLowerCase().includes(p))) return failure("risk_control", "平台跳转至验证页面：" + path);
  const loginHost = /^(?:login|passport)\.zhipin\.com$/.test(location.hostname);
  if (loginHost || plan.urls.login_paths.some(p => path.toLowerCase().includes(p))) return failure("auth_fail", "平台要求登录：" + path);
  if (location.origin !== "https://" + plan.urls.host) {
    return failure("wrong_landing", "标签页已离开岗位列表：" + location.origin + path);
  }
  // A 2.4.4/2.4.5 checkpoint may still own a temporary inbox tab. On
  // retirement inspect only its platform notices and signed-in account.
  const retiringInbox = op === "inspect" && job.retireLegacyInbox === true &&
    path.replace(/\/$/, "") === "/web/geek/chat";
  const body = retiringInbox ? text(document.body).replace(text(first(".chat-container")), "") : text(document.body);
  const dialogs = all(s.dialog).filter(visible);
  const notices = dialogs.concat(all(s.feedback).filter(visible));
  const notice = (retiringInbox ? notices.filter(el => !el.closest(".im-list,.friend-content")) : notices).map(text).join("\n");
  // A whole-page text match can come from the employer's job description.
  // Account, quota and action checks still see the untouched page. For risk
  // words, exclude only a uniquely located rendered description in a visible
  // job panel. Retain unknown layouts and all actual warning surfaces.
  let riskBody = body;
  if (!retiringInbox && (word(body,w.strong_risk) || word(body,w.weak_risk))) {
    riskBody = "\n" + body + "\n";
    for (const el of all(s.body).filter(visible)) {
      const panel = el.closest(s.panels);
      if (!visible(panel) || panel === el || !document.body.contains(el) ||
          notices.some(node => node.contains(el) || el.contains(node))) continue;
      const prose = text(el);
      if (!prose || prose.split("\n").some(line => w.strong_risk.includes(plain(line)))) continue;
      // Match a complete block, not a substring of a platform alert. If the
      // same block occurs elsewhere too, ownership cannot be distinguished.
      const block = "\n" + prose + "\n";
      const at = riskBody.indexOf(block);
      if (at >= 0 && riskBody.indexOf(block, at + 1) < 0)
        riskBody = riskBody.slice(0, at) + "\n\u0000\n" + riskBody.slice(at + block.length);
    }
  }
  const gate = (!retiringInbox && word(notice,w.strong_risk)) || word(riskBody,w.strong_risk);
  if (gate || first(s.security_frame)) return failure("risk_control", "平台安全验证：" + (gate || "验证框"));
  if (word(body, w.auth) || all(s.login).some(el => visible(el) && /登录|注册/.test(text(el)))) {
    return failure("auth_fail", "平台要求登录或验证登录状态");
  }
  const quotaPattern = /(?:您|你)今天已与\s*(\d+)(?:\s*\/\s*(\d+))?\s*位/;
  const leftPattern = /(?:还剩|剩余)\s*(\d+)\s*次/;
  const quota = body.match(quotaPattern);
  const left = body.match(leftPattern);
  const num = quota ? Number(quota[1]) : null;
  const remaining = left ? Number(left[1]) : null;
  const limitText = word(notice,w.limit_notice) || word(body,w.limit);
  if ((num !== null && num >= plan.limits.fatal) || remaining === 0 || limitText && !quota) {
    return failure("daily_limit", quota?.[0] || left?.[0] || limitText);
  }
  if (quota && ((quota[2] && num >= Number(quota[2])) || limitText)) return failure("comm_limit", quota[0]);
  // One visible modal can match both an outer portal wrapper and its inner
  // dialog selector. Only collapse strictly nested aliases with the same
  // rendered content; independent or conflicting surfaces still block.
  const outer = dialogs.find(d => dialogs.every(other => d.contains(other)));
  const potential = outer && dialogs.every(d => compact(text(d)) === compact(text(outer)) &&
    dialogs.every(other => d.contains(other) || other.contains(d))) ? outer : null;
  const advisoryCounts = potential && text(potential).match(quotaPattern);
  const advisoryLeft = potential && text(potential).match(leftPattern);
  const advisoryButtons = potential ? all(s.dialog_button,potential).filter(el =>
    visible(el) && exact(el,["知道了","好"]) && !el.matches(":disabled,[aria-disabled='true']")) : [];
  const advisory = Boolean(advisoryCounts && advisoryLeft && num === plan.limits.warning &&
    Number(advisoryCounts[1]) === num && remaining > 0 && Number(advisoryLeft[1]) === remaining &&
    num + remaining === plan.limits.fatal &&
    (!advisoryCounts[2] || Number(advisoryCounts[2]) === plan.limits.fatal) && advisoryButtons.length === 1 &&
    (text(advisoryButtons[0]) !== "好" || (num === 120 && remaining === 30)) &&
    !word(text(potential),w.draft.filter(term=>term !== "打招呼")) &&
    !all(s.dialog_button,potential).some(el=>visible(el) && exact(el,w.explicit_send)) &&
    !word(text(potential),w.proof) && !word(text(potential),w.failure) &&
    !all(".zp-start-chat-greet-dialog").some(el => visible(el) && el !== potential && !potential.contains(el)));
  if (quota && notice.includes(quota[0]) && !advisory) return {quota_notice:quota[0],url};
  const weak = (!retiringInbox && word(notice,w.weak_risk)) || word(riskBody,w.weak_risk);
  if (weak) return {weak, url};
  if (retiringInbox) {
    if (advisory) return {quota_notice:quota[0],url};
    const users = new Set(all(".user-nav .nav-figure .label-text").filter(visible).map(text).filter(Boolean));
    return {url, user:users.size === 1 ? [...users][0] : ""};
  }
  const identityOnly = op === "inspect" && job.identityOnly === true;
  const cleanPath = path.replace(/\/$/, "");
  const savedDetail = Boolean(job.savedDetailUrl);
  if (savedDetail) {
    const detailOps = ["detail","expand","inspect_delivery","dismiss","begin","send","stay"];
    const saved = new URL(job.savedDetailUrl);
    if (!detailOps.includes(op) || !job.expectedUser || !job.jobId ||
        saved.origin !== location.origin || saved.pathname !== "/job_detail/"+job.jobId+".html" ||
        path !== saved.pathname || !job.source_url || !plan.urls.paths.includes(new URL(job.source_url).pathname))
      return failure("wrong_landing","独立详情链接、岗位 ID 或当前页与已保存证据不符");
  }
  if (!savedDetail && !plan.urls.paths.includes(cleanPath) && !(identityOnly && ["", "/gongsi"].includes(cleanPath)))
    return failure("wrong_landing","当前专用标签页已离开职位列表："+path);
  const pageKey = (value, normalizeAliases = true) => {
    const address = new URL(value);
    address.hash = "";
    address.pathname = address.pathname.replace(/\/$/,"");
    // Keep query, city and every unknown filter. Ignore only the declared tracking fields.
    for (const key of plan.urls.tracking_query_keys) address.searchParams.delete(key);
    if (normalizeAliases && plan.urls.paths.includes(address.pathname) &&
        ["query","city"].some(key => address.searchParams.getAll(key).some(Boolean))) {
      address.pathname = plan.urls.search_alias_path;
    }
    const fields = [...address.searchParams].sort(([ka,va],[kb,vb]) =>
      ka < kb ? -1 : ka > kb ? 1 : va < vb ? -1 : va > vb ? 1 : 0);
    address.search = new URLSearchParams(fields).toString();
    return address.href;
  };
  const source = pageKey(url);
  if (!savedDetail && ((job.expectedUrl && pageKey(job.expectedUrl)!==source) ||
      (job.source_url && pageKey(job.source_url)!==source))) {
    return failure("wrong_landing", "当前标签页的职位入口、关键词、城市或筛选条件已更改，已停止本步");
  }
  const queries = new URL(url).searchParams.getAll("query");
  const searchInputs = queries.length ? all(s.search_keyword_input).filter(visible) : [];
  if (queries.length > 1 || searchInputs.some(input => input.value !== queries[0]))
    return failure("wrong_landing", "搜索输入框与登记的列表关键词不一致");
  const decode = input => Array.from(plain(input), char => {
    const d = char.codePointAt(0) - plan.salary_decrypt.start_codepoint;
    return plan.salary_decrypt.digits[d] ?? char;
  }).join("");
  const cardId = href => {
    try {
      const address = new URL(href || "", location.href);
      return address.hostname === plan.urls.host ? address.pathname.match(/^\/job_detail\/([^/.]+)(?:\.html)?\/?$/)?.[1] || "" : "";
    } catch { return ""; }
  };
  const viewModel = el => {
    const props = el?.__vue__?.$props ?? el?.__vueParentComponent?.props ?? {};
    return props.data || props.job || props.jobInfo || props.item || el?.__vue__?.$data?.jobInfo || {};
  };
  const unidentified = [];
  const focusId = op === "cards" ? job.focusId : job.jobId;
  const focusTitle = displayNameKey(op === "cards" ? job.focusTitle : job.title);
  const matchesFocus = info => info.jobId === String(focusId) || displayNameKey(info.title) === focusTitle;
  const jobCards = () => {
    const records = [];
    const byId = new Map();
    const unknownRows = new Set();
    for (const el of all(s.cards)) {
      if (!visible(el)) continue;
      const links = el.matches(s.card_link) ? [el, ...all(s.card_link,el)] : all(s.card_link, el);
      const model = viewModel(el);
      const row = el.matches(s.card_wrapper) ? el.querySelector(s.card_inner) || el : el;
      const ids = new Set([model.encryptJobId, el.dataset.encryptJobId, el.dataset.jobId,
        viewModel(row).encryptJobId, row.dataset.encryptJobId, row.dataset.jobId,
        ...links.map(a => cardId(a.href))].filter(Boolean).map(String));
      // Report an observable job row without inventing an ID for a wrapper or ad.
      const noteUnknown = reason => {
        if (!["cards","inspect"].includes(op) || unknownRows.has(row) || row.querySelector(s.cards)) return;
        const title = plain(model.jobName) || text(first(s.card_title,row));
        if (!title && !ids.size && !links.length) return;
        unknownRows.add(row);
        unidentified.push({title, company:plain(model.brandName) || text(first(s.card_company,row)),
          salary:decode(model.salaryDesc || text(first(s.card_salary,row))), observed_ids:[...ids].sort(),
          source_url:source, reason});
      };
      if (ids.size !== 1) {
        noteUnknown(ids.size ? "卡片的岗位编号相互冲突" : "卡片没有可核实的岗位编号");
        continue;
      }
      const [id] = ids;
      const link = links.find(a => cardId(a.href) === id);
      // If nested containers represent exactly the same job, choose its own row.
      const wrappers = byId.get(id) || [];
      if (wrappers.some(other=>other.contains(el) || el.contains(other))) continue;
      const title = plain(model.jobName) || text(first(s.card_title, row)) || text(link).split("\n")[0];
      if (!title) { noteUnknown("卡片没有可核实的岗位名称"); continue; }
      wrappers.push(el);
      byId.set(id, wrappers);
      const identity = {jobId:id, title, page_order:records.length};
      // Count every mounted row and retain every active ID and potential namesake.
      // Only the requested card and competing identities need salary/location/etc.
      if ((focusId && !matchesFocus(identity)) || ["inspect","scroll","restore_list"].includes(op)) {
        records.push({el:row, wrapper:el, info:identity});
        continue;
      }
      const locationText = text(first(s.card_city, row));
      const tags = values(s.card_tags, row);
      const salary = decode(model.salaryDesc || text(first(s.card_salary, row)));
      const city = plain(model.cityName) || locationText.split(/[·\s]/)[0];
      let cardEvidence;
      if (op === "cards" && job.cardEvidence) {
        cardEvidence = {};
        // A recruiter name, an inferred city, a hidden model value or a search term
        // cannot certify an exclusion. Use the mounted card's own displayed facts.
        const employer = text(first(s.card_employer, row));
        const modelEmployer = plain(model.brandName);
        if (employer && (!modelEmployer || employer === modelEmployer)) cardEvidence.company = employer;
        const modelCity = plain(model.cityName);
        if (modelCity && (locationText === modelCity || locationText.startsWith(modelCity + "·"))) cardEvidence.city = modelCity;
        const displayedPay = decode(text(first(s.card_salary, row)));
        if (displayedPay && displayedPay === salary) cardEvidence.salary = displayedPay;
        const labels = new Set([...text(row).split(/[\n·|｜]+/), ...all(s.card_tags, row).filter(visible).map(text)].map(plain));
        for (const [field, raw] of Object.entries({industry:model.brandIndustry, stage:model.brandStageName,
          scale:model.brandScaleName, degree:model.jobDegree, experience:model.jobExperience})) {
          const value = plain(raw);
          if (value && labels.has(value)) cardEvidence[field] = value;
        }
      }
      records.push({el:row, wrapper:el, info:{
        jobId:id, source_url:source, title, salary, company:plain(model.brandName) || text(first(s.card_company, row)),
        city, location:locationText || city, tags, href:link?.getAttribute("href") || "",
        industry:plain(model.brandIndustry), stage:plain(model.brandStageName), scale:plain(model.brandScaleName),
        welfare:Array.isArray(model.welfareList) ? model.welfareList.join("|") : "",
        degree:plain(model.jobDegree), experience:plain(model.jobExperience),
        online:Boolean(model.bossOnline), contact_state:contactControls(all(s.start_chat,row).filter(visible)).state, page_order:records.length, ...(cardEvidence ? {card_evidence:cardEvidence} : {})
      }});
    }
    return records;
  };
  // Resolve the signed-in user's display name from the current document on each operation.
  // A responsive account control may expose its label only on its avatar or mounted component.
  const names = new Set();
  const addName = value => {
    const name = typeof value === "string" ? value.trim() : "";
    if (name && name.length <= 40 && !/[\r\n]|\*{2}|…|\.{3}/.test(name) &&
        !/^(?:登录|注册|登录\s*[\/·]\s*注册|个人中心|个人主页|我|我的|用户|默认|我的头像|用户头像|头像|消息|退出登录)$/.test(name)) names.add(name);
  };
  for (const sel of s.user.split(",").map(v=>v.trim())) {
    // These containers may also contain menus, links or a notification counter.
    if (sel === ".nav-figure" || sel === ".nav-user") continue;
    for (const el of all(sel).filter(visible)) {
      const label = text(el);
      if (sel === ".user-avatar-text" && [...label].length === 1) continue;
      if (!el.closest?.(s.cards) && !el.closest?.(s.panels)) addName(label);
    }
  }
  const accountControls = all(".nav-figure, .nav-user, .header-user, .user-nav, header .user-avatar, #header .user-avatar").filter(visible);
  for (const control of accountControls) {
    for (const el of [control, ...all("img, [aria-label], [data-user-name], [data-account-name]",control).filter(visible)]) {
      addName(el.getAttribute?.("data-account-name"));
      addName(el.getAttribute?.("data-user-name"));
      for (const key of ["aria-label", "title", "alt"]) {
        const label = plain(el.getAttribute?.(key));
        const match = label.match(/^(?:当前账[户号]|用户昵称|昵称|用户名)\s*[：:]\s*(.+)$/) || label.match(/^(.+?)的头像$/);
        if (match) addName(match[1]);
        else if (key === "alt" && el.matches?.(".user-avatar, .nav-figure img, .user-avatar img")) {
          if (!/头像|avatar|profile\s*(?:photo|picture)/i.test(label)) addName(label);
        }
      }
    }
    if (!names.size && control.matches?.(".nav-figure, .nav-user") && !control.childElementCount) addName(text(control));
  }
  if (!names.size) {
    for (const control of [...accountControls, ...all(s.account_header).filter(visible)]) {
      const greeting = text(control).match(/(?:^|\n)\s*(?:你好|欢迎)[，,\s]+([^\n，,。!！]{1,20})(?:[\n，,。!！]|$)/);
      if (greeting) addName(greeting[1]);
      // Only an authenticated user object belonging to a mounted header can attest the name.
      const vm = control.__vue__, vue3 = control.__vueParentComponent;
      for (const props of [vm?.$props, vm?.$data, vue3?.props, vue3?.data]) {
        const user = props?.userInfo;
        const id = user?.encryptUserId || user?.userId || user?.uid;
        if ((typeof id === "string" && id.trim() && id !== "0" || Number.isSafeInteger(id) && id > 0)
            && user.isLogin !== false) {
          addName(user.showName || user.nickName || user.userName || user.name);
        }
      }
    }
  }
  const account = names.size === 1 ? [...names][0] : "";
  if (advisory || job.quotaAdvisoryOnly === true) {
    // The separate dismissal is never an ordinary dialog action, login, security
    // verification, a quota update, or a click on the contact button.
    if (!advisory) return {quota_acknowledged:false};
    if (!job.expectedUser || !account || job.expectedUser !== account)
      return failure(account && job.expectedUser ? "account_mismatch" : "account_unverified",
                     "核实原账号后才能确认沟通次数提醒。");
    const label = text(advisoryButtons[0]);
    if (job.quotaAdvisoryOnly === true && op === "dismiss") {
      const proof = job.quotaAdvisory;
      if (proof?.used !== num || proof?.remaining !== remaining || proof?.url !== url || proof?.label !== label)
        return {quota_acknowledged:false};
      advisoryButtons[0].click();
      return {quota_acknowledged:true};
    }
    return {quota_advisory:{used:num,remaining,url,label}};
  }
  if (savedDetail) {
    if (!account || account !== job.expectedUser)
      return failure(account ? "account_mismatch" : "account_unverified", "独立详情页无法与已核实的列表账号对应");
    return standaloneDetail();
  }
  const city = text(first(s.city));
  if (job.expectedUser && account && account!==job.expectedUser) {
    return failure("account_mismatch","当前 Chrome 登录账号与读取岗位时的账号不一致");
  }
  if ((["begin", "send"].includes(op) && !job.expectedUser) ||
      (job.expectedUser && !account && !["inspect","filter_state"].includes(op))) {
    return failure("account_unverified","当前职位页未提供唯一可核实的登录账号");
  }
  if (identityOnly) return {url, target_url:source, user:account};
  // Resolve a filter by its group and exact accessible label. Job cards and
  // arbitrary links elsewhere on a list cannot act as filter controls.
  const filterContext = () => {
    const roots = all(s.condition_root).filter(visible);
    if (roots.length !== 1 || searchInputs.length !== 1 || !queries[0]) return null;
    const labels = all(s.condition_city, roots[0]).filter(visible);
    const city_code = plain(roots[0].__vue__?.$data?.formData?.city);
    const city_name = labels.length === 1 ? text(labels[0]) : "";
    return city_name && /^[0-9]+$/.test(city_code) ? {city_code,city_name,keyword:queries[0]} : null;
  };
  const conditionControl = (spec, requirements) => {
    const label = value => plain(value).normalize("NFKC").replace(/\s+/gu," ").replace(/:$/,"").trim();
    const facetKey = el => el?.getAttribute("ka")?.match(/^sel-job-(?:rec|search)-([A-Za-z_][A-Za-z0-9_]*)-[^-]+$/)?.[1] || "";
    const controls = all(s.condition_group).filter(group =>
      visible(group) && !group.closest(s.cards) && !group.closest(s.panels) && first(s.condition_trigger, group));
    let groups = controls.filter(group => {
      const trigger = first(s.condition_trigger, group);
      const heading = label(text(first(s.condition_label, trigger)) || text(trigger)).replace(/\s*\(\d+\)$/, "").trim();
      return heading === label(spec.group);
    });
    // The applied filter can replace its placeholder with a selected summary.
    // Match the underlying field of the options only within a single live facet.
    if (!groups.length && spec.query_key) groups = controls.filter(group => {
      const options = all(s.condition_option, group);
      const keys = new Set(options.map(facetKey).filter(Boolean));
      return keys.size === 1 && keys.has(spec.query_key) &&
        options.some(el => label(el.textContent) === label(spec.value) && facetKey(el) === spec.query_key);
    });
    if (!groups.length) return null;
    if (groups.length !== 1) return {state:"ambiguous"};
    const group = groups[0], trigger = first(s.condition_trigger, group);
    const options = all(s.condition_option, group);
    const name = el => label(el.textContent);
    const matches = options.filter(el => name(el) === label(spec.value));
    if (matches.length > 1) return {state:"ambiguous"};
    const option = matches[0];
    const key = facetKey(option);
    if (option && option.matches(s.condition_selected) && (group.matches(s.condition_applied) || visible(option))) {
      const requested = requirements.filter(item => label(item.group) === label(spec.group)).map(item => label(item.value));
      if (options.some(el => el.matches(s.condition_selected) && !requested.includes(name(el)))) return {state:"extra_selected",key};
      return {state:"selected",key};
    }
    if (option && visible(option) && option.getAttribute("aria-disabled") !== "true" && !option.disabled)
      return {state:"available",key,button:option};
    if (!options.some(visible)) {
      // BOSS exposes this menu with CSS :hover. Only return a pointer target
      // when a card-independent selector identifies this exact group header.
      const marker = option?.getAttribute("ka") || "";
      const index = Array.from(group.parentElement?.children || []).indexOf(group) + 1;
      const pointers = [];
      if (/^[\w.-]+$/.test(marker))
        pointers.push(s.condition_group + ':has(' + s.condition_option + '[ka="' + marker + '"]) > ' + s.condition_trigger);
      if (index) pointers.push(s.condition_group + ":nth-child(" + index + ") > " + s.condition_trigger);
      for (const pointer of pointers) {
        const targets = all(pointer);
        if (targets.length === 1 && targets[0] === trigger) return {state:"closed",key,button:trigger,pointer};
      }
      return {state:"closed",key,button:trigger};
    }
    return {state:"missing",key};
  };
  const filterControl = (spec, requirements) => {
    if (!queries.some(Boolean) && w.intent_groups.includes(plain(spec.group)) &&
        path.replace(/\/$/,"") === new URL(plan.urls.recommend).pathname) {
      const groups = all(s.intent_group).filter(el=>visible(el) && !el.closest(s.cards) && !el.closest(s.panels));
      if (groups.length > 1) return {state:"ambiguous"};
      if (groups.length === 1) {
        const group = groups[0];
        const clean = value=>plain(value).normalize("NFKC").replace(/\s*([()])\s*/g,"$1").replace(/\s+/g," ");
        const options = all(s.intent_option,group).filter(visible);
        const matches = options.filter(el=>clean(text(first(s.intent_label,el)))===clean(spec.value));
        if (matches.length !== 1) return {state:matches.length ? "ambiguous" : "missing"};
        const selected = [...options, ...all(s.intent_synthesis,group).filter(visible)].filter(el=>el.matches(".active"));
        if (selected.length > 1) return {state:"ambiguous"};
        if (selected[0]===matches[0]) return {state:"selected"};
        return {state:"available", button:matches[0], intent:true};
      }
    }
    const condition = conditionControl(spec, requirements);
    if (condition) return condition;
    const norm = str => plain(str).replace(/\s+/gu," ").replace(/[：:]$/,"").trim();
    const attr = (el,key) => el.getAttribute(key) || "";
    const labelled = el => [attr(el,"aria-label"),attr(el,"title"),el.labels && [...el.labels].map(text).join(" "),
      attr(el,"aria-labelledby").split(/\s+/).filter(Boolean).map(id=>text(document.getElementById(id))).join(" ")];
    const has = (values,label) => values.some(v=>norm(v)===norm(label));
    const labels = el => [...labelled(el),attr(el,"data-filter-group")];
    const groups = all(s.filter_group+", select").filter(el=>visible(el) && !el.closest(s.cards) && !el.closest(s.panels));
    let matching = groups.filter(el=>has(labels(el),spec.group) ||
      all(s.filter_label,el).some(node=>has([...labelled(node),text(node)],spec.group)));
    if (!matching.length && spec.query_key) {
      matching = groups.filter(el=>{
        const keys=[attr(el,"data-filter-key"),attr(el,"data-query-key"),el.tagName==="SELECT" && el.name];
        const names=[...labels(el),...all(s.filter_label,el).filter(visible).map(text)].filter(Boolean);
        return keys.includes(spec.query_key) && names.every(name=>requirements.some(req=>
          req.group===spec.group && has([name],req.value)));
      });
    }
    const leaves = nodes => nodes.filter(el=>!nodes.some(child=>child!==el && el.contains(child)));
    const scopes = leaves(matching);
    if (!scopes.length) {
      const open = all(s.filter_panel_open).filter(el=>visible(el) && !el.closest(s.cards) && !el.closest(s.panels) &&
        (attr(el,"aria-expanded")==="false" || el.hasAttribute("data-open-filters")));
      if (open.length===1) return {state:"panel_closed",button:open[0]};
    }
    if (scopes.length!==1) return {state:scopes.length ? "ambiguous" : "missing"};
    const scope = scopes[0];
    const trigger = [scope,...all(s.filter_label,scope)].find(el=>visible(el) &&
      has([...labels(el),text(el)],spec.group) &&
      (el.matches("[aria-haspopup],[role='combobox'],button") || el!==scope));
    const refs = [scope,trigger].filter(Boolean).flatMap(el=>[attr(el,"aria-controls"),attr(el,"aria-owns")])
      .flatMap(ids=>ids.split(/\s+/)).filter(Boolean);
    const roots = [scope,...refs.map(id=>document.getElementById(id)).filter(Boolean)];
    const optionNodes = [...new Set(roots.flatMap(el=>all(s.filter_option,el)))].filter(el=>
      !el.closest(s.cards) && !el.closest(s.panels));
    const optionNames = el => [...labelled(el),text(el),el.tagName==="OPTION" ? el.label : ""].filter(Boolean);
    const matchingOptions = optionNodes.filter(el=>has(optionNames(el),spec.value));
    const options = leaves(matchingOptions);
    const picked = el => el.selected===true || el.checked===true || el.matches(s.filter_selected) ||
      (el.tagName==="LABEL" && el.control?.checked===true);
    const summary = all(s.filter_summary,scope).some(el=>visible(el) &&
      has([text(el),attr(el,"data-filter-value")],spec.value));
    if (options.length>1) return {state:"ambiguous"};
    const option = options[0];
    let key = [scope,option,trigger].filter(Boolean).map(el=>attr(el,"data-query-key") ||
      attr(el,"data-filter-key") || (el.tagName==="SELECT" ? el.name : "")).find(Boolean) || "";
    const anchor = option?.closest("a[href]") || matchingOptions.find(el=>el.matches("a[href]"));
    if (!key && anchor && job.filterBase) {
      // An option's own list link can identify its filter field before a human
      // completes the choice. Never learn a key from an unrelated URL drift.
      const href = new URL(anchor.getAttribute("href"),url), base = new URL(job.filterBase);
      if (href.origin===location.origin && plan.urls.paths.includes(href.pathname.replace(/\/$/,""))) {
        const to = new URL(pageKey(href.href)), currentBase = new URL(pageKey(base.href));
        const from = currentBase.searchParams, dest = to.searchParams;
        const keys = [...new Set([...from.keys(),...dest.keys()])].filter(k=>
          JSON.stringify(from.getAll(k))!==JSON.stringify(dest.getAll(k)));
        if (to.pathname===currentBase.pathname && keys.length===1 && !["query","city"].includes(keys[0]) &&
            href.pathname.replace(/\/$/,"")===location.pathname.replace(/\/$/,"")) key=keys[0];
      }
    }
    if (matchingOptions.some(picked) || summary && (!option || !visible(option))) {
      const requested = requirements.filter(item=>item.group===spec.group);
      const extras = leaves(optionNodes.filter(el=>picked(el) && !el.matches(s.filter_apply)))
        .filter(el=>optionNames(el).length && !requested.some(item=>has(optionNames(el),item.value)));
      if (extras.length) return {state:"extra_selected",key};
      const apply = [...new Set(roots.flatMap(el=>all(s.filter_apply,el)))].filter(el=>visible(el) &&
        !el.disabled && attr(el,"aria-disabled")!=="true" && !el.closest(s.cards) && !el.closest(s.panels));
      if (apply.length>1) return {state:"ambiguous",key};
      return apply.length ? {state:"unapplied",key,button:apply[0]} : {state:"selected",key};
    }
    if (option && !option.disabled && attr(option,"aria-disabled")!=="true" &&
        (visible(option) || option.tagName==="OPTION" && visible(option.closest("select")))) {
      return {state:"available",key,button:option};
    }
    if (trigger && attr(trigger,"aria-expanded")!=="true") return {state:"closed",key,button:trigger};
    return {state:"missing",key};
  };
  if (op==="filter_state" || op==="filter_choose" || job.boundFilters?.length) {
    if (job.boundFilters?.length && job.expectedUser && account!==job.expectedUser) {
      return failure("account_unverified","已绑定页面的登录账号未能再次确认");
    }
    const requirements = job.boundFilters || job.filters || [];
    const checks = requirements.map(spec=>filterControl(spec,requirements));
    if (job.boundFilters?.length && checks.some(result=>result.state!=="selected")) {
      return failure("page_filter_unverified","当前页面未能确认本轮已绑定的筛选状态");
    }
    if (op==="filter_state") return {url:pageKey(url,false),target_url:source,user:account,
      filter_context:filterContext(),
      city_code:new URL(url).searchParams.get("city")||"", states:checks.map(({state,key})=>({state,key}))};
    if (op==="filter_choose") {
      if (!account || !job.expectedUser) return failure("account_unverified","操作筛选前未能确认本轮登录账号");
      const ctrl=checks[job.index];
      if (!ctrl || !ctrl.button || ctrl.state!==job.action) return {acted:false};
      if (job.filterContext) {
        const current = filterContext();
        if (!current || ["city_code","city_name","keyword"].some(key => current[key] !== job.filterContext[key]))
          return failure("wrong_landing","点击筛选前，当前城市或搜索框的关键词已改变");
      }
      if (dialogs.some(dialog=>!dialog.contains(ctrl.button))) return failure("page_filter_unverified","筛选界面被对话框遮挡，请核实后恢复");
      if (job.action === "closed" && ctrl.pointer) return {acted:false, pointer:ctrl.pointer};
      const el=ctrl.button;
      const link = el.closest("a[href]");
      const inertIntent = ctrl.intent && link===el && /^javascript:\s*;?\s*$/i.test(link.getAttribute("href"));
      if (link && !inertIntent) {
        const dest=new URL(link.getAttribute("href"),url);
        if (dest.origin!==location.origin || !plan.urls.paths.includes(dest.pathname.replace(/\/$/,"")) ||
            dest.searchParams.get("query")!==new URL(url).searchParams.get("query")) {
          return failure("wrong_landing","筛选链接会离开当前职位入口或关键词");
        }
      }
      if (el.tagName==="OPTION") {
        const select=el.closest("select");
        el.selected=true;
        for (const event of ["input","change"]) select.dispatchEvent(new Event(event,{bubbles:true}));
      } else el.click();
      return {acted:true};
    }
  }
  if (op === "inspect") {
    const identified = jobCards().length;
    return {url:pageKey(url,false),target_url:source,title:document.title,city,city_code:new URL(url).searchParams.get("city")||"",user:account,
      rows:identified + unidentified.length,identified_rows:identified,unidentified_rows:unidentified.length,
      empty:Boolean(first(s.empty) || word(body, w.empty)),remaining,used:num,
      diagnostic:body.length < 200 ? body : ""};
  }
  const cards = jobCards();
  const listScrollRoot = row => {
    let root = row?.parentElement;
    while (root && root !== document.body && !(/(auto|scroll)/.test(getComputedStyle(root).overflowY) && root.scrollHeight > root.clientHeight)) {
      root = root.parentElement;
    }
    return (!root || root === document.body) ? document.scrollingElement : root;
  };
  if (op === "cards") {
    const jobs = cards.map(x=>x.info);
    const result = {jobs:focusId ? jobs.filter(matchesFocus) : jobs, total_rows:cards.length + unidentified.length,
      end:word(body,w.end)||"",virtual:!!first(s.virtual),
      empty:Boolean(first(s.empty) || word(body,w.empty)),remaining,used:num};
    const root = listScrollRoot(cards.at(-1)?.el || first(s.cards));
    // A failed targeted lookup can reconcile a saved queue at this exact scroll
    // position using the IDs already read above. An unidentified row leaves a gap.
    if (focusId && jobs.length && !unidentified.length && !jobs.some(row=>row.jobId===String(focusId))) {
      result.mounted_ids = jobs.map(row=>row.jobId);
    }
    const anchors = [...cards.map(row=>row.el),...all(s.cards).filter(visible)];
    const regions = all(s.list_container).filter(el=>visible(el) && !el.closest(s.panels) &&
      !el.closest(s.cards) && (!anchors.length || anchors.some(row=>el.contains(row))));
    const statusNodes = all(s.list_status).filter(el=>visible(el) && !el.closest(s.cards) && !el.closest(s.panels) &&
      (regions.some(region=>region.contains(el) || region.nextElementSibling===el) ||
       !anchors.length && el.matches(".job-list-empty,.search-no-result")));
    const lineMatches = (node, terms) => text(node).split("\n").some(line=>terms.includes(plain(line)));
    Object.assign(result, {unidentified, account_name:account, source_url:source, position:root.scrollTop,
      at_end:root.scrollTop + root.clientHeight >= root.scrollHeight - 1,
      list_end_verified:statusNodes.some(el=>lineMatches(el,w.end)),
      list_empty_verified:statusNodes.some(el=>el.matches(s.empty) && lineMatches(el,w.empty))});
    return result;
  }
  if (op === "scroll" || op === "restore_list") {
    const row = cards.at(-1)?.el || first(s.cards);
    if (!row && op !== "restore_list") {
      return failure("selector_broken", "列表中没有可用于加载下一批的卡片");
    }
    const scrollRoot = listScrollRoot(row);
    const position = scrollRoot.scrollTop;
    if (op==="restore_list") scrollRoot.scrollTop=job.position;
    else scrollRoot.scrollTop += Math.max(1, Math.floor(scrollRoot.clientHeight * 0.85));
    return {scrolled:true,position};
  }
  const jobId = String(job.jobId);
  const sameId = cards.filter(row => row.info.jobId === jobId);
  if (!sameId.length) return failure("stale_job", "原岗位 ID 已离开当前列表");
  if (sameId.some(row => displayNameKey(row.info.title) !== displayNameKey(job.title) ||
      (job.company && displayNameKey(row.info.company) !== displayNameKey(job.company)))) {
    return failure("job_identity_unverified", "当前卡片的岗位 ID 与标题、公司未能同时核实");
  }
  const target = sameId.find(row => row.info.page_order === job.page_order) || sameId[0];
  if (op === "locate") {
    if (dialogs.length) return failure("selector_broken", "当前有对话框遮挡岗位卡片，需先确认其内容");
    const before = target.el.getBoundingClientRect();
    target.el.scrollIntoView({block:"center",behavior:"instant"});
    const after = target.el.getBoundingClientRect();
    return {moved: before.top !== after.top || before.left !== after.left};
  }
  const titleKey = displayNameKey(target.info.title);
  const titleGroup = cards.filter(row => displayNameKey(row.info.title) === titleKey);
  const duplicateTitle = new Set(titleGroup.map(row => row.info.jobId)).size > 1;
  const panels = all(s.panels).filter(visible);
  const titled = panels.filter(el => displayNameKey(text(first(s.panel_title, el))) === titleKey);
  const scopeWithBody = titled.filter(el => first(s.body, el));
  const scopes = scopeWithBody.length ? scopeWithBody : titled;
  const leaves = scopes.filter(el => !scopes.some(child => child !== el && el.contains(child)));
  function panelIdentity(el) {
    const ids = new Set();
    const add = value => { if (value) ids.add(String(value)); };
    // Nested wrappers can carry the ID above the heading/body. An outgoing sibling
    // must never supply the ID, the employer, or the contact control for this panel.
    for (const wrapper of panels.filter(parent => parent === el || parent.contains(el))) {
      add(viewModel(wrapper).encryptJobId);
      add(wrapper.dataset.encryptJobId);
      add(wrapper.dataset.jobId);
    }
    const title = first(s.panel_title, el);
    const button = first(s.start_chat, el);
    for (const control of [title, button].filter(Boolean)) {
      add(control.dataset.encryptJobId);
      add(control.dataset.jobId);
      add(cardId(control.closest("a")?.href));
    }
    for (const link of all(s.card_link, title)) add(cardId(link.href));
    const company = text(first(s.panel_company, el)) || plain(viewModel(el).brandName);
    return {el, ids, company};
  }
  const identities = leaves.map(panelIdentity);
  const compatible = identities.filter(p => (!p.ids.size || p.ids.size === 1 && p.ids.has(jobId)) &&
    (!p.company || !target.info.company || displayNameKey(p.company) === displayNameKey(target.info.company)));
  const bound = compatible.filter(p => p.ids.has(jobId));
  const pool = bound.length ? bound : compatible;
  const candidate = pool.length === 1 ? pool[0] : null;
  const panel = candidate?.el;
  const panelTitle = panel && text(first(s.panel_title, panel));
  const boss = panel && first(s.panel_boss, panel);
  const bossName = boss && (text(first(s.panel_boss_name, boss)) || text(boss).split("\n")[0]);
  const desc = panel && first(s.body, panel);
  const panelText = text(panel);
  // Custom templates can expose the JD as plain panel text after a section heading.
  // Keep action labels out of the comparison so receipt-button changes are harmless.
  const beforeRelated = values => {
    const index = values.findIndex(line=>/^(?:相似职位|推荐职位)[：:]?$/.test(line.trim()));
    return index < 0 ? values : values.slice(0, index);
  };
  const panelLines = panelText.split("\n").map(plain).filter(Boolean);
  const lines = beforeRelated(panelLines);
  const heading = lines.findIndex(line=>w.jd_headings.includes(line.replace(/[：:]$/,"")));
  const controls = new Set([...contactStarts,...w.contacted,...w.expand,...w.send,...w.stay]);
  const metadata = new Set([target.info.title,target.info.salary,target.info.company,target.info.city,
    target.info.degree,target.info.experience,target.info.location,...target.info.tags].filter(Boolean));
  const content = (heading < 0 ? lines : lines.slice(heading+1)).filter(line=>!controls.has(line));
  let jd = "";
  let descriptionNodes = [];
  if (panel) {
    const primaryText = lines.join("\n");
    const candidates = all(s.body,panel).filter(node=>visible(node) &&
      (lines === panelLines || primaryText.includes(text(node).split("\n").map(plain).filter(Boolean).join("\n"))));
    descriptionNodes = candidates.filter(node=>!candidates.some(parent=>parent!==node && parent.contains(node)));
    const beforeFooter = values => {
      values = beforeRelated(values);
      const lastHeading = values.findLastIndex(line=>w.jd_headings.includes(line.trim().replace(/[：:]$/,"")));
      const end = values.findIndex((line,i)=>i > lastHeading && /^(?:公司介绍|公司信息|工商信息|工作地址)[：:]?$/.test(line.trim()));
      return end < 0 ? values : values.slice(0,end);
    };
    const bodyText = beforeFooter(descriptionNodes.map(text).filter(Boolean).join("\n").split("\n")).join("\n");
    if (heading >= 0) {
      const section = beforeFooter(content);
      jd = section.some(line=>!metadata.has(line) && !w.jd_headings.includes(line.replace(/[：:]$/,""))) ? section.join("\n") : "";
      // Preserve role declarations preceding a heading inside the actual description.
      if (jd && bodyText.includes(jd)) jd = bodyText;
    } else {
      jd = bodyText;
    }
    // Some layouts include the recruiter widget inside the returned description.
    // Remove only its corroborated presence line, leaving the actual JD verbatim.
    const byline = (bossName || "").split("\n");
    if (byline.length === 2 && byline[0] && /^(?:在线|刚刚活跃|今日活跃|本周活跃|本月活跃|\d+天内活跃)$/.test(byline[1]) && target.info.company) {
      const footer = "\n" + bossName + "\n" + target.info.company + " · ";
      if (jd.includes(footer) && jd.indexOf(footer) === jd.lastIndexOf(footer)) {
        jd = jd.replace(footer, () => "\n" + byline[0] + "\n" + target.info.company + " · ");
      }
    }
  }
  if (op === "select") {
    const baseline = {title:panelTitle || "",body:jd || ""};
    if (dialogs.length) return failure("selector_broken", "当前有对话框遮挡岗位卡片，需先确认其内容");
    target.el.click();
    return baseline;
  }
  const panelButtons = panel ? all(s.start_chat,panel).filter(visible) : [];
  // Some templates keep the action bar just outside the detail panel.
  const buttons = all(s.start_chat).filter(visible);
  const outsideButtons = buttons.filter(el=>!el.closest(s.panels) && !el.closest(s.cards));
  const outside = outsideButtons.length === 1 ? outsideButtons[0] : null;
  const outsideIds = new Set([outside?.dataset.encryptJobId, outside?.dataset.jobId, cardId(outside?.getAttribute("href"))]
    .filter(Boolean).map(String));
  const outsideBound = outsideIds.size === 1 && outsideIds.has(jobId);
  const onlyPanel = panel && panels.every(el => el.contains(panel) || panel.contains(el));
  const detailContact = contactControls(panelButtons.length ? panelButtons :
    (outside && (outsideBound || (onlyPanel && !duplicateTitle && !outsideIds.size)) ? [outside] : []));
  const cardStates = new Set(sameId.map(row=>row.info.contact_state).filter(x=>x!=="missing"));
  const cardState = cardStates.size > 1 ? "ambiguous" : ([...cardStates][0] || "missing");
  const panelCompany = candidate?.company;
  const activeIds = new Set(cards.filter(row => [row.el,row.wrapper].some(el => el.matches(s.active_card))).map(row => row.info.jobId));
  const selected = activeIds.size === 1 && activeIds.has(jobId);
  const sameTitle = Boolean(panelTitle && displayNameKey(panelTitle)===titleKey);
  const sameCompany = Boolean(panelCompany && target.info.company && displayNameKey(panelCompany)===displayNameKey(target.info.company));
  const sameEmployer = titleGroup.filter(c => !sameCompany || !c.info.company ||
    displayNameKey(c.info.company)===displayNameKey(target.info.company));
  const matches = new Set(sameEmployer.map(c=>c.info.jobId));
  const reportedPay = panel && compact(decode(text(first(s.panel_salary, panel))));
  const reportedArea = panel && compact(text(first(s.panel_city, panel)));
  // Use values actually displayed in both places. Card fallbacks in the JD
  // output are convenient to the caller but cannot corroborate its identity.
  const matchesArea = info => [info.location, info.city].some(v => compact(v) === reportedArea);
  const surfaceConfirmed = selected && reportedPay && reportedArea && compact(target.info.salary) === reportedPay &&
    matchesArea(target.info) && new Set(sameEmployer.filter(({info}) =>
      (!info.salary || compact(info.salary) === reportedPay) &&
      (!info.location && !info.city || matchesArea(info))).map(row => row.info.jobId)).size === 1;
  const changed = job.before && compact(job.before.body)!==compact(jd);
  let identityBasis = "";
  if (candidate && sameTitle && jd) {
    if (candidate.ids.has(jobId)) identityBasis = "panel_id";
    else if (matches.size === 1) {
      if (sameCompany) identityBasis = "unique_title_company";
      else if (selected) identityBasis = "selected_card";
      else if (changed) identityBasis = "changed_panel";
      else if (job.expectedJD && jd === job.expectedJD) identityBasis = "matching_description";
    }
    else if (surfaceConfirmed) identityBasis = "selected_salary_location";
  }
  const identityUnverified = !identityBasis &&
    (duplicateTitle || identities.length > 1 || compatible.length !== identities.length);
  const verified = Boolean(identityBasis);
  const expandControl = () => all(s.expand,panel).find(el=>visible(el) && exact(el,w.expand));
  const clippedDescription = () => (descriptionNodes.length ? descriptionNodes : [panel]).some(el=>{
    for (let node = el; node; node = node.parentElement) {
      const overflow = getComputedStyle(node).overflowY;
      if (/hidden|clip/.test(overflow) && node.scrollHeight > node.clientHeight + 1) return true;
      if (node === panel || /(auto|scroll)/.test(overflow)) break;
    }
    return false;
  });
  const verifiedFields = () => {
    const rawSalary = text(first(s.panel_salary,panel)) || target.info.salary;
    const tags = values(s.panel_tags,panel);
    return {job_title:panelTitle, company:panelCompany || target.info.company,
      experience:tags.find(t=>/经验|[0-9一二三五十]+年/.test(t))||target.info.experience,
      degree:tags.find(t=>/大专|本科|硕士|博士|中专|学历|高中/.test(t))||target.info.degree,
      salary:rawSalary, salary_decrypted:decode(rawSalary), city:text(first(s.panel_city,panel)) || target.info.city,
      location:target.info.location, industry:target.info.industry, stage:target.info.stage, scale:target.info.scale};
  };
  function receiptRecipient() {
    const ids = new Set();
    for (const row of sameId) {
      for (const node of [row.wrapper, row.el]) {
        const model = viewModel(node);
        if (model.encryptJobId === jobId && model.encryptBossId) ids.add(model.encryptBossId);
      }
    }
    // Some panels expose a more specific ID than the displayed title and employer.
    for (const wrapper of panels.filter(el => panel && (el === panel || el.contains(panel)))) {
      const role = viewModel(wrapper).jobInfo;
      if (role?.encryptId && role.encryptId !== jobId) return "";
      if (role?.encryptId === jobId && role.encryptUserId) ids.add(role.encryptUserId);
    }
    return ids.size === 1 ? [...ids][0] : "";
  }
  function emptyRecommendationShellBesideTools() {
    // The known tools tile is a sibling of the empty loading box, never part
    // of its JD. Use this only for a read's health evidence, not for identity,
    // platform notices, payment controls, approval or contact.
    if (op !== "detail" || panels.length !== 2 || titled.length || dialogs.length || notices.length) return false;
    const frame = panels.find(el=>el.matches("div.job-detail-container"));
    const box = frame && panels.find(el=>el.parentElement === frame && el.matches("div.job-detail-box"));
    if (!box || text(box)) return false;
    const children = Array.from(frame.children).filter(visible);
    const tools = children.find(el=>el !== box && el.matches("div.c-job-tools.job-tools"));
    const loader = Array.from(box.children).filter(visible);
    if (children.length !== 2 || !children.includes(box) || !tools || loader.length !== 1 ||
        !loader[0].matches("div.job-detail-loading") ||
        all([s.panel_title,s.panel_company,s.body,s.start_chat,s.expand].join(","),box).some(visible) ||
        all("iframe,form,dialog,[role='alertdialog'],[aria-modal='true']",frame).some(visible) ||
        [frame,box,tools,loader[0]].some(el=>el.matches("dialog,[role='alertdialog'],[aria-modal='true']"))) return false;
    const offer = text(tools);
    return text(frame) === offer &&
      offer.split("\n").map(plain).filter(Boolean).join("\n") ===
        "求职工具\n升级VIP\n尊享8大特权提升\n求职效率\n去升级";
  }
  // Evidence that the recognized detail surface did not load, not a job or contact verdict.
  // A conflicting/sibling panel or visible descriptions must not support tab rotation.
  const unfilledDetail = (!titled.length && panels.length > 0 && panels.every(el=>!text(el))) ||
    emptyRecommendationShellBesideTools() ||
    (candidate && sameTitle && !identityUnverified && !jd && !descriptionNodes.some(text));
  return operateDetail({detailContact,cardState,verified,identityBasis,identityUnverified,jd,expandControl,clippedDescription,
    receiptRecipient,verifiedFields,availabilityText:text(panel),unfilledDetail,
    metadata:{jd_source:text(desc)?"description":"panel_text",full_text:decode(lines.join("\n")),boss_name:bossName || "",
      boss_title:boss ? text(first(s.panel_boss_title,boss)) || text(boss).split("\n").at(-1) : ""}});

  function standaloneDetail() {
    // The header, hiring company and description are distinct regions. Related vacancies,
    // the employer introduction and sticky duplicate controls cannot attest this position.
    const unique = (selector, scope=document) => {
      const nodes = all(selector,scope).filter(visible);
      return nodes.length === 1 ? nodes[0] : null;
    };
    const banner = unique(".job-banner"), employer = unique(".sider-company");
    const title = banner && text(unique("h1",banner));
    const companyNames = employer && [...new Set(all(".company-info a",employer).filter(visible).map(text).filter(Boolean))];
    const company = companyNames?.length === 1 ? companyNames[0] : "";
    const section = all(".job-detail .job-detail-section").filter(el=>visible(el) &&
      w.jd_headings.includes(text(first("h3",el)).replace(/[：:]$/,"")));
    const panel = section.length === 1 ? section[0] : null;
    const desc = panel && unique(".job-sec-text",panel);
    const jd = text(desc);
    const verified = Boolean(title && company && job.company && displayNameKey(title)===displayNameKey(job.title)
      && displayNameKey(company)===displayNameKey(job.company) && jd);
    const detailContact = contactControls(banner ? all(".btn-startchat",banner).filter(visible) : []);
    const value = (selector,scope) => scope ? text(first(selector,scope)) : "";
    const fact = key => employer ? text(first(".icon-"+key,employer)?.parentElement) : "";
    const rawSalary = value(".salary",banner);
    const fields = {job_title:title,company,salary:rawSalary,salary_decrypted:decode(rawSalary),
      city:value(".text-city",banner),location:value(".location-address",document),experience:value(".text-experiece",banner),
      degree:value(".text-degree",banner),stage:fact("stage"),scale:fact("scale"),industry:fact("industry")};
    const expandControl = () => panel && all(s.expand,panel).find(el=>visible(el) && exact(el,w.expand));
    const clippedDescription = () => {
      if (!desc) return true;
      for (let el=desc;el;el=el.parentElement) {
        if (/hidden|clip/.test(getComputedStyle(el).overflowY) && el.scrollHeight > el.clientHeight+1) return true;
        if (el===panel) break;
      }
      return false;
    };
    return operateDetail({detailContact,cardState:"missing",verified,identityBasis:verified?"saved_link_id_title_company":"",
      identityUnverified:!verified,jd,expandControl,clippedDescription,verifiedFields:()=>fields,
      receiptRecipient:() => {
        const role = viewModel(banner).jobInfo;
        return role && role.encryptId === job.jobId ? role.encryptUserId : "";
      }, availabilityText:text(banner), metadata:{detail_url:location.origin+path,jd_source:"description",
        full_text:[text(banner),text(panel),company].filter(Boolean).join("\n"),
        boss_name:value(".job-boss-info h2",document),boss_title:value(".job-boss-info .boss-info-attr",document)}});
  }

  function contactControls(nodes) {
    const controls = [...new Set(nodes)];
    if (controls.length !== 1) return {state:controls.length ? "ambiguous" : "missing"};
    const button = controls[0];
    const label = text(button);
    const contact = exact(button,w.contacted);
    const start = exact(button,contactStarts);
    const disabled = button.matches(":disabled,[aria-disabled='true']");
    return {button,label,state:contact && !start ? "contacted" :
      start && !contact && !disabled ? "open" : "ambiguous"};
  }

  function operateDetail({detailContact,cardState,verified,identityBasis,identityUnverified,jd,expandControl,clippedDescription,
      receiptRecipient,verifiedFields,availabilityText,metadata,unfilledDetail = false}) {
    const {button,label,state:detailState} = detailContact;
    // Bound evidence only. A card cannot authorize a click on a missing or
    // disputed detail control, and stale disagreeing card/detail never sends.
    const contactState = !verified ? "missing" :
      cardState === "ambiguous" || detailState === "ambiguous" ||
      cardState !== "missing" && detailState !== "missing" && cardState !== detailState ? "ambiguous" :
      detailState === "contacted" || cardState === "contacted" ? "contacted" : detailState;
    const dialogButton = (dialog,words) => all(s.dialog_button,dialog).find(el=>visible(el) && exact(el,words));
    // Nested wrappers of one notice are one surface; two independent notices
    // cannot prove the result of this contact just because one is first.
    const evidenceRoots = notices.filter(n => word(text(n),w.delivery_proof));
    const evidenceSurfaces = [...new Set(evidenceRoots)].filter(n =>
      !evidenceRoots.some(other => other !== n && n.contains(other)));
    const ambiguousReceipt = evidenceSurfaces.length > 1;
    const confirmedProof = evidenceSurfaces.length === 1 ? word(text(evidenceSurfaces[0]),w.delivery_proof) : "";
    const proof = confirmedProof || word(notice,w.proof);
    const sentFailure = word(notice,w.failure);
    const sameReceiptRecipient = () => {
      const witness = job.receiptTarget;
      return Boolean(verified && witness?.jobId === job.jobId && witness.bossId &&
        receiptRecipient() === witness.bossId);
    };
    const stayEl = dialogs.map(d => dialogButton(d,w.stay)).find(Boolean);
    const draft = dialogs.find(d=>word(text(d),w.draft) && !word(text(d),w.proof));
    const sendEl = draft && dialogButton(draft,w.send);
    const unavailable = word(notice,w.terminal_notice) || word(notice + "\n" + availabilityText, w.unavailable);
    const reply = {verified:Boolean(verified), identity_unverified:identityUnverified,
      button:label || "",contact_state:contactState,proof:proof||"", delivery_notice:confirmedProof||"",
      stay:!ambiguousReceipt && !!stayEl, draft:!ambiguousReceipt && !!sendEl,
      failure:sentFailure||"", unavailable:unavailable||"", dialog:dialogs.length,
      ambiguous_receipt:ambiguousReceipt,
      remaining,used:num,snippet:proof && !ambiguousReceipt ? notice.slice(Math.max(0,notice.toLowerCase().indexOf(proof.toLowerCase())-10),
        notice.toLowerCase().indexOf(proof.toLowerCase())+100) : ""};
    // The start-chat widget is mounted outside the detail panel and has no role=dialog.
    // Its body is the user's greeting. Only its own visible heading can attest delivery.
    let greet = null;
    if (["begin","send","inspect_delivery","stay","dismiss"].includes(op)) {
      greet = greetingPopup();
      if (greet) {
        reply.dialog = greet.count;
        reply.proof = greet.title;
        reply.delivery_notice = greet.attributed ? greet.title : "";
        reply.snippet = reply.delivery_notice;
        reply.stay = Boolean(greet.attributed && greet.stay);
        reply.draft = false;
      }
    }
    function greetingPopup() {
      const shown = el => visible(el) && (el.checkVisibility?.({checkOpacity:true,checkVisibilityCSS:true}) ?? true);
      const layers = all(".zp-start-chat-greet-dialog").filter(shown);
      if (!layers.length) return null;
      const layer = layers[0];
      const other = notices.filter(n => !n.contains(layer) && !layer.contains(n));
      const count = layers.length + dialogs.filter(d => other.includes(d)).length;
      const unique = (selector, scope) => {
        const nodes = all(selector,scope).filter(shown);
        return nodes.length === 1 ? nodes[0] : null;
      };
      const heading = text(unique(".zp-start-chat-greet-header h3",layer));
      const title = w.delivery_proof.find(term => compact(heading) === compact(term)) || "";
      const footer = unique(".zp-start-chat-greet-footer",layer);
      const buttons = footer ? all(s.dialog_button,footer).filter(el=>shown(el) && exact(el,w.stay)) : [];
      const unambiguous = count === 1 && !other.some(n => word(text(n),w.delivery_proof));
      const stay = title && unambiguous && buttons.length === 1 ? buttons[0] : null;
      const props = layer.__vue__?.$props || layer.__vueParentComponent?.props;
      const bossId = props?.greetData?.encBossId;
      const witness = job.receiptTarget;
      const recipientBound = Boolean(verified && bossId && witness?.jobId === job.jobId &&
        witness.bossId === bossId && receiptRecipient() === bossId);
      const explicitControl = Boolean(unambiguous && footer &&
        all(s.dialog_button,footer).filter(el=>shown(el) && exact(el,w.explicit_send) &&
          !el.matches(":disabled,[aria-disabled='true']")).length === 1);
      return {count,title,stay,attributed:Boolean(stay && recipientBound),recipientBound,explicitControl};
    }
    if (op==="inspect_delivery") {
      // Bounded diagnostic keys only. Do not retain any greeting, JD, or
      // arbitrary popup text, and never turn these signals into send proofs.
      reply.delivery_observation = {
        surface:greet ? "portaled_greeting" : dialogs.length ? "dialog" : notices.length ? "feedback" : "none",
        signal:greet?.attributed ? "bound_confirmation" : greet?.title ? "unbound_confirmation" :
          greet?.explicitControl ? "unhandled_portaled_confirmation" :
          ambiguousReceipt ? "ambiguous_delivery_notice" :
          sentFailure ? "failure_notice" : confirmedProof ? "delivery_notice" :
          sendEl ? (exact(sendEl,w.explicit_send) ? "explicit_confirmation" : "generic_confirmation") :
          greet || dialogs.length ? "unidentified_dialog" : "none",
        recipient_bound:Boolean(greet?.recipientBound), dialogs:Math.min(reply.dialog,8)
      };
      // Positive health of the currently guarded page, never evidence of
      // delivery. A quiet but wrong/empty/unbound page does not qualify.
      if (!greet && !notices.length && !proof && !sentFailure && !unavailable &&
          job.expectedUser && account === job.expectedUser && job.expectedUrl && !savedDetail &&
          job.expectedJD && jd === job.expectedJD && !expandControl() && !clippedDescription() &&
          sameReceiptRecipient() && ["open","contacted"].includes(contactState))
        reply.quiet_bound_delivery_page = true;
      if (greet?.attributed) reply.receipt_binding = "begin_bound_greeting";
      if (!greet && confirmedProof && !sentFailure && !unavailable && sameReceiptRecipient()) {
        // The old same-page notice is already accepted as a live result. Only
        // an exact notice or sole exact heading may also be journaled for restart.
        const surface = evidenceSurfaces[0];
        const headings = all("h1,h2,h3,h4,[role=heading]",surface).filter(visible);
        if (exact(surface,[confirmedProof]) || headings.length === 1 && exact(headings[0],[confirmedProof]))
          reply.receipt_binding = "begin_bound_same_panel_notice";
      }
      return reply;
    }
    if (op==="dismiss") {
      // Only dismiss identified, benign acknowledgement layers. Never dismiss quotas/verification.
      if (ambiguousReceipt) return {clicked:false,dialog:reply.dialog};
      if (greet) {
        // Before a new attempt a recognized old popup may only be closed in place.
        if (greet.stay) greet.stay.click();
        return {clicked:!!greet.stay, dialog:greet.count};
      }
      const el = dialogs.map(d=>{
        if (word(text(d),w.proof)) return dialogButton(d,w.stay) || dialogButton(d,w.dismiss);
        if (word(text(d),w.draft)) return null;
        return dialogButton(d,w.dismiss.filter(t=>t!=="好"));
      }).find(Boolean);
      if (el) el.click();
      return {clicked:Boolean(el), dialog:dialogs.length};
    }
    if (!verified) {
      if (op === "detail") {
        reply.jd_section_found = Boolean(jd);
        reply.unfilled_detail = Boolean(unfilledDetail && !dialogs.length && !notices.length && !unavailable);
      }
      return Object.assign(reply,{ready:false});
    }
    if (op==="expand") {
      const more = expandControl();
      if (more) more.click();
      return {expanded:!!more};
    }
    if (op==="detail") {
      const details = verifiedFields();
      return {ready:true,jobId:job.jobId,identity_basis:identityBasis,has_more:Boolean(expandControl()),
        source_url:savedDetail ? job.source_url : source,job_title:details.job_title,jd_text:jd,account_name:account,
        jd_section_found:Boolean(jd),jd_clipped:clippedDescription(),contact_state:contactState,...metadata,...details};
    }
    if (job.expectedJD && jd!==job.expectedJD) return failure("stale_job","岗位正文在决策后发生变化，需重新读取和判断");
    if ((op==="begin" || op==="send") && job.approvedFields) {
      const current = verifiedFields();
      if (!Object.entries(job.approvedFields).every(([key,value]) => {
        if (key === "job_title" || key === "company") return displayNameKey(current[key]) === displayNameKey(value);
        return plain(current[key]) === plain(value);
      })) {
        return failure("stale_job","原审批使用的岗位字段已变化，需重新核查");
      }
    }
    if (op==="begin") {
      if (expandControl() || clippedDescription()) {
        return failure("incomplete_jd","沟通前岗位描述已折叠或正文不能读全");
      }
      if (unavailable) return {skipped:true,detail:unavailable};
      if (contactState === "contacted") return {skipped:true, preexisting_contact:true,detail:"该岗位已沟通过"};
      if (contactState !== "open") {
        return failure("contact_state_unverified","当前岗位沟通按钮缺失、不可用或卡片与详情状态冲突，未发送。");
      }
      if (dialogs.length || greet || proof || ambiguousReceipt)
        return failure("selector_broken","沟通按钮被提示遮挡，未发送。");
      const bossId = receiptRecipient();
      button.click();
      return {clicked:true, receiptTarget:bossId ? {jobId:job.jobId,bossId} : null};
    }
    if (op==="send") {
      if (sendEl && contactState === "open" && !greet && !proof && !sentFailure && !ambiguousReceipt) {
        const explicit_send = exact(sendEl,w.explicit_send);
        const exactControls = all(s.dialog_button,draft).filter(el=>visible(el) && exact(el,w.explicit_send) &&
          !el.matches(":disabled,[aria-disabled='true']"));
        const bound_submit_action = Boolean(explicit_send && job.expectedJD && dialogs.length === 1 &&
          exactControls.length === 1 && exactControls[0] === sendEl && sameReceiptRecipient() && !unavailable);
        sendEl.click();
        return {clicked:true,explicit_send,bound_submit_action};
      }
      return {clicked:false};
    }
    if (op==="stay") {
      const el = ambiguousReceipt ? null : greet ? (greet.attributed && greet.stay) : stayEl;
      if (el) el.click();
      return {clicked:!!el};
    }
    return failure("bridge_error","未知本地页面指令");
  }
})
