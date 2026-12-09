// Read only the signed-in user's BOSS chat UI. The only clicks select conversation rows.
(function chatReceipt(plan, op, attempt, browserKind, windowsChromePeer) {
  "use strict";
  const fail = (error, detail) => ({error, detail});
  const text = node => String(node?.innerText || "").trim();
  const visible = node => node && node.getClientRects().length > 0 && getComputedStyle(node).visibility !== "hidden";
  const shown = (scope, selector) => Array.from(scope.querySelectorAll(selector)).filter(visible);
  const single = (scope, selector) => {
    const items = shown(scope,selector);
    return items.length === 1 ? items[0] : null;
  };
  const nameKey = value => String(value || "").trim().replace(/\s+/gu, " ")
    .replace(/(?<=[\u3400-\u9fff]) | (?=[\u3400-\u9fff])/gu, "");
  const same = (a,b) => Boolean(nameKey(a)) && nameKey(a) === nameKey(b);
  const props = el => el?.__vue__?.$props || el?.__vueParentComponent?.props || {};
  const stableId = value => typeof value === "string" && value.trim() !== "" ? value :
    Number.isSafeInteger(value) && value > 0 ? String(value) : "";
  const epoch = value => Number.isSafeInteger(value) && value >= 1e12 && value < 1e13 ? value : 0;
  const matchWord = (value, words) => words.some(word => value.toLowerCase().includes(word.toLowerCase()));

  if (browserKind !== "chrome" && !(browserKind === "unbranded" && windowsChromePeer === true))
    return fail("bridge_error","消息页缺少当前 Chrome 身份见证");
  const url = new URL(location.href);
  if (plan.urls.verification_paths.some(path => url.pathname.toLowerCase().includes(path)))
    return fail("risk_control","消息页跳转平台验证");
  if (/^(?:login|passport)\.zhipin\.com$/.test(url.hostname) ||
      plan.urls.login_paths.some(path => url.pathname.toLowerCase().includes(path)))
    return fail("auth_fail","消息页要求重新登录");
  if (url.origin !== "https://" + plan.urls.host || url.pathname.replace(/\/$/,"") !== "/web/geek/chat")
    return fail("wrong_landing","当前标签未停在 BOSS 消息页");

  const s = plan.selectors, w = plan.words;
  const root = single(document, ".chat-container");
  // Exclude recruiter-authored messages and conversation previews from platform notices.
  const outsideChat = root ? text(document.body).replace(text(root),"") : text(document.body);
  const notice = shown(document, s.dialog + "," + s.feedback).filter(e => !e.closest(".im-list,.friend-content")).map(text).join("\n");
  const safety = outsideChat + "\n" + notice;
  if (shown(document, s.security_frame).length || matchWord(safety,w.strong_risk))
    return fail("risk_control","消息页出现平台安全验证");
  if (matchWord(safety,w.auth) || shown(document,s.login).some(e => /登录|注册/.test(text(e))))
    return fail("auth_fail","消息页要求登录");
  const quota = safety.match(/(?:您|你)今天已与\s*(\d+)(?:\s*\/\s*(\d+))?\s*位/);
  if (/(?:还剩|剩余)\s*0\s*次/.test(safety) || (quota && Number(quota[1]) >= plan.limits.fatal) ||
      (!quota && matchWord(safety,w.limit))) return fail("daily_limit","消息页提示当日沟通上限");
  if (matchWord(notice,w.limit_notice) || (quota && quota[2] && Number(quota[1]) >= Number(quota[2])))
    return fail("comm_limit","消息页提示平台沟通限制");
  if (matchWord(safety,w.weak_risk)) return fail("risk_control","消息页出现平台限制提示");

  const users = new Set(shown(document,".user-nav .nav-figure .label-text").map(text).filter(Boolean));
  if (!users.size || !root) return {status:"loading"};
  if (users.size !== 1 || !attempt.account_name || !users.has(attempt.account_name))
    return fail("account_mismatch","消息页账号与原发送记录不一致");
  const account = attempt.account_name;
  if (op === "guard") return {status:"ready",account};
  const scroller = single(root,".chat-user .user-list-content");
  if (!scroller) return {status:"loading"};
  const jobId = stableId(attempt.jobId), title = attempt.title || attempt.job_title, company = attempt.company;
  const peer = String(attempt.boss_name || "").split(/\r?\n/)[0].trim();
  if (!jobId || !title || !company || !peer) return {status:"unverified"};

  const searchBy = attempt.search_by;
  const query = searchBy==="company" ? company : searchBy==="peer" ? peer : "";
  const control = single(root,".chat-user .boss-search-top");
  const input = control && single(control,".boss-search-container input.boss-search-input");
  if (op==="search") {
    if (!query || !input || !/搜索.*联系人/.test(input.placeholder)) return {status:"unverified"};
    if (input.value!==query) {
      input.focus();
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value").set.call(input,query);
      input.dispatchEvent(new Event("input",{bubbles:true}));
    }
    return {status:"searching"};
  }

  const listRows = () => shown(scroller,".friend-content").map(el => {
    // Read the backing props of this particular rendered row, not the store or virtual list's data source.
    const source = props(el.parentElement).source || {};
    const identity = single(el,".title-box .name-box");
    const labels = identity ? Array.from(identity.children).filter(x=>x.tagName==="SPAN" && visible(x)) : [];
    const name = text(identity && single(identity,".name-text"));
    const firm = labels.length >= 2 ? text(labels[1]) : "";
    return {el,source,key:stableId(source.uniqueId),peerId:stableId(source.friendId),
      role:stableId(source.encryptJobId),index:props(el.closest("li")).index,
      anchored:same(name,source.name) && same(firm,source.brandName),
      matches:same(name,peer) && same(firm,company)};
  });

  function searchRows() {
    const model = control?.__vue__?.$data;
    if (!input || input.value!==query || !model || model.content!==query || model.loading!==false ||
        model.firstLoadingEnd!==true) return null;
    const result = single(control,".boss-search-result");
    if (!result) return null;
    // The contact search renders a separate list. Bind each displayed result to its own
    // row at the same position; do not search a cached model or unrendered conversations.
    const lis = Array.from(result.querySelectorAll(".search-ul > .search-list"));
    if (!lis.length && !single(result,".no-search-data")) return null;
    return lis.flatMap((el,index) => {
      if (!visible(el)) return [];
      const source = model.searchList?.[index] || {};
      const name=text(single(el,".boss-name")), firm=text(single(el,".company-name"));
      const heading=text(single(el,".job-city"));
      return [{el,source,key:stableId(source.uniqueId),peerId:stableId(source.friendId),
        role:stableId(source.encryptJobId),index,anchored:same(name,source.name) && same(firm,source.brandName) &&
          same(heading,source.jobName),matches:same(name,peer) && same(firm,company) && same(heading,title)}];
    });
  }

  // A search result can open a thread outside the current virtual window. Its mounted
  // position header identifies the selected job and recipient independently of either list.
  if (op==="messages") return messages();
  const rows = searchBy ? (query ? searchRows() : null) : listRows();
  if (!rows) return {status:"loading"};
  const sameRole = rows.filter(item => item.role === jobId);
  const matched = sameRole.filter(item => item.anchored && item.matches && item.key && item.peerId);
  const first = rows[0], last = rows.at(-1);
  const window_key = [scroller.scrollTop,scroller.scrollHeight,rows.length,first?.index,last?.index,
                      first?.source.lastTS,last?.source.lastTS].join("|");
  if (!["lookup","search_lookup","select","advance"].includes(op)) return fail("bridge_error","不支持的消息核验操作");
  if (sameRole.length > 1 || (sameRole.length && matched.length !== 1)) return {status:"ambiguous",window_key};
  const item = matched[0];
  if (!item) {
    if (op === "advance") {
      // Scroll the conversation list only. A changed virtual window is checked on the next lookup.
      const before = scroller.scrollTop;
      scroller.scrollTop += Math.max(1,Math.floor(scroller.clientHeight * 0.9));
      return {status:before===scroller.scrollTop?"end":"advanced",window_key};
    }
    const reply = {status:"absent",window_key};
    const label = single(root,".label-list .selected"), search = single(root,".boss-search-input");
    const filter = single(root,".filter-item .ui-dropmenu-label");
    const standard = text(label)==="全部" && search && search.value==="" && text(filter)==="AI筛选";
    if (!searchBy && op==="lookup" && standard && scroller.scrollTop===0 && rows.length && !rows.some(r=>r.matches)) {
      const keys = new Set();
      let covered = 0, oldest = 0;
      for (const row of rows) {
        if (row.index!==covered || !row.anchored || !row.key || !row.role || keys.has(row.key) ||
            ![0,1,false,true].includes(row.source.isTop)) break;
        if (row.source.isTop) {
          if (oldest) break;
        } else {
          const timestamp = epoch(row.source.lastTS);
          if (!timestamp || (oldest && timestamp>oldest)) break;
          oldest = timestamp;
        }
        keys.add(row.key);
        covered++;
      }
      if (oldest) reply.recent_prefix_since_ms = oldest;
      const footer=text(single(scroller,".boss-list-footer"));
      if (covered===rows.length && scroller.scrollHeight<=scroller.clientHeight+1 &&
          /^(?:没有更多了?|暂无更多|已加载全部)$/.test(footer)) reply.absence_complete=true;
    }
    return reply;
  }
  const conversation_key = item.key;
  if (op === "lookup" || op === "search_lookup") return {status:"found",job_id:jobId,account,conversation_key,window_key,
    last_message_id:stableId(item.source.lastMsgId), last_sent_at_ms:epoch(item.source.lastTS)};
  if (op === "advance" || attempt.conversation_key !== conversation_key) return {status:"unverified"};
  if (op === "select") {
    if (!item.el.classList.contains("selected")) item.el.click();
    return {status:"selected",conversation_key};
  }
  return {status:"unverified"};

  function messages() {
    const box = single(root,".chat-conversation");
    const header = box && single(box,".top-info-content .base-info");
    const bound = box && single(box,".chat-position-content");
    const position = bound && single(bound,".position-name");
    const current = bound?.__vue__?.conversation$;
    if (!header || !position || !current || !same(text(single(header,".name-content .name-text")),peer) ||
        !same(text(single(header,":scope > span:not([class])")),company) || !same(text(position),title) ||
        !same(current.name,peer) || !same(current.brandName,company) || !same(current.jobName,title) ||
        stableId(current.encryptJobId)!==jobId || stableId(current.uniqueId)!==attempt.conversation_key)
      return {status:"loading"};
    const peerId=stableId(current.friendId);
    if (!peerId || listRows().some(row=>row.peerId===peerId && row.role!==jobId))
      return {status:"ambiguous"};
    const list = single(box,".chat-record .im-list");
    if (!list) return {status:"loading"};
    const items=shown(list,".message-item");
    const sequence=items.map(el=>{
      const msg=props(el).message, id=stableId(el.getAttribute("data-mid"));
      if (!id || !msg || id!==stableId(msg.mid) || !epoch(msg.time) || stableId(msg.friendId)!==peerId)
        return null;
      return {id,time:msg.time};
    });
    const ordered=sequence.length && sequence.every((row,i)=>row && (i===0 || sequence[i-1].time<=row.time)) &&
      new Set(sequence.map(r=>r.id)).size===sequence.length;
    const outgoing=[];
    const messageIds=new Set();
    const cardTitle="你与该职位竞争者PK情况";
    function contactCard(el, msg) {
      const index=items.indexOf(el);
      if (!ordered || index<0 || index+1>=items.length) return null;
      const next=items[index+1], card=props(next).message;
      if (!next.classList.contains("item-friend") || card.isSelf!==false || card.received!==true ||
          stableId(card.fromId)!==peerId || !stableId(msg.fromId) || stableId(card.toId)!==stableId(msg.fromId) ||
          card.messageType!=="articles" || card.bizType!==317 || card.type!==4 || card.bodyType!==16) return null;
      const article=Array.isArray(card.articles) && card.articles.length===1 && card.articles[0];
      if (!article || article.title!==cardTitle || text(single(next,".message-card-top-title"))!==cardTitle) return null;
      // The rendered BOSS card has no anchor; the link is in this visible message's props.
      // Keep a malformed/conflicting job target as negative evidence, even inside the ordinary send window.
      let target="";
      try {
        const url=new URL(article.url);
        const ids=url.searchParams.getAll("targetId");
        if (url.origin==="https://m.zhipin.com" && !url.username && !url.password &&
            url.pathname==="/mpa/html/props/transit" && ids.length===1) target=ids[0];
      } catch { /* unknown target */ }
      return {job_id:target, message_id:stableId(card.mid), sent_at_ms:card.time};
    }
    for (const el of shown(list,".message-item.item-myself[data-mid]")) {
      const msg=props(el).message, id=stableId(el.getAttribute("data-mid"));
      const state=single(el,".message-status");
      const status=text(state);
      if (!id || !msg || stableId(msg.mid)!==id || stableId(props(state).mid)!==id || msg.isSelf!==true ||
          msg.received!==true || stableId(msg.toId)!==peerId || stableId(msg.friendId)!==peerId ||
          !epoch(msg.time) || msg.messageType!=="text" || !text(single(el,".text-content"))) continue;
      if (!((state.classList.contains("status-read") && status==="已读") ||
            (state.classList.contains("status-delivery") && ["送达","已送达"].includes(status)))) continue;
      if (messageIds.has(id)) return {status:"unverified"};
      messageIds.add(id);
      const entry={message_id:id,sent_at_ms:msg.time,status:state.classList.contains("status-read")?"read":"delivered"};
      if (msg.bizType===101 && msg.type===3 && msg.bodyType===1) {
        const card=contactCard(el,msg);
        if (card) entry.first_contact_card=card;
      }
      outgoing.push(entry);
    }
    return {status:"ready",job_id:jobId,account,conversation_key:attempt.conversation_key,outgoing,
      visible_message_ids:ordered ? sequence.map(r=>r.id) : []};
  }
})
