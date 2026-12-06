"""Offline wall-clock comparison on two checkouts, including the first simulated receipt.

Use this script from the new checkout for both commands. OLD is a checkout of
2.0.1 (c6746e2) and NEW contains the rolling coordinator.
    py -3 -B benchmarks/native_pipeline.py --checkout OLD --mode barrier --workload trace-48
    py -3 -B benchmarks/native_pipeline.py --checkout NEW --mode rolling --workload trace-48

trace-48 uses the three slot durations from each of 16 completed batches after
the first startup batch. The observed assignment-to-result durations were divided
by 25 and rounded to milliseconds before recording. All 48 vacancies are made
up, with 8 approvals and 40 rejections. alternating-27 (default) uses 27
approvals and rotates one slow reviewer per group of three. Use --repeats 5 for
the 27-job comparison, and the default three repeats for the 48-job comparison.

Both modes use the same three threaded mock agents, fixed judgments, service
delays and offline WebBridge. Locks, ticket validation, merging, JD
selection, send verification and ledger updates execute from the chosen checkout.
Optional --delays accepts an anonymous JSON matrix in seconds, one row per
source position, one column per lane. Network access is disabled by the fixture.
"""
import argparse
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
from pathlib import Path
from statistics import median
import sys
from time import monotonic, sleep


TRACE_48_MS = (
    (477, 354, 505), (780, 524, 443), (716, 524, 123), (285, 516, 421),
    (452, 782, 158), (386, 330, 145), (247, 701, 1165), (512, 463, 295),
    (195, 536, 432), (162, 798, 481), (106, 602, 141), (306, 1218, 448),
    (400, 839, 532), (62, 574, 438), (385, 578, 172), (336, 570, 155),
)


