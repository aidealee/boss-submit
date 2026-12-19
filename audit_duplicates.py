"""Read-only proof that a deferred, pending audit repeats an already stopped job."""
import json
import re

from browser import review_fingerprint
import execution_roles
from storage import lock_info, read_json
import subagent_worker as workers


def _journal(flow, state, key, row, hold):
    """The single writer's exact import/hold/import/defer sequence is evidence, not an approval."""
    events = []
    endings = []
    with (flow.root/"run.jsonl").open(encoding="utf-8") as stream:
        for i,line in enumerate(stream):
            if key not in line and not any(f'"{tag}"' in line for tag in ("subagent_join","subagent_pump")):
                continue
            event = json.loads(line)
            if event.get("session_id") != state["session_id"]:
                continue
            kind = event.get("event")
            if event.get("jobId") == key and kind in {"jd_review","delivery_deferred_for_source_slot",
                                                       "delivery_deferred_for_discovery"}:
                events.append((i,event))
            if kind in {"subagent_join","subagent_pump"}:
                endings.append((i,event.get("wave_id"),event.get("slots" if kind=="subagent_join" else "completed") or ()))
    if len(events) != 4:
        return None
    (a,original),(b,stop),(c,current),(d,later) = events
    old, new = original.get("source_tab_id"), current.get("source_tab_id")
    if ([x.get("event") for _,x in events] != ["jd_review"]*3+["delivery_deferred_for_discovery"]
            or [x.get("status") for _,x in events[:3]] != ["approved","incomplete","approved"]
            or stop.get("code") != "independent_audit_hold"
            or not str(stop.get("reason") or "").startswith("独审未确认同档可投：")
            or type(old) is not int or old <= 0 or old == new or new != row["source_tab_id"]
            or any(original.get(k) != stop.get(k) for k in ("source_tab_id","source_url","title","company"))
            or current.get("source_url") != row.get("source_url")
            or later.get("tier") != row["tier"]
            or any(k not in later or later[k] != hold[k] for k in ("kind","keyword","reason"))):
        return None
    # The native pump logged the receipt import after each approved observation.
    returns = lambda left,right: {(wave,slot) for i,wave,slots in endings if left<i<right for slot in slots
                                  if isinstance(wave,str) and type(slot) is int}
    return original,current,returns(a,b),returns(c,d)


def _scope(state, key, recorded):
    source_id = recorded["source_tab_id"]
    source = {**state.get("superseded_source_tabs",{}),**state.get("source_tabs",{})}.get(str(source_id)) or {}
    origin = recorded.get("review_source") or {}
    if (source.get("tab_id") != source_id or source.get("borrowed") is not False
            or source.get("created_in_round") != state["round_id"]
            or source.get("session") != state["bridge_session"] or not source.get("url")
            or source["url"] != recorded.get("source_url") or origin.get("source_tab_id") != source_id
            or origin.get("source_url") != source["url"] or (origin.get("keyword") or "") != (source.get("keyword") or "")
            or origin.get("account_name") != state["account_name"]
            or origin.get("bridge_session") != state["bridge_session"]
            or (origin.get("job") or {}).get("jobId") != key):
        return None
    return source


