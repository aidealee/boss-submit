"""Replay the shipped page guard with employer prose and actual platform surfaces."""
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = r"""
const assert = require("node:assert/strict"), fs = require("node:fs"), vm = require("node:vm");
const plan = JSON.parse(fs.readFileSync("plan.json", "utf8")), s = plan.selectors;
const source = fs.readFileSync("page-ops.js", "utf8");
const incident = "- 探索利用模型内部信号识别风险、诊断异常行为和支持定向干预的方法。";
const duties = "职责：\n" + incident + "\n参与实验分析。";
const weakDuties = "研究用户看到系统繁忙时的行为。";
const account = "Fixture Account";
const listUrl = "https://www.zhipin.com/web/geek/jobs";

function fixture(opts={}) {
  const nodes = new Map();
  function el(label, parent=null, hidden=false) {
    return {
      innerText:label, parentElement:parent, dataset:{},
      getClientRects:()=>hidden ? [] : [1],
      getAttribute:()=>null,
      querySelectorAll:sel=>[],
      closest(sel){
        for (let n=this; n; n=n.parentElement)
          if ((nodes.get(sel)||[]).includes(n)) return n;
        return null;
      },
      contains(child){
        for (let n=child; n; n=n.parentElement) if (n===this) return true;
        return false;
      },
      click(){throw new Error("offline fixture must not click");}
    };
  }
  const title = "职位描述";
  const body = el(opts.rendered ?? [account,title,opts.prose??duties,opts.platform??""].filter(Boolean).join("\n"));
  const panel = el(title, body);
  const desc = el(opts.prose??duties, opts.detached ? null : opts.unknown ? body : panel, opts.hidden);
  if (!opts.unknown) nodes.set(s.panels,[panel]);
  if (!opts.flat) nodes.set(s.body, [desc]);
  if (opts.dialog) nodes.set(s.dialog,[el(opts.platform, opts.inDesc ? desc : panel)]);
  if (opts.feedback) nodes.set(s.feedback,[el(opts.platform, panel)]);
  if (opts.iframe) nodes.set(s.security_frame,[el("", panel)]);
  if (opts.hiddenFrame) nodes.set(s.security_frame,[el("", panel, true)]);
  if (opts.login) nodes.set(s.login,[el("登录/注册", body)]);
  nodes.set(s.user.split(",")[0].trim(),[el(account,body)]);
  const document = {body, querySelectorAll:sel=>nodes.get(sel)||[]};
  const location = new URL(opts.url??listUrl), run = vm.runInNewContext(source,
     {document,location,URL,URLSearchParams,getComputedStyle:()=>({visibility:"visible",overflowY:"visible"})});
  return {read(op="inspect", extra={}){return run(plan,op,{expectedUser:account,...extra},"chrome",false);},
          nodes,document,body,panel,desc,el,location};
}

switch(process.argv[1]) {
case "jd":
  const oldIncident=fixture().read();
  assert.equal(oldIncident.user,account,"incident JD must not become a platform stop: "+JSON.stringify(oldIncident));
  assert.equal(fixture({prose:weakDuties}).read().user,account,"generic transient text in JD is not a platform notice");
  assert.equal(fixture({hiddenFrame:true}).read().user,account,"hidden frames are not visible gates");
  break;
case "real":
  for (const scenario of [
    {platform:"检测到异常行为，请完成验证",dialog:true},
    {platform:"异常行为",feedback:true},
    {platform:"异常行为",dialog:true,inDesc:true},
    {platform:"访问被拒绝"},
    {platform:"异常行为"},
    {iframe:true},
    {url:"https://www.zhipin.com/web/common/security"}
  ]) {
    const site=fixture(scenario);
    for (const op of ["inspect","detail","begin","send"])
      assert.equal(site.read(op).error,"risk_control",JSON.stringify(scenario)+" "+op);
  }
  assert.equal(fixture({flat:true,platform:"访问异常"}).read().error,"risk_control");
  assert.equal(fixture({prose:weakDuties,platform:"系统繁忙",feedback:true}).read().weak,"系统繁忙");
  break;
case "uncertain":
  for (const scenario of [
    {unknown:true},{hidden:true},{detached:true},{flat:true},{platform:duties},
    {prose:"职位描述\n异常行为\n请完成验证"},
    {rendered:account+"\n职位描述 "+duties}
  ]) assert.equal(fixture(scenario).read().error,"risk_control",JSON.stringify(scenario));
  break;
case "controls":
  const ordinary = opts => fixture({prose:"普通岗位职责。",...opts});
  assert.equal(ordinary({login:true}).read().error,"auth_fail");
  assert.equal(ordinary({url:"https://passport.zhipin.com/login"}).read().error,"auth_fail");
  assert.equal(ordinary({platform:"登录已过期"}).read().error,"auth_fail");
  assert.equal(ordinary({platform:"您今天已与150位沟通",feedback:true}).read().error,"daily_limit");
  assert.equal(ordinary({platform:"您今天已与120位沟通，还剩30次",dialog:true}).read().quota_notice,"您今天已与120位");
  assert.equal(ordinary({platform:"沟通上限",feedback:true}).read().error,"daily_limit");
  assert.equal(ordinary().read("inspect",{expectedUser:"Other Account"}).error,"account_mismatch");
  break;
default: throw new Error("unknown fixture");
}
"""


@unittest.skipUnless(shutil.which("node"), "Node.js runs the shipped page guard offline")
class PlatformNoticeScope(unittest.TestCase):
    def replay(self, scenario):
        result = subprocess.run(["node", "-e", FIXTURE, scenario], cwd=ROOT, capture_output=True,
                                encoding="utf-8")
        self.assertEqual(0, result.returncode, result.stderr)

    def test_incident_and_transient_words_in_visible_jd_are_not_site_warnings(self):
        self.replay("jd")

    def test_real_overlays_interstitials_and_frames_still_stop_before_actions(self):
        self.replay("real")

    def test_unverified_or_ambiguous_jd_provenance_fails_closed(self):
        self.replay("uncertain")

    def test_login_account_and_quota_guards_are_unchanged_with_jd_mounted(self):
        self.replay("controls")
