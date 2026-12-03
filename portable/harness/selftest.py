#!/usr/bin/env python3
"""Selftest for the portable harness. Stdlib only. Run: python harness/selftest.py"""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from multiprocessing import Pool

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from harness import engine  # noqa: E402
from harness.engine import Campaign, HarnessError  # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))


def wres(tid, files_dir, outcome="SUPPORTED", name="REPRODUCTION", followups=(), findings=True, script=True):
    if script:
        open(os.path.join(files_dir, "s.py"), "w").write("print(1)\n")
    open(os.path.join(files_dir, "t.csv"), "w").write("a,b\n1,2\n")
    h = hashlib.sha256(open(os.path.join(files_dir, "t.csv"), "rb").read()).hexdigest()
    return {"task_id": tid, "summary": "did it", "commands_run": ["python s.py"],
            "scripts": ["s.py"] if script else [],
            "artifacts": [{"path": "t.csv", "sha256": h, "description": "table"}],
            "findings": ([{"claim": "x=1", "evidence": "t.csv", "evidence_command": "python s.py",
                           "confidence": "high"}] if findings else []),
            "verdict": {"name": name, "evaluable": True, "outcome": outcome, "value": "1", "reason": "r"},
            "blocked": False, "blocked_reason": None, "followups": list(followups),
            "analyst_supplied": [], "replication_structure": "3 studies, 12 samples"}


def sv(tid, decision="ACCEPT", changes=(), followups=()):
    return {"task_id": tid, "decision": decision, "checked": ["numbers trace"],
            "commands_rerun": [{"command": "python a.py", "matched": True, "detail": "same output"}],
            "unsupported_claims": [],
            "required_changes": list(changes), "notes": [], "followups": list(followups), "confidence": "high"}


def _claim(args):
    root, agent = args
    c = Campaign(root, "race", "main")
    r = c.claim_next("worker", agent)
    return r.get("task_id")


