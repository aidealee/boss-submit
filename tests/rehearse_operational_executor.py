"""Create an inert Windows checkpoint for real host actors using a fake page.

No formal data, WebBridge, local credentials, or website is consulted. The
process only creates a new scratch directory. Real actors subsequently use
the normal CLI against the seeded observation and are prohibited from sending.
"""
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
import json
import os
import sys
import tempfile

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
sys.path.insert(0, str(SOURCE / "tests"))
sys.dont_write_bytecode = True

from browser import Browser
import execution_roles
from ledger import Ledger
from policy import rule_screen
from scripts.serial_loop import parser
from storage import Checkpoint, exclusive, now, write_json
from subagent_worker import run_worker
from test_parallel_discovery import OfflineBridge
from test_round_workflow import FIRST, LATER
from workflow import Workflow


def prepare(executor, auditor, finder, host, root=None, *, complete=False):
    assert len({executor,auditor,finder,host}) == 4
    root = Path(root) if root else Path(tempfile.mkdtemp(prefix="boss-native-flow-rehearsal-"))
    assert root.resolve().name.startswith("boss-native-flow-rehearsal-")
    assert not any(root.iterdir()), "fixture must use an empty scratch directory"
    site = OfflineBridge()
    site.pages = {"alpha": ["low"]}
    write_json(root/"user_profile.json", {"location_mode":"any"})
    plan = {"execution_owner":execution_roles.OPERATIONAL,"subagent_count":1,
            "review_criteria":"SYNTHETIC ONLY. The full JD is for an example sample-material maintenance role. Approve that role in the later requested label when the complete duties and documented compensation match. No other job is authorized.",
            "cross_page_priority":{"tiers":[FIRST,LATER],"keywords":["alpha"],"include_recommendation":False,
                                   "source_strategy":"adaptive","immediate_tiers":[FIRST,LATER]}}
    if complete:
        plan["review_criteria"] = (
            "SYNTHETIC ONLY. Assess a paid internship for rank-evaluation or dataset maintenance, "
            "at least CNY 400 per workday with definite evidence, and no hard eligibility conflicts. "
            "Use later requested label for maintenance/evaluation. Do not infer unstated facts."
        )
    path = root/"fixture-plan.json"
    write_json(path,plan)
    grant={"authority_model":"workflow_only","scope":"coordinate_and_contact",
           "authorization_ref":"SYNTHETIC NON-CONTACT HARNESS; NOT LIVE AUTHORIZATION",
           "expires_at":(now()+timedelta(minutes=90)).isoformat(),"daemon_url":"http://127.0.0.1:1",
           "executor":{"agent_id":executor},"auditor":{"agent_id":auditor},"host":{"agent_id":host}}
    def step(name,*options):
        args=parser().parse_args(["--step",name,"--actor-id",executor,*options])
        with exclusive(root,step=name):
            return Workflow(root,args).run()
    # Bootstrap from the same supported coordinator with a fake transport; deny all
    # real requests and make even one fixture contact a hard assertion.
    def no_contact(tid,op,args):
        assert op not in {"begin","send"}, "fixture must never contact"
        result = default_dom(tid,op,args)
        if complete and op == "cards":
            for card in result["jobs"]:
                card.update(title="排序评测实习生（合成）", salary="500元/天", city="上海", location="上海", tags=["实习"])
        if complete and op == "detail":
            duties = ("合成岗位：本岗位招聘排序评测实习生，实习期六个月，工作地点上海，固定日薪500元/天。\n"
                      "SYNTHETIC ROLE: Paid Research Evaluation Internship in Shanghai. "
                      "The intern maintains a rank-evaluation dataset, writes evaluation scripts, "
                      "and records benchmark failures for the research team. Six-month internship. "
                      "Current undergraduate or graduate students are eligible without prior work experience. "
                      "Fixed compensation: CNY 500 per workday (500元/天), no variable component.")
            result.update(jd_text=duties,full_text=duties,salary="500元/天",salary_decrypted="500元/天",
                          city="上海",location="上海",experience="无工作经验要求",degree="本科或研究生在读")
        return result
    original_request = site.request
    default_dom = site.dom
    site.dom = no_contact
    with ExitStack() as stack:
        for guard in (patch.dict(os.environ,{"BOSS_SUBMIT_PROFILE":""}),
                      patch("browser.load_local_plan",return_value=(site.plan,"fixtureDOM")),
                      # The real identity path no longer opens an unrelated tab
                      # to establish Chrome. This local transport has no OS peer.
                      patch.object(Browser,"_native_witness",return_value=True),
                      patch.object(Browser,"_request",lambda driver,*a,**kw:original_request(driver,*a,**kw)),
                      patch("urllib.request.OpenerDirector.open",side_effect=AssertionError("No requests, including loopback")),
                      patch("socket.create_connection",side_effect=AssertionError("No sockets"))):
            stack.enter_context(guard)
        gp=root/"fixture-grant.json"
        write_json(gp,grant)
        step("init","--round-plan",str(path),"--execution-grant-file",str(gp),"--additional","1")
        step("confirm")
        result=step("subagent-dispatch")
        ticket,=result["tickets"]
        roster=root/"fixture-readers.json"
        write_json(roster,{"wave_id":result["wave_id"],"agents":[{"slot":ticket["slot"],"agent_id":finder}],
                           "parent_id":executor})
        step("subagent-register","--agents-file",str(roster))
        # Seed captured mock page data, not a human/semantic review or an approval.
        observation=run_worker(ticket["ticket"],ticket["lease"],"read",agent_id=finder)
        assert observation["status"]=="review" and observation["job"]["jobId"]=="low"
        if complete:
            assert rule_screen(observation["job"], {"location_mode":"any"})["verdict"] != "REJECT"
    assert not site.contacts
    cp=Checkpoint(root)
    assert Ledger(root).cumulative_success()==0
    cp.state["execution_grant"]["scope"]=execution_roles.REHEARSAL
    cp.save(refresh_views=False)
    gp.unlink()  # This was a synthetic setup file, not live authorization.
    assert execution_roles.rehearsal(Checkpoint(root).state)
    control={"root":str(root),"source":str(SOURCE),"ticket":ticket["ticket"],"lease":ticket["lease"],
             "wave_id":result["wave_id"],"round_id":cp.state["round_id"],"job_id":"low",
             "decision_file":observation["decision_file"],"finder":finder,"auditor":auditor,"executor":executor,
             "synthetic":True,"transport_allowed":False}
    write_json(root/"rehearsal-controls.json",control)
    return control


if __name__ == "__main__":
    args = sys.argv[1:]
    complete = bool(args and args[-1] == "--complete")
    if complete:
        args.pop()
    if len(args) != 4:
        raise SystemExit("expected executor auditor finder host [--complete]")
    print(json.dumps(prepare(*args, complete=complete),ensure_ascii=False))
