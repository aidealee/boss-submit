"""Exercise the shipped page instruction on the BOSS job page with no browser or network."""
import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("node"), "Node.js runs the page instruction offline")
class JobPageReceipt(unittest.TestCase):
    def test_greeting_dialog_belongs_to_the_current_send(self):
        script = r"""
const fs = require("node:fs"), vm = require("node:vm"), assert = require("node:assert/strict");
const plan = JSON.parse(fs.readFileSync("plan.json")), s = plan.selectors;
// Model the visible component tree. Registry entries supply the unrelated selectors
// used by the already-approved list card and the job detail panel.
class Node {
  constructor(tag, classes="", label="") {
    this.tagName=tag.toUpperCase(); this.classes=classes.split(" "); this.label=label;
    this.registry=new Map(); this.children=[]; this.dataset={}; this.hidden=false;
  }
  get innerText() { return this.hidden ? "" : [this.label,...this.children.map(n=>n.innerText)].filter(Boolean).join("\n"); }
  get textContent() { return [this.label,...this.children.map(n=>n.textContent)].join(""); }
  get classList() { return {contains:c=>this.classes.includes(c)}; }
  add(tag,classes,label) { const n=new Node(tag,classes,label); n.parentElement=this; this.children.push(n); return n; }
  remove() { this.parentElement.children=this.parentElement.children.filter(n=>n!==this); }
  getClientRects() { return this.hidden || (this.parentElement && !this.parentElement.getClientRects().length) ? [] : [1]; }
  getAttribute() { return null; }
  contains(node) { return node===this || this.children.some(n=>n.contains(node)); }
  matches(selectors) {
    // Only simple tag/class selectors and ancestry are needed for the modal fixture.
    return selectors.split(",").some(part=>{
      const match=(n,selector)=>{
        if (!n || !selector) return false;
        const parts=selector.match(/^(.*?)(\s*>\s*|\s+)([^ >]+)$/);
        if (parts) {
          if (!match(n,parts[3])) return false;
          if (parts[2].includes(">")) return match(n.parentElement,parts[1]);
          return Boolean(n.parentElement?.closest(parts[1]));
        }
        if (!/^[a-zA-Z0-9_.-]+$/.test(selector)) return false;
        const [tag,...classes]=selector.split(".");
        return (!tag || n.tagName===tag.toUpperCase()) && classes.every(c=>n.classes.includes(c));
      };
      return match(this,part.trim());
    });
  }
  closest(selector) { return this.matches(selector) ? this : this.parentElement?.closest(selector) || null; }
  querySelectorAll(selector) {
    if (this.registry.has(selector)) return this.registry.get(selector);
    return this.children.flatMap(n=>[...(n.matches(selector)?[n]:[]),...n.querySelectorAll(selector)]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}
const doc=new Node("document"); const body=doc.body=doc.add("body");
const currentUrl="https://www.zhipin.com/web/geek/jobs";
const book={document:doc,location:new URL(currentUrl),URL,URLSearchParams,
  getComputedStyle:n=>({visibility:n.hidden?"hidden":"visible",overflowY:"visible"})};
const run=vm.runInNewContext(fs.readFileSync("page-ops.js","utf8"),book);
const job={jobId:"fixture-job",title:"Example role",company:"Example employer",expectedUser:"Account",
           expectedUrl:currentUrl,source_url:currentUrl,expectedJD:"Example duties."};
const card=body.add("li"), panel=body.add("section");
const recruiter="fixture-recipient";
card.__vue__={$props:{data:{encryptJobId:job.jobId,encryptBossId:recruiter,jobName:job.title,brandName:job.company}}};
panel.dataset.jobId=job.jobId;
doc.registry.set(s.user.split(",")[0].trim(),[body.add("span","","Account")]);
doc.registry.set(s.cards,[card]); doc.registry.set(s.panels,[panel]);
panel.registry.set(s.panel_title,[panel.add("h1","",job.title)]);
panel.registry.set(s.panel_company,[panel.add("span","",job.company)]);
panel.registry.set(s.body,[panel.add("p","",job.expectedJD)]);
const start=panel.add("a","",plan.words.start[0]);
panel.registry.set(s.start_chat,[start]);
let receiptTarget;
const call=(op,patch={})=>run(plan,op,{...job,receiptTarget,...patch},"chrome",false);
const proof="已向BOSS发送消息", clicks=[];
const popup=({title=proof,peer=recruiter,stay=true,extra="",hidden=false}={})=>{
  const root=body.add("div","zp-start-chat-greet-dialog");
  root.hidden=hidden;
  root.__vue__={$props:{greetData:{encBossId:peer}}};
  const content=root.add("div","zp-start-chat-greet-container");
  content.add("div","zp-start-chat-greet-header").add("h3","",title);
  if (extra) content.add("p","",extra);
  const footer=content.add("div","zp-start-chat-greet-footer");
  if (stay) footer.add("a","zp-start-chat-greet-btn","留在此页").click=()=>{clicks.push("stay");root.remove();};
  footer.add("a","zp-start-chat-greet-btn zp-start-chat-greet-btn-primary","继续沟通").click=()=>{throw Error("navigated to chat");};
  return root;
};
start.click=()=>{clicks.push("begin"); popup();};
assert.equal(call("detail").ready,true);
const sameBound={jobId:job.jobId,bossId:recruiter};
assert.equal(call("inspect_delivery",{receiptTarget:sameBound}).quiet_bound_delivery_page,true);
assert.equal(call("inspect_delivery").quiet_bound_delivery_page,undefined);
assert.equal(call("inspect_delivery",{receiptTarget:{...sameBound,bossId:"other"}}).quiet_bound_delivery_page,undefined);
assert.equal(call("inspect_delivery",{receiptTarget:sameBound,expectedJD:"Different duties"}).quiet_bound_delivery_page,undefined);
assert.equal(call("inspect_delivery",{receiptTarget:sameBound,expectedUser:"Other"}).error,"account_mismatch");
const missingAccount=doc.registry.get(s.user.split(",")[0].trim())[0];
missingAccount.hidden=true;
assert.equal(call("inspect_delivery",{receiptTarget:sameBound}).error,"account_unverified");
missingAccount.hidden=false;
const unknownModal=body.add("div","modal-wrap","不可识别的提示");
assert.equal(call("inspect_delivery",{receiptTarget:sameBound}).quiet_bound_delivery_page,undefined);
unknownModal.remove();
const fullChildren=panel.children;
const titleOnly=panel.registry.get(s.panel_title);
const storedRegistry=panel.registry;
panel.children=[]; panel.registry=new Map();
assert.equal(call("detail").unfilled_detail,true,"the visible detail shell has no rendered text");
panel.children=titleOnly; panel.registry=new Map([[s.panel_title,titleOnly]]);
assert.equal(call("detail").unfilled_detail,true,"correct title arrived but the body did not");
const differentTitle=titleOnly[0].label;
titleOnly[0].label="Different role";
assert.equal(call("detail").unfilled_detail,false,"wrong title is not a known empty shell");
titleOnly[0].label=differentTitle;
panel.children=fullChildren; panel.registry=storedRegistry;
assert.equal(call("detail").ready,true);
// Two real nested selectors, one empty loading leaf, one optional sibling
// tile. The tile must not alter any existing proof or allow a click.
const frame=body.add("div","job-detail-container");
const loadingBox=frame.add("div","job-detail-box");
const loading=loadingBox.add("div","job-detail-loading");
const adCopy="求职工具\n升级VIP\n尊享8大特权提升\n求职效率\n去升级";
const tools=frame.add("div","c-job-tools job-tools",adCopy);
tools.click=()=>{throw Error("never click promotion")};
doc.registry.set(s.panels,[frame,loadingBox]);
let empty=call("detail");
assert.equal(empty.ready,false);
assert.equal(empty.identity_unverified,false);
assert.equal(empty.jd_section_found,false);
assert.equal(empty.unfilled_detail,true);
assert.equal(call("begin").clicked,undefined);
const notKnown=tools.classes;
tools.classes=["job-tools"]; // Text alone is not evidence of an independent optional module.
assert.equal(call("detail").unfilled_detail,false);
tools.classes=notKnown;
const extra=frame.add("div","","页面有其他未知可见内容");
assert.equal(call("detail").unfilled_detail,false);
extra.remove();
loading.label=adCopy; // Exactly the same words inside the true detail are not removed.
assert.equal(call("detail").unfilled_detail,false);
loading.label="";
tools.label=adCopy+"\n开通VIP后才能查看此职位";
assert.equal(call("detail").unfilled_detail,false);
tools.label=adCopy;
const dialog=body.add("div","modal-wrap","开通会员才能查看本岗位");
assert.equal(call("detail").unfilled_detail,false);
dialog.remove();
const captcha=body.add("iframe");
doc.registry.set(s.security_frame,[captcha]);
assert.equal(call("detail").error,"risk_control");
doc.registry.delete(s.security_frame);
captcha.remove();
const alert=body.add("div","toast","请检查页面状态");
assert.equal(call("detail").unfilled_detail,false);
alert.remove();
frame.remove();
doc.registry.set(s.panels,[panel]);
const wording=panel.registry.get(s.body)[0];
wording.label=adCopy;
assert.equal(call("detail").jd_text,adCopy,"the same words remain part of an actual verified JD");
wording.label=job.expectedJD;
assert.equal(Boolean(call("inspect_delivery").delivery_notice),false);
// Plain-text fallback JD must not change when the site's exact visible alias changes.
const heading=panel.add("h2","","职位描述");
panel.children=[heading,...panel.children.filter(el=>el!==heading)];
const fallbackJD=call("detail").jd_text;
assert.ok(fallbackJD.includes("Example duties."));
start.label="立刻沟通";
assert.equal(call("detail").jd_text,fallbackJD,"identical duties across the two exact button labels");
start.label="另外立刻沟通";
assert.equal(call("detail").contact_state,"ambiguous","similar non-button text does not authorize contact");
heading.remove();
// Contact-state is the exact bound UI control, not the JD text or another card.
start.label="立刻沟通";
assert.equal(call("detail").contact_state,"open");
const cardAction=card.add("button","op-btn-chat","继续沟通");
assert.equal(call("inspect_delivery").contact_state,"ambiguous");
assert.ok(!call("begin").clicked, "conflicting card and detail must not click");
start.label="继续沟通";
assert.equal(call("begin").preexisting_contact,true);
cardAction.remove();
start.hidden=true;
assert.equal(call("inspect_delivery").contact_state,"missing");
assert.ok(!call("begin").clicked);
start.hidden=false;
start.label="立刻沟通";
const duplicate=panel.add("button","op-btn-chat","继续沟通");
panel.registry.set(s.start_chat,[start,duplicate]);
assert.equal(call("inspect_delivery").contact_state,"ambiguous");
assert.ok(!call("begin").clicked);
panel.registry.set(s.start_chat,[start]);
duplicate.remove();
assert.deepEqual(clicks,[]);
const begun=call("begin");
assert.equal(begun.clicked,true);
receiptTarget=begun.receiptTarget;
const notice=call("inspect_delivery");
assert.equal(notice.verified,true);
assert.equal(notice.delivery_notice,proof,"recognize the heading inside the portaled BOSS dialog");
assert.equal(notice.stay,true);
assert.equal(notice.receipt_binding,"begin_bound_greeting");
assert.equal(notice.delivery_observation.signal,"bound_confirmation");
assert.equal(receiptTarget.jobId,job.jobId);
assert.equal(receiptTarget.bossId,recruiter);
assert.ok(!call("inspect_delivery",{receiptTarget:undefined}).delivery_notice);
assert.ok(!call("inspect_delivery",{receiptTarget:{jobId:"other-role",bossId:recruiter}}).delivery_notice);
assert.equal(call("stay").clicked,true);
assert.equal(Boolean(call("inspect_delivery").delivery_notice),false);
assert.deepEqual(clicks,["begin","stay"]);
const expectNoDelivery = () => {
  const result=call("inspect_delivery");
  assert.ok(!(result.verified && result.delivery_notice), JSON.stringify(result));
};
start.label="继续沟通";
expectNoDelivery();
start.label=plan.words.start[0];
panel.add("p","",proof);
expectNoDelivery();
let layer=popup({hidden:true}); expectNoDelivery(); layer.remove();
layer=popup({peer:"other-recipient"}); expectNoDelivery(); layer.remove();
layer=popup({peer:""}); expectNoDelivery(); layer.remove();
layer=popup({title:"如何与 BOSS 沟通",extra:proof}); expectNoDelivery(); layer.remove();
layer=popup({title:"请确认",extra:"This private greeting must not get copied"});
const pendingAction=layer.querySelectorAll(".zp-start-chat-greet-footer")[0].add("button","","发送招呼");
pendingAction.click=()=>{throw Error("unproven custom draft must not send");};
let pendingInfo=call("inspect_delivery");
assert.equal(pendingInfo.delivery_observation.surface,"portaled_greeting");
assert.equal(pendingInfo.delivery_observation.signal,"unhandled_portaled_confirmation");
assert.ok(!pendingInfo.delivery_notice && !pendingInfo.receipt_binding);
assert.ok(!JSON.stringify(pendingInfo.delivery_observation).includes("private greeting"));
assert.ok(!call("send").clicked);
layer.remove();
layer=popup({title:"如何与 BOSS 沟通"});
const unrelatedToast=body.add("div","toast",proof);
expectNoDelivery(); unrelatedToast.remove(); layer.remove();
layer=popup({stay:false}); expectNoDelivery();
const unrelated=popup({title:"其他提示"}); expectNoDelivery();
layer.remove(); unrelated.remove();
layer=popup();
receiptTarget=undefined;
assert.ok(!call("inspect_delivery").delivery_notice);
assert.ok(!call("begin").clicked, "a preexisting success dialog must block a fresh send");
receiptTarget=begun.receiptTarget;
const second=popup(); expectNoDelivery();
second.remove();
panel.dataset.jobId="other-job"; expectNoDelivery();
panel.dataset.jobId=job.jobId;
card.__vue__.$props.data.encryptBossId="different-current-recipient"; expectNoDelivery();
card.__vue__.$props.data.encryptBossId=recruiter;
layer.remove();
assert.deepEqual(clicks,["begin","stay"]);
// A recognized legacy acknowledgement continues through the same page action.
let legacy;
start.click=()=>{
  legacy=body.add("div","dialog-wrap"); legacy.add("h3","",proof);
  legacy.add("button","","留在此页").click=()=>legacy.remove();
};
receiptTarget=call("begin").receiptTarget;
assert.equal(call("inspect_delivery").delivery_notice,proof);
assert.equal(call("inspect_delivery").receipt_binding,"begin_bound_same_panel_notice");
assert.ok(!call("inspect_delivery",{receiptTarget:{jobId:job.jobId,bossId:"wrong"}}).receipt_binding);
const otherProofMount=body.add("div","ant-message",proof);
const dualProof=call("inspect_delivery");
assert.ok(!dualProof.delivery_notice,"two independent receipt surfaces are not one clear outcome");
assert.equal(dualProof.ambiguous_receipt,true);
assert.ok(!dualProof.receipt_binding);
assert.equal(dualProof.delivery_observation.signal,"ambiguous_delivery_notice");
assert.equal(call("dismiss").clicked,false);
assert.equal(call("stay").clicked,false);
otherProofMount.remove();
assert.equal(call("stay").clicked,true);
expectNoDelivery();
// The click is tracked separately only on a unique, exact, bound explicit control.
const oldDraft=body.add("div","dialog-wrap");
oldDraft.add("p","","打招呼内容");
const oneSend=oldDraft.add("button","","发送招呼");
oneSend.click=()=>{clicks.push("synthetic-explicit-action");};
assert.equal(call("inspect_delivery").draft,true);
assert.equal(call("send").bound_submit_action,true);
assert.equal(call("send",{receiptTarget:{jobId:job.jobId,bossId:"other"}}).bound_submit_action,false);
const otherSend=oldDraft.add("button","","发送招呼"); otherSend.click=()=>{throw Error("first old control unchanged");};
assert.equal(call("send").bound_submit_action,false);
otherSend.remove();
oldDraft.remove();
const makeQuota=(used,left,label="知道了")=>{
  const layer=body.add("div","dialog-wrap");
  layer.add("p","",`您今天已与 ${used} 位BOSS沟通，还剩 ${left} 次`);
  layer.add("button","",label).click=()=>{clicks.push("advisory");layer.remove();};
  return layer;
};
const warn=plan.limits.warning, cap=plan.limits.fatal;
let quotaLayer=makeQuota(warn,cap-warn);
const advisory=call("inspect_delivery").quota_advisory;
assert.ok(advisory && advisory.used===warn && advisory.remaining===cap-warn);
assert.equal(call("dismiss",{quotaAdvisoryOnly:true,quotaAdvisory:{...advisory,remaining:0}}).quota_acknowledged,false);
assert.equal(call("dismiss",{quotaAdvisoryOnly:true,quotaAdvisory:advisory,expectedUser:"Other"}).error,"account_mismatch");
assert.equal(call("dismiss",{quotaAdvisoryOnly:true,quotaAdvisory:advisory}).quota_acknowledged,true);
assert.equal(call("inspect_delivery").quota_advisory,undefined);
assert.equal(clicks.filter(x=>x==="advisory").length,1);
quotaLayer=makeQuota(cap,0);
assert.equal(call("dismiss",{quotaAdvisoryOnly:true,quotaAdvisory:advisory}).error,"daily_limit");
quotaLayer.remove();
quotaLayer=makeQuota(warn,0);
assert.equal(call("dismiss",{quotaAdvisoryOnly:true,quotaAdvisory:advisory}).error,"daily_limit");
quotaLayer.remove();
quotaLayer=makeQuota(warn,cap-warn);
const warning=body.add("div","dialog-wrap","请完成安全验证");
assert.equal(call("dismiss",{quotaAdvisoryOnly:true,quotaAdvisory:advisory}).error,"risk_control");
warning.remove();
const unknown=body.add("div","dialog-wrap","Fixture unrelated dialog");
assert.ok(call("inspect_delivery").quota_notice && !call("inspect_delivery").quota_advisory);
unknown.remove();quotaLayer.remove();
assert.equal(clicks.filter(x=>x==="advisory").length,1);
quotaLayer=makeQuota(warn,cap-warn,"好");
const okay=call("inspect_delivery").quota_advisory;
assert.equal(okay.label,"好");
assert.equal(call("dismiss",{quotaAdvisoryOnly:true,quotaAdvisory:{...okay,label:"知道了"}}).quota_acknowledged,false);
const obscuringGreet=popup({title:"额外招呼确认"});
assert.ok(!call("inspect_delivery").quota_advisory);
obscuringGreet.remove();
assert.equal(clicks.filter(x=>x==="advisory").length,1);
assert.equal(call("dismiss",{quotaAdvisoryOnly:true,quotaAdvisory:okay}).quota_acknowledged,true);
// Two registered containers can be wrappers of one real modal rather than
// two competing prompts. The account guard and exact callback still apply.
const nested=body.add("div","ant-modal-wrap");
const nestedBody=nested.add("div","dialog-container");
nestedBody.add("p","",`您今天已与 ${warn} 位BOSS沟通，还剩 ${cap-warn} 次`);
const onlyOk=nestedBody.add("button","","好");
onlyOk.click=()=>{clicks.push("advisory");nested.remove();};
const sameModal=call("inspect_delivery").quota_advisory;
assert.equal(sameModal?.label,"好","nested aliases must not look like two separate dialogs");
const secondPopup=body.add("div","boss-popup","其他不明提示");
assert.ok(!call("inspect_delivery").quota_advisory);
secondPopup.remove();
const secondAction=nestedBody.add("button","","发送招呼");
assert.ok(!call("inspect_delivery").quota_advisory);
secondAction.remove();
assert.equal(call("dismiss",{quotaAdvisoryOnly:true,quotaAdvisory:sameModal}).quota_acknowledged,true);
assert.ok(!call("inspect_delivery").quota_advisory);
const unrelatedOk=body.add("div","dialog-wrap","一般提示");
unrelatedOk.add("button","","好").click=()=>{throw Error("generic OK must not be dismissed");};
assert.equal(call("dismiss",{quotaAdvisoryOnly:true,quotaAdvisory:okay}).quota_acknowledged,false);
assert.equal(clicks.filter(x=>x==="advisory").length,3);
"""
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(0, result.returncode, result.stderr)