def replay(mode, delays, receipt, mostly_reject):
    from scripts.serial_loop import STEPS
    from ledger import Ledger
    from storage import write_json
    from test_native_subagents import NativeSubagents
    from test_round_workflow import FIRST, LATER, RoundWorkflow

    case = NativeSubagents()
    case.setUp()
    try:
        keys = ("alpha", "beta", "gamma")
        pages = {key: [f"{key}-{r}" for r in range(len(delays))] for key in keys}
        pages["beta"][-1] = "high"
        pause = {job: delays[r][c] for c, jobs in enumerate(pages.values()) for r, job in enumerate(jobs)}
        accepted = {job for ix, job in enumerate(pause) if not mostly_reject or ix % 7 == 0} | {"high"}
        case.bridge.pages = pages
        if receipt == "unknown":
            case.bridge.unconfirmed.add("high")
        counts = Counter()
        request = case.bridge.request

        def count_request(driver, route, payload=None, timeout=None):
            counts[(payload or {}).get("action", route)] += 1
            return request(driver, route, payload, timeout)

        case.bridge.request = count_request

        def review(ticket):
            observation = case.worker(ticket, "read")
            if observation["status"] == "review":
                job = observation["job"]["jobId"]
                sleep(pause[job])
                decision = RoundWorkflow.approval(job)
                decision["tier"] = FIRST if job == "high" else LATER
                if job not in accepted:
                    decision["decision"] = "REJECT"
                    decision["sub"]["direction"]["verdict"] = "FAIL"
                observation = case.worker(ticket, "submit", decision=decision)
            return {"slot": ticket["slot"], "agent_id": f"fixture-child-{ticket['slot']}",
                    "receipt": observation["receipt"]}

        start = monotonic()
        case.start(n=len(pages))
        batch = case.step("subagent-dispatch")
        register = case.root / "register.json"
        write_json(register, {"wave_id": batch["wave_id"], "parent_id": "fixture-parent",
                              "agents": [{"slot": t["slot"], "agent_id": f"fixture-child-{t['slot']}"}
                                         for t in batch["tickets"]]})
        case.step("subagent-register", "--agents-file", str(register))
        ready = monotonic()
        startup_requests = sum(counts.values())
        with ThreadPoolExecutor(len(pages)) as pool:
            if mode == "barrier":
                while True:
                    rows = list(pool.map(review, batch["tickets"]))
                    # Give the old coordinator its manifest immediately; do not
                    # add the real host's polling and relaunch intervals.
                    case.join(batch, rows)
                    if case.state["phase"] != "parallel_discovery":
                        break
                    batch = case.step("subagent-dispatch")
            else:
                futures, issued = {}, set()
                while case.state.get("subagent_wave") or case.state["phase"] == "parallel_discovery":
                    wave = case.state.get("subagent_wave")
                    if wave is None:
                        case.step("subagent-dispatch")
                        continue
                    for t in wave["tickets"]:
                        if t["lease"] not in issued:
                            issued.add(t["lease"])
                            futures[pool.submit(review, t)] = t
                    if futures:
                        finished, _ = wait(futures, return_when=FIRST_COMPLETED)
                        for future in finished:
                            future.result()
                            del futures[future]
                    case.step("subagent-pump", "--wave-id", wave["id"])
                for future in futures:
                    future.result()
        searched = monotonic()
        before_delivery = sum(counts.values())
        queue_state = case.state
        reviewed = queue_state["jd_reviews"]
        assert set(reviewed) == set(pause), (len(reviewed), len(pause))
        candidates = queue_state["cross_page"]["candidates"]
        assert {key for key in reviewed if reviewed[key]["status"] == "approved"} == accepted
        assert all(reviewed[k]["status"] == "rejected" for k in set(pause) - accepted)
        assert {key: candidates[key]["tier"] for key in accepted} == {
            key: FIRST if key == "high" else LATER for key in accepted}
        assert len(case.bridge.details) == len(pause)
        if mode == "rolling" and "deliver-reviewed" in STEPS:
            case.step("deliver-reviewed", "--job-id", "high")
        else:
            assert case.step("read")["job"]["jobId"] == "high"
            case.step("decide")
        sent = monotonic()
        if receipt == "confirmed":
            assert case.state["stop_reason"] == "target_reached"
        else:
            case.step("resume")
            assert case.step("status")["remaining"] == 1
        assert [job for _, job in case.bridge.contacts] == ["high"]
        success = Ledger(case.root).cumulative_success()
        assert success == int(receipt == "confirmed")
        rereads = [job for _, job in case.bridge.details[len(pause):]]
        assert rereads and set(rereads) == {"high"}, rereads
        return dict(startup=ready - start, discovery=searched - ready, delivery=sent - searched,
                    total=sent - start, bridge_requests=sum(counts.values()), startup_requests=startup_requests,
                    discovery_requests=before_delivery - startup_requests,
                    delivery_requests=sum(counts.values()) - before_delivery, complete_reviews=len(reviewed),
                    approved=len(accepted), detail_reads=len(case.bridge.details),
                    mock_attempts=len(case.bridge.contacts), confirmed=success)
    finally:
        case.doCleanups()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--checkout", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--mode", choices=("barrier", "rolling"), required=True)
    parser.add_argument("--receipt", choices=("confirmed", "unknown"), default="confirmed")
    parser.add_argument("--mostly-reject", action="store_true", help="Reject most jobs on the same fixed schedule.")
    workload = parser.add_mutually_exclusive_group()
    workload.add_argument("--workload", choices=("alternating-27", "trace-48"), default="alternating-27")
    workload.add_argument("--delays", type=Path)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    root = args.checkout.resolve()
    sys.path[:0] = [str(root), str(root / "tests")]
    if args.delays:
        delays = json.loads(args.delays.read_text(encoding="utf8"))
    elif args.workload == "trace-48":
        delays = [[ms / 1000 for ms in row] for row in TRACE_48_MS]
    else:
        delays = [[0.40 if c == r % 3 else 0.07 for c in range(3)] for r in range(9)]
    mostly_reject = args.mostly_reject or args.workload == "trace-48"
    if args.repeats < 1 or not isinstance(delays, list) or not delays or not all(
            isinstance(row, list) and len(row) == 3 and all(type(v) in (float, int) and 0 <= v <= 60 for v in row)
            for row in delays):
        parser.error("Use at least one sample and a nonempty matrix of three 0..60 second numbers per row.")
    samples = [replay(args.mode, delays, args.receipt, mostly_reject) for _ in range(args.repeats)]
    print(json.dumps(dict(mode=args.mode, workload="custom" if args.delays else args.workload,
                          receipt=args.receipt, mostly_reject=mostly_reject, samples=samples, median={
        k: round(median(sample[k] for sample in samples), 3) for k in samples[0]}), indent=2))


if __name__ == "__main__":
    main()
