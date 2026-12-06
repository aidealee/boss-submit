"""Exercise same-page evidence on a signed-in search layout without a visible nickname."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import Mock, patch

from browser import Browser, BrowserError
from workflow import upgrade_account_stop

ROOT = Path(__file__).resolve().parents[1]


class AccountEvidence(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node executes the shipped page instruction offline")
    def test_compact_header_evidence_is_local_unambiguous_and_rechecked_per_action(self):
        script = r"""
const fs=require('node:fs'), vm=require('node:vm');
const plan=JSON.parse(fs.readFileSync('plan.json','utf8')), s=plan.selectors;
function element(label='') {
  return {innerText:label, attrs:{}, children:new Map(), getClientRects:()=>[1],
    querySelectorAll(sel){return this.children.get(sel)||[]},getAttribute(k){return this.attrs[k]||null}};
}
const doc=element(),header=element(),avatar=element();
doc.body=element('synthetic listing');
const url=new URL('https://www.zhipin.com/web/geek/job?query=example');
doc.children.set(s.account_header,[header]);
doc.children.set('.nav-figure, .nav-user, .header-user, .user-nav, header .user-avatar, #header .user-avatar',[header]);
header.children.set('img, [aria-label], [data-user-name], [data-account-name]',[avatar]);
const run=vm.runInNewContext(fs.readFileSync('page-ops.js','utf8'),
  {document:doc,location:url,URL,URLSearchParams,getComputedStyle:()=>({visibility:'visible'})});
const op=(name='filter_state')=>run(plan,name,{expectedUser:'Signed In',filters:[]},'chrome',false);
const observed=[];
avatar.attrs['aria-label']='用户昵称：Signed In';
observed.push(op().user);
avatar.attrs['aria-label']='我的头像';
header.__vue__={$data:{userInfo:{userId:42,nickName:'Signed In'}}};
observed.push(op().user);
header.__vue__.$data.userInfo.nickName='Other User';
observed.push(op('begin').error);
delete header.__vue__;
doc.body.innerText='欢迎，Signed In';
observed.push(op().user,op('filter_choose').error,op('send').error);
avatar.attrs.title='Signed In的头像'; avatar.attrs['aria-label']='用户昵称：Other User';
observed.push(op('begin').error);
doc.children.set(s.login,[element('登录/注册')]); observed.push(op().error);
doc.children.delete(s.login);
doc.body.innerText=plan.words.strong_risk[0]; observed.push(op().error);
console.log(JSON.stringify(observed));
"""
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, check=True)
        self.assertEqual(["Signed In", "Signed In", "account_mismatch", "", "account_unverified",
                          "account_unverified", "account_unverified", "auth_fail", "risk_control"],
                         json.loads(result.stdout))

    def test_list_waits_for_account_even_after_cards_arrive(self):
        driver = Browser()
        driver.expected_user = "Attested"
        driver._owned_tab = Mock(return_value={"tabId": 1})
        driver._op = Mock(side_effect=[{"user": "", "rows": 1}, {"user": "Attested", "rows": 1}])
        with patch("browser.time.sleep"):
            self.assertEqual("Attested", driver._verified_page(require_cards=True)["user"])
            driver._op = Mock(return_value={"user": "", "rows": 1})
            with self.assertRaises(BrowserError) as missing:
                driver._verified_page(require_cards=True)
        self.assertEqual("account_unverified", missing.exception.code)
        self.assertEqual(driver.timing["landing_checks"], driver._op.call_count)

    def test_legacy_parked_dispatch_recovers_only_missing_identity_gates(self):
        missing = dict(keyword="first", tab_id=4, code="auth_fail", detail="筛选页缺少可核实的登录账号")
        challenge = dict(keyword="second", tab_id=9, code="risk_control", detail="平台安全验证")
        for pending in ([], [challenge]):
            pool = dict(safety_source="first", lanes={"first": {"incident_tab": 4}, "second": {"incident_tab": 9}},
                        safety_incidents=[missing, *pending], safety_error=missing)
            state = dict(phase="halted", stop_reason=missing["code"], stop_detail=missing["detail"],
                         stop_manual=True, parallel=pool)
            upgrade_account_stop(state)
            self.assertEqual(bool(pending), state["stop_manual"])
            self.assertEqual("risk_control" if pending else "account_unverified", state["stop_reason"])
            self.assertEqual(9, pool["lanes"]["second"]["incident_tab"])
            self.assertNotIn("incident_tab", pool["lanes"]["first"])
            self.assertEqual(pending or None, pool.get("safety_incidents"))
        for code, message in (("auth_fail", "平台要求登录"), ("account_mismatch", "当前职位页账号与本轮已绑定账号不一致")):
            explicit = dict(stop_reason=code, stop_detail=message, stop_manual=True)
            upgrade_account_stop(explicit)
            self.assertTrue(explicit["stop_manual"])
            self.assertEqual(code, explicit["stop_reason"])