def _imported_detail(flow, state, key, source, returned, *, expected=None):
    """Use archived native result validation, then require its matching import record."""
    rid = state["round_id"]
    base = (flow.root/"subagent_rounds"/workers._component(rid)).resolve()
    matches = []
    registry = state["parallel"].get("registered_agents",{})
    for wave,slot in sorted(returned):
        if expected and (wave,slot) != (expected.get("wave_id"),expected.get("agent_slot")):
            continue
        scope = base/workers._component(wave)
        for file in scope.glob("*/result.json"):
            if (file.resolve().parent.parent != scope or workers._slot(file) != slot
                    or key.encode() not in file.read_bytes()):
                continue
            raw = read_json(file) or {}
            if (raw.get("event") or {}).get("job",{}).get("jobId") != key:
                continue
            ticket = file.with_name("assignment.json")
            if ticket.resolve().parent != file.resolve().parent:
                return None
            assignment = read_json(ticket) or {}
            handle = assignment.get("handle") or {}
            if handle.get("tab_id") != source["tab_id"]:
                continue
            actor = registry.get(str(slot))
            if (not actor or actor in execution_roles.role_ids(state)
                    or handle.get("agent_id") != actor or raw.get("agent_id") != actor
                    or handle.get("slot") != slot or handle.get("wave") != wave or handle.get("round_id") != rid
                    or handle.get("ticket") != str(ticket.resolve()) or (handle.get("keyword") or "") != (source.get("keyword") or "")
                    or handle.get("recheck_job_id") or raw.get("kind") != "complete"
                    or assignment.get("account") != state["account_name"]
                    or assignment.get("session") != state["bridge_session"]
                    or assignment.get("profile_hash") != state.get("profile_hash")
                    or assignment.get("plan") != state["round_plan"]
                    or any(assignment.get(k,0) != state.get(k,0) for k in ("review_epoch","subagent_pool_revision"))
                    or assignment.get("daemon_url") != state["execution_grant"].get("daemon_url")
                    or lock_info(ticket.parent)["active"]
                    or (expected and expected.get("agent_id") != actor)):
                return None
            validated = workers.read_result(dict(handle,assignment_sha256=workers._digest(assignment))) or {}
            fact = validated.get("event") or {}
            jd = fact.get("jd") or {}
            observation = read_json(file.with_name("observation.json")) or {}
            if (validated.get("kind") != "complete" or validated.get("receipt") != raw.get("receipt")
                    or not re.fullmatch(r"[A-Za-z0-9_-]{32}",str(validated.get("receipt") or ""))
                    or fact != observation.get("event") or fact.get("kind") != "jd"
                    or any(observation.get(k) != raw.get(k) for k in ("round_id","wave","slot","agent_id","lease","lane"))
                    or jd.get("ready") is not True or jd.get("jd_section_found") is not True
                    or jd.get("jd_clipped") is not False or jd.get("has_more") is not False
                    or jd.get("contact_state") != "open" or not isinstance(jd.get("jd_text"),str)
                    or not jd["jd_text"].strip()):
                return None
            matches.append((jd,validated.get("decision") or {},actor))
    return matches[0] if len(matches)==1 else None


def verified_duplicate_deferral(flow, state, key, row, case, hold):
    """Omit this strictly duplicate case from tab dependencies only; never permit sending."""
    try:
        plan = state["cross_page"]
        review = state.get("jd_reviews",{}).get(key) or {}
        grant = state.get("execution_grant") or {}
        if (set(case) != {"request","fingerprint"} or not case["request"] or not case["fingerprint"]
                or key in plan.get("conflicts",{}) or state.get("subagent_wave") or state.get("pending_revision")
                or state.get("serial_safety_incident") or state.get("ending_incidents")
                or state.get("revision_cleanup_incident") or state.get("pending_page")
                or not execution_roles.enabled(state)
                or (grant.get("round_id"),grant.get("session_id")) != (state["round_id"],state["session_id"])
                or review.get("status") != "approved" or review.get("jobId") != key
                or row.get("status") != "ready" or (row.get("job") or {}).get("jobId") != key
                or (row.get("decision") or {}).get("decision") != "APPROVE"
                or row["decision"].get("tier") != row.get("tier")
                or row.get("source_tab_id") != review.get("source_tab_id")
                or (row.get("account_name"),row.get("bridge_session")) != (state["account_name"],state["bridge_session"])
                or case["fingerprint"] != execution_roles._candidate_fingerprint(
                    state,key,row,review.get("agent_id"),review.get("wave_id"))):
            return False
        log = _journal(flow,state,key,row,hold)
        if not log:
            return False
        original,current,old_returns,new_returns = log
        old_source,new_source = _scope(state,key,original),_scope(state,key,current)
        if not old_source or not new_source or review.get("review_source") != current.get("review_source"):
            return False
        old = _imported_detail(flow,state,key,old_source,old_returns)
        new = _imported_detail(flow,state,key,new_source,new_returns,expected=review)
        current_jd = row["jd"]
        if not old or not new or old[2] == new[2]:
            return False
        return (old[0]["jd_text"] == new[0]["jd_text"] == current_jd.get("jd_text")
                and old[0].get("boss_name") == new[0].get("boss_name") == current_jd.get("boss_name")
                and review_fingerprint(old[0]) == review_fingerprint(new[0]) ==
                    review_fingerprint(current_jd) == review.get("jd_fingerprint")
                and all(d.get("decision") == "APPROVE" and d.get("tier") == row["tier"] for d in (old[1],new[1])))
    except (OSError,ValueError,KeyError,AttributeError,TypeError):
        return False