def main():
    root = tempfile.mkdtemp(prefix="harness_selftest_")
    try:
        stages = [{"n": 1, "gate": {"min_accepted": 1, "require_no_stop_condition": True}},
                  {"n": 2, "gate": {"min_accepted": 1}}, {"n": 3, "gate": {"min_filed": 1}}]
        tasks = [{"id": "t1", "stage": 1, "text": "reproduce X"},
                 {"id": "t2", "stage": 1, "text": "reproduce Y"},
                 {"id": "m1", "stage": 2, "text": "method", "flags": {"requires_validation": True}},
                 {"id": "d1", "stage": 3, "text": "discover",
                  "flags": {"requires_validation": True, "requires_novelty": True}},
                 {"id": "r1", "stage": 3, "kind": "report", "text": "report", "flags": {"source_task_ids": ["d1"]}}]
        c = Campaign(root, "camp", "main")
        c.init(tasks, stages, {"max_revisions": 1, "max_followups": 2, "max_followup_depth": 1,
                               "concurrency": {"worker": 2}}, "brief mentions GSE000001")
        check("init opens stage 1", c.open_stage() == 1)
        check("state outside requires path", _raises(lambda: Campaign(None, "x")))

        # stage gating: only stage-1 tasks claimable
        r1 = c.claim_next("worker", "w1")
        r2 = c.claim_next("worker", "w2")
        check("claims stage-1 tasks only", {r1.get("task_id"), r2.get("task_id")} == {"t1", "t2"}, (r1, r2))
        check("concurrency cap returns wait", "wait" in c.claim_next("worker", "w3"))
        fd = str(c.tdir("t1") / "files")

        # schema + coherence rejections
        bad = wres("t1", fd); bad["extra"] = 1
        check("unknown field rejected", not c.submit("t1", "worker", "w1", bad)["ok"])
        bad = wres("t1", fd); bad["findings"][0]["evidence_command"] = "python other.py"
        check("evidence_command must be in commands_run", not c.submit("t1", "worker", "w1", bad)["ok"])
        bad = wres("t1", fd); bad["artifacts"][0]["sha256"] = "0" * 64
        check("artifact hash mismatch rejected", not c.submit("t1", "worker", "w1", bad)["ok"])
        bad = wres("t1", fd); bad["replication_structure"] = ""
        check("empty replication_structure rejected", not c.submit("t1", "worker", "w1", bad)["ok"])
        check("wrong agent cannot submit", _raises(lambda: c.submit("t1", "worker", "w9", wres("t1", fd))))
        ok = c.submit("t1", "worker", "w1", wres("t1", fd, followups=[{"task": "use GSE000001 more", "why": "w"},
                                                                       {"task": "read ghost.h5ad", "why": "w"}]))
        check("valid worker result accepted -> submitted", ok["ok"] and ok["state"] == "submitted", ok)

        # reviewer independence
        check("worker cannot review own task", c.claim_next("supervisor", "w1").get("task_id") != "t1")
        r = c.claim_next("supervisor", "s1")
        check("other agent claims review", r.get("task_id") == "t1", r)
        bad = sv("t1", "REVISE")
        check("REVISE without changes rejected", not c.submit("t1", "supervisor", "s1", bad)["ok"])
        res = c.submit("t1", "supervisor", "s1", sv("t1", followups=[{"task": "third", "why": "s"}]))
        check("ACCEPT -> curation (no validation flag)", res["state"] == "awaiting_curation", res)
        c.claim_next("curator", "cur")
        res = c.submit("t1", "curator", "cur", {"task_id": "t1", "entries": [
            {"claim": "X reproduces", "evidence": "t.csv", "status": "established", "limitations": "none"}]})
        check("curation -> accepted, KB grows", res["state"] == "accepted" and len(c.knowledge()) == 1)

        # follow-up caps and triage
        props = [engine.read_json(p) for p in sorted((c.base / "proposals").glob("*.json"))]
        capped = [p for p in props if p.get("by") == "cap"]
        check("follow-up count cap enforced before triage", len(props) == 3 and len(capped) == 1, props)
        it = c.claim_next("triage", "tri")
        pid = it["item_id"]
        rec = engine.read_json(c.base / "proposals" / ("%s.json" % pid))
        rel = c.submit_triage(pid, "tri", {"proposal_id": pid, "decision": "RELEASE", "reason": "ok",
                                           "refined_task": None})
        newt = c.task(rel["released_task_id"])
        check("released follow-up is a stage-1 task at depth 1", newt["stage"] == 1 and newt["followup_depth"] == 1)
        it2 = c.claim_next("triage", "tri")
        rel2 = c.submit_triage(it2["item_id"], "tri", {"proposal_id": it2["item_id"], "decision": "RELEASE",
                                                      "reason": "ok", "refined_task": None})
        t2txt = c.task(rel2["released_task_id"])["text"]
        flagged = [x for x in (newt["text"], t2txt) if "UNVERIFIED REFERENTS" in x]
        check("invented referent flagged; brief-provenanced one not", len(flagged) == 1 and "ghost.h5ad" in flagged[0]
              and "GSE000001" not in flagged[0].split("UNVERIFIED REFERENTS")[1], flagged)

        # gate blocked while tasks are in flight
        g = c.gate(1)
        check("gate fails while tasks in flight", not g["passed"] and any("in flight" in p for p in g["problems"]))

        # revision -> stall (max_revisions=1)
        fd2 = str(c.tdir("t2") / "files")
        c.submit("t2", "worker", "w2", wres("t2", fd2))
        c.claim_next("supervisor", "s1")
        res = c.submit("t2", "supervisor", "s1", sv("t2", "REVISE", ["fix it"]))
        check("REVISE re-queues with revision 1", res["state"] == "queued" and c.status("t2")["revision"] == 1)
        r = c.claim_next("worker", "w2")
        pk = c.packet("t2", "worker")
        check("revision notes carried into packet", "REVISION 1" in pk["task_text"] and "fix it" in pk["task_text"])
        c.submit("t2", "worker", "w2", wres("t2", fd2))
        c.claim_next("supervisor", "s1")
        res = c.submit("t2", "supervisor", "s1", sv("t2", "REVISE", ["still wrong"]))
        check("REVISE beyond max -> stalled", res["state"] == "stalled")

        # finish the follow-ups, then gate passes and opens stage 2
        for tid in [rel["released_task_id"], rel2["released_task_id"]]:
            c.claim_next("worker", "w1")
            f = str(c.tdir(tid) / "files")
            c.submit(tid, "worker", "w1", wres(tid, f))
            c.claim_next("supervisor", "s2")
            c.submit(tid, "supervisor", "s2", sv(tid))
            c.claim_next("curator", "cur")
            c.submit(tid, "curator", "cur", {"task_id": tid, "entries": []})
        g = c.gate(1)
        check("gate passes and opens stage 2", g["passed"] and c.open_stage() == 2, g["problems"])

        # validation REFUTED path
        c.claim_next("worker", "w1")
        f = str(c.tdir("m1") / "files")
        c.submit("m1", "worker", "w1", wres("m1", f, name="METHOD"))
        c.claim_next("supervisor", "s1")
        res = c.submit("m1", "supervisor", "s1", sv("m1"))
        check("positive METHOD with flag -> awaiting_validation", res["state"] == "awaiting_validation")
        check("worker/supervisor cannot validate", c.claim_next("validator", "w1").get("task_id") is None
              and c.claim_next("validator", "s1").get("task_id") is None)
        c.claim_next("validator", "v1")
        badv = {"task_id": "m1", "decision": "REFUTED", "checks": [
            {"check": "batch_or_study_confound", "result": "passed", "evidence_command": "python v.py",
             "detail": "d"}], "commands_run": ["python v.py"], "scripts": ["v.py"], "summary": "s"}
        check("REFUTED without a failed check rejected", not c.submit("m1", "validator", "v1", badv)["ok"])
        open(os.path.join(f, "v.py"), "w").write("print(2)\n")
        badv["checks"][0]["result"] = "failed"
        res = c.submit("m1", "validator", "v1", badv)
        check("REFUTED -> refuted + negative KB entry", res["state"] == "refuted" and
              any(e["status"] == "negative" for e in c.knowledge()), res)
        g = c.gate(2)
        check("refuted task is terminal but does not count as accepted", not g["passed"] and
              any("accepted 0" in p for p in g["problems"]))

        # fork an independent discovery branch at stage 3
        d = c.fork("d2", 3)
        check("fork opens stage 3 with seeds and KB copy", d.open_stage() == 3 and
              {t["id"] for t in d.all_tasks()} == {"d1", "r1"} and len(d.knowledge()) == len(c.knowledge()))
        # discovery: validation CONFIRMED -> novelty -> curation; report -> editor FILE
        d.claim_next("worker", "w1")
        f = str(d.tdir("d1") / "files"); open(os.path.join(f, "v.py"), "w").write("print(3)\n")
        d.submit("d1", "worker", "w1", wres("d1", f, name="DISCOVERY"))
        d.claim_next("supervisor", "s1"); d.submit("d1", "supervisor", "s1", sv("d1"))
        d.claim_next("validator", "v1")
        res = d.submit("d1", "validator", "v1", {"task_id": "d1", "decision": "CONFIRMED", "checks": [
            {"check": "donor_or_sample_driven", "result": "passed", "evidence_command": "python v.py",
             "detail": "leave-one-donor-out"}], "commands_run": ["python v.py"], "scripts": ["v.py"], "summary": "s"})
        check("CONFIRMED -> awaiting_novelty", res["state"] == "awaiting_novelty", res)
        d.claim_next("novelty", "n1")
        badn = {"task_id": "d1", "decision": "KNOWN", "prior_reports": [
            {"identifier": "some paper", "title": "t", "relation": "same_finding", "what_it_shows": "x"}],
            "search_log": ["q"], "summary": "s"}
        check("novelty citation must be a resolvable id", not d.submit("d1", "novelty", "n1", badn)["ok"])
        badn["prior_reports"][0]["identifier"] = "10.1126/science.abe6474"
        badn["decision"] = "PARTIALLY_KNOWN"; badn["prior_reports"][0]["relation"] = "overlapping"
        res = d.submit("d1", "novelty", "n1", badn)
        check("novelty -> awaiting_curation", res["state"] == "awaiting_curation", res)
        d.claim_next("curator", "cur")
        d.submit("d1", "curator", "cur", {"task_id": "d1", "entries": [
            {"claim": "D", "evidence": "e", "status": "established", "limitations": "l"}]})
        check("KB entry records validation + novelty", "validation CONFIRMED; novelty PARTIALLY_KNOWN"
              in d.knowledge()[-1]["checks"])
        d.claim_next("worker", "w1"); f = str(d.tdir("r1") / "files")
        d.submit("r1", "worker", "w1", wres("r1", f, name="NONE", outcome=None, findings=False))
        d.claim_next("supervisor", "s1"); d.submit("r1", "supervisor", "s1", sv("r1"))
        d.claim_next("editor", "e1")
        res = d.submit("r1", "editor", "e1", {"task_id": "r1", "decision": "FILE", "reason": "true to sources"})
        check("report -> filed", res["state"] == "filed")
        check("stage-3 gate passes on filed report", d.gate(3)["passed"])

        # lease expiry returns work
        e = Campaign(root, "lease", "main")
        e.init([{"id": "x", "stage": 1, "text": "x"}], [{"n": 1, "gate": {}}], {"lease_minutes": {"worker": 0}})
        e.claim_next("worker", "a")
        time.sleep(0.05)
        check("expired lease is reclaimable", e.claim_next("worker", "b").get("task_id") == "x")

        # tournament (two filed reports across branches)
        d2 = d.fork("d3", 3)
        first = d2.claim_next("worker", "w1"); second = d2.claim_next("worker", "w4")
        check("fork queue order: oldest stage-3 task first, its report withheld",
              first.get("task_id") == "d1" and "task_id" not in second, (first, second))
        f = str(d2.tdir("d1") / "files"); open(os.path.join(f, "v.py"), "w").write("print(3)\n")
        d2.submit("d1", "worker", "w1", wres("d1", f, name="DISCOVERY"))
        d2.claim_next("supervisor", "s1"); d2.submit("d1", "supervisor", "s1", sv("d1"))
        d2.claim_next("validator", "v1")
        res = d2.submit("d1", "validator", "v1", {"task_id": "d1", "decision": "REFUTED", "checks": [
            {"check": "donor_or_sample_driven", "result": "failed", "evidence_command": "python v.py",
             "detail": "one donor drives it"}], "commands_run": ["python v.py"], "scripts": ["v.py"], "summary": "s"})
        third = d2.claim_next("worker", "w4")
        check("a refuted source still releases its report", res.get("state") == "refuted" and
              third.get("task_id") == "r1", (res, third))
        f = str(d2.tdir("r1") / "files")
        d2.submit("r1", "worker", "w4", wres("r1", f, name="NONE", outcome=None, findings=False))
        d2.claim_next("supervisor", "s1"); d2.submit("r1", "supervisor", "s1", sv("r1"))
        d2.claim_next("editor", "e1"); d2.submit("r1", "editor", "e1", {"task_id": "r1", "decision": "FILE", "reason": "ok"})
        mg = c.make_games(["d2", "d3"])
        check("both orders of each pair scheduled", mg["games"] == 2, mg)
        for _ in range(2):
            it = c.claim_next("judge", "j1")
            g = engine.read_json(c.base / "games" / ("%s.json" % it["item_id"]))
            hi = {"impact": 4, "novelty": 4, "soundness": 4, "actionability": 3}
            lo = {"impact": 5, "novelty": 5, "soundness": 2, "actionability": 5}
            sa, sb = (hi, lo) if g["A"].startswith("d2") else (lo, hi)
            c.submit_game(it["item_id"], "j1", {"game_id": it["item_id"], "scores_a": sa, "scores_b": sb,
                                                "rationale": "r"})
        rk = c.rank()
        check("soundness floor decides the ranking", rk["ranking"][0]["id"] == "d2/r1", rk)

        # report tasks wait until every source task is terminal (found preparing the dry run: s1-90 would have been claimable at once)
        rp = Campaign(root, "rep", "main")
        rp.init([{"id": "a", "stage": 1, "text": "a"},
                 {"id": "rep", "stage": 1, "kind": "report", "text": "r", "flags": {"source_task_ids": ["a"]}}],
                [{"n": 1, "gate": {}}])
        first, second = rp.claim_next("worker", "w1"), rp.claim_next("worker", "w2")
        check("report task withheld until its sources are terminal",
              first.get("task_id") == "a" and "task_id" not in second, (first, second))
        rp.submit("a", "worker", "w1", wres("a", str(rp.tdir("a") / "files")))
        rp.claim_next("supervisor", "s1")
        lazy = dict(sv("a"), commands_rerun=[{"command": "python a.py", "matched": False, "detail": "did not run"}])
        check("ACCEPT without a matched re-run is refused", not rp.submit("a", "supervisor", "s1", lazy)["ok"])
        rp.submit("a", "supervisor", "s1", sv("a"))
        rp.claim_next("curator", "cur")
        rp.submit("a", "curator", "cur", {"task_id": "a", "entries": [
            {"claim": "A", "evidence": "e", "status": "established", "limitations": "l"}]})
        third = rp.claim_next("worker", "w2")
        check("report task released once its sources are accepted", third.get("task_id") == "rep",
              (third, rp.status("a")["state"]))
        check("init rejects unknown source_task_ids", _raises(lambda: Campaign(root, "rep2", "main").init(
            [{"id": "r", "stage": 1, "kind": "report", "text": "r", "flags": {"source_task_ids": ["zz"]}}],
            [{"n": 1, "gate": {}}])))

        # triage may defer a follow-up into a later stage, where it does not hold the parent's gate
        df = Campaign(root, "defer", "main")
        df.init([{"id": "a", "stage": 1, "text": "a"}, {"id": "b", "stage": 2, "text": "b"}],
                [{"n": 1, "gate": {"min_accepted": 1}}, {"n": 2, "gate": {}}])
        df.claim_next("worker", "w1")
        df.submit("a", "worker", "w1", wres("a", str(df.tdir("a") / "files"),
                                             followups=[{"task": "check robustness", "why": "w"}]))
        df.claim_next("supervisor", "s1"); df.submit("a", "supervisor", "s1", sv("a"))
        df.claim_next("curator", "cur")
        df.submit("a", "curator", "cur", {"task_id": "a", "entries": []})
        it = df.claim_next("triage", "tri")
        bad = df.submit_triage(it["item_id"], "tri", {"proposal_id": it["item_id"], "decision": "RELEASE",
                                                       "reason": "r", "refined_task": None, "release_to_stage": 7})
        good = df.submit_triage(it["item_id"], "tri", {"proposal_id": it["item_id"], "decision": "RELEASE",
                                                        "reason": "r", "refined_task": None, "release_to_stage": 2})
        check("deferred follow-up lands in the later stage; unknown stage refused",
              not bad["ok"] and df.task(good["released_task_id"])["stage"] == 2, (bad, good))
        check("a deferred follow-up does not hold the parent's gate", df.gate(1)["passed"])

        # export: post-run record is written from state, one report per filed task per branch
        from harness.export import export
        xo = os.path.join(root, "_export")
        xr = export(root, c.campaign_id, xo)
        check("export writes a report per filed task across branches",
              sorted(os.path.relpath(p, xo) for p in xr["filed_reports"]) ==
              sorted(os.path.join("discovery", b, "r1.md") for b in ("d2", "d3")), xr)
        with open(os.path.join(xo, "results", "campaign_statistics.csv")) as fh:
            last = fh.read().strip().splitlines()[-1].split(",")
        check("export statistics carry a TOTAL row", last[0] == "TOTAL", last)

        # race: 24 processes claiming 10 tasks -> no task claimed twice
        rc = Campaign(root, "race", "main")
        rc.init([{"id": "q%02d" % i, "stage": 1, "text": "q"} for i in range(10)], [{"n": 1, "gate": {}}],
                {"concurrency": {"worker": 100}})
        with Pool(12) as p:
            got = p.map(_claim, [(root, "a%02d" % i) for i in range(24)])
        got = [g for g in got if g]
        check("no double claims under 24-way contention", len(got) == len(set(got)) == 10, sorted(got))
    finally:
        shutil.rmtree(root, ignore_errors=True)
    n_ok = sum(1 for _, ok, _ in RESULTS if ok)
    for name, ok, detail in RESULTS:
        print(("PASS " if ok else "FAIL ") + name + ("" if ok else "   " + str(detail)[:300]))
    print("%d/%d checks passing" % (n_ok, len(RESULTS)))
    return 0 if n_ok == len(RESULTS) else 1


def _raises(f):
    try:
        f()
    except (HarnessError, Exception):
        return True
    return False


if __name__ == "__main__":
    sys.exit(main())
