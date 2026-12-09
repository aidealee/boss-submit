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
assert.equal(Boolean(call("inspect_delivery").delivery_notice),false);
const begun=call("begin");
assert.equal(begun.clicked,true);
receiptTarget=begun.receiptTarget;
const notice=call("inspect_delivery");
assert.equal(notice.verified,true);
assert.equal(notice.delivery_notice,proof,"recognize the heading inside the portaled BOSS dialog");
assert.equal(notice.stay,true);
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
assert.equal(call("stay").clicked,true);
expectNoDelivery();
"""
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(0, result.returncode, result.stderr)
