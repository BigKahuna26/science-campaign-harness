"""Write the post-run record of a campaign from its state directory. Read-only on state; stdlib only.

  python harness/cli.py export --out <dir>      # default: the repository root (results/, methods/, ...)

Outputs (relative to <dir>):
  results/campaign_statistics.md|csv  per branch and in total (tasks, follow-ups, sessions, wall clock, reports comparable to Yoon et al.): research tasks,
                                      agent-generated follow-ups, agent sessions (claims), agents,
                                      submissions rejected by the harness, revisions, filed reports, wall clock
  results/tasks.csv                   one row per task and branch: state, verdict, every reviewer decision
  results/gates.csv                   every gate attempt
  methods/leaderboard.csv             method tasks scored by the frozen scorer (composite and C1-C7)
  knowledge_base/knowledge.md         the curated knowledge base of each branch
  discovery/<branch>/<task>.md        one report per FILED task, assembled from the worker result and the
                                      supervisor, validator, novelty and curator records
Nothing here re-judges anything: every value is copied from a record an agent or the scorer wrote.
"""
import csv
import glob
import json
import os
from pathlib import Path


def _rj(p, default=None):
    try:
        with open(p) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _events(base):
    out = []
    p = base / "events.jsonl"
    if p.exists():
        for line in p.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def _branches(root, campaign_id):
    croot = Path(root) / campaign_id
    return sorted(p.parent.name for p in croot.glob("*/config.json"))


def _task_rows(base, branch):
    rows = []
    for tj in sorted(glob.glob(str(base / "tasks" / "*" / "task.json"))):
        td = Path(tj).parent
        t, st = _rj(tj, {}), _rj(td / "status.json", {})
        r = st.get("revision", 0)
        res = _rj(td / ("result.r%d.json" % r)) or {}
        rev = _rj(td / ("review.r%d.json" % r)) or {}
        val, nov = _rj(td / "validation.json") or {}, _rj(td / "novelty.json") or {}
        edit, score = _rj(td / "edit.json") or {}, _rj(td / "score.json") or {}
        v = res.get("verdict") or {}
        rows.append({
            "branch": branch, "task_id": t.get("id"), "stage": t.get("stage"), "kind": t.get("kind"),
            "title": t.get("title"), "source": t.get("source"), "parent_id": t.get("parent_id") or "",
            "state": st.get("state"), "revision": r, "worker": (st.get("agents") or {}).get("worker_r%d" % r, ""),
            "verdict": v.get("name", ""), "outcome": v.get("outcome", ""), "verdict_value": v.get("value", ""),
            "blocked": res.get("blocked", ""), "supervisor": rev.get("decision", ""),
            "validator": val.get("decision", ""), "novelty": nov.get("decision", ""),
            "editor": edit.get("decision", ""),
            "composite": score.get("composite", "") if score else "",
            "_dir": td, "_task": t, "_status": st, "_res": res, "_rev": rev, "_val": val, "_nov": nov,
            "_score": score, "_cur": _rj(td / "curation.json") or {}})
    return rows


def _stats(branch, rows, ev):
    claims = [e for e in ev if e.get("action") == "claim"]
    ts = [e["t"] for e in ev if "t" in e]
    return {"branch": branch, "research_tasks": len(rows),
            "agent_generated_followups": sum(1 for r in rows if r["source"] not in ("seed", None)),
            "agent_sessions_claims": len(claims), "distinct_agents": len({e.get("agent") for e in claims}),
            "submissions": sum(1 for e in ev if e.get("action") == "submit"),
            "submissions_rejected": sum(1 for e in ev if e.get("action") == "submit_rejected"),
            "leases_expired": sum(1 for e in ev if e.get("action") == "lease_expired"),
            "revisions": sum(int(r["revision"] or 0) for r in rows),
            "accepted_or_later": sum(1 for r in rows if r["supervisor"] == "ACCEPT"),
            "filed_reports": sum(1 for r in rows if r["state"] == "filed"),
            "wall_clock_hours": round((max(ts) - min(ts)) / 3600.0, 2) if ts else 0.0}


def _report(r):
    t, res, rev, val, nov, cur = r["_task"], r["_res"], r["_rev"], r["_val"], r["_nov"], r["_cur"]
    v = res.get("verdict") or {}
    L = ["# %s - %s" % (t.get("id"), t.get("title")), "",
         "Branch `%s`, stage %s, %s task (%s%s). Worker `%s`, revision %s." % (
             r["branch"], t.get("stage"), t.get("kind"), t.get("source"),
             (", follow-up of %s" % t["parent_id"]) if t.get("parent_id") else "", r["worker"], r["revision"]), "",
         "## Verdict", "%s: **%s** (value %s). %s" % (v.get("name"), v.get("outcome"), v.get("value"),
                                                     v.get("reason", "")), "",
         "## Summary", res.get("summary", ""), "", "## Replication structure",
         res.get("replication_structure", ""), "", "## Findings"]
    for f in res.get("findings", []):
        L.append("- %s  \n  evidence: `%s`" % (f.get("claim", f), f.get("evidence_command", "")))
    L += ["", "## Review record",
          "- Supervisor: %s (confidence %s)" % (rev.get("decision", "-"), rev.get("confidence", "-")),
          "- Statistical validator: %s%s" % (val.get("decision", "not required"),
                                             (" - " + val["summary"]) if val.get("summary") else ""),
          "- Novelty check: %s%s" % (nov.get("decision", "not required"),
                                     (" - " + nov["summary"]) if nov.get("summary") else "")]
    for p in nov.get("prior_reports", []) or []:
        L.append("  - prior: %s" % (p if isinstance(p, str) else json.dumps(p)))
    if r["_score"]:
        L.append("- Frozen scorer composite: %s" % r["_score"].get("composite"))
    if cur.get("entries"):
        L += ["", "## Curated knowledge and limitations"]
        L += ["- [%s] %s (limitations: %s)" % (e["status"], e["claim"], e["limitations"]) for e in cur["entries"]]
    if res.get("analyst_supplied"):
        L += ["", "## Analyst-supplied inputs (not derived from data)"]
        L += ["- %s" % (a if isinstance(a, str) else json.dumps(a)) for a in res["analyst_supplied"]]
    L += ["", "## Artifacts", "Files are in the campaign state under `%s/files/`." % r["_dir"].name]
    for a in res.get("artifacts", []):
        L.append("- `%s` sha256 %s" % (a.get("path"), (a.get("sha256") or "")[:12]))
    return "\n".join(L) + "\n"


def _write_csv(path, rows, cols):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def export(root, campaign_id, out_dir):
    out = Path(out_dir)
    all_rows, stats, gates, kb_md, written = [], [], [], [], []
    for b in _branches(root, campaign_id):
        base = Path(root) / campaign_id / b
        rows, ev = _task_rows(base, b), _events(base)
        all_rows += rows
        stats.append(_stats(b, rows, ev))
        gates += [{"branch": b, "stage": e.get("stage"), "passed": e.get("passed"), "t": e.get("t")}
                  for e in ev if e.get("action") == "gate"]
        kb = _rj(base / "knowledge.json", []) or []
        kb_md += ["## Branch `%s` (%d entries)" % (b, len(kb)), ""]
        kb_md += ["- [%s] %s  \n  evidence: %s; limitations: %s; source: %s" % (
            e.get("status"), e.get("claim"), e.get("evidence"), e.get("limitations"), e.get("provenance_task_id", ""))
            for e in kb] + [""]
        for r in rows:
            if r["state"] == "filed":
                p = out / "discovery" / b / ("%s.md" % r["task_id"])
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(_report(r))
                written.append(str(p))
    if stats:
        keys = [k for k in stats[0] if k != "branch"]
        tot = {"branch": "TOTAL"}
        for k in keys:
            tot[k] = round(sum(s[k] for s in stats), 2) if k != "wall_clock_hours" else max(s[k] for s in stats)
        stats.append(tot)
        _write_csv(out / "results" / "campaign_statistics.csv", stats, ["branch"] + keys)
        md = ["# Campaign statistics", "", "Copied from the harness event log. 'Agent sessions' counts claims (one",
              "claimed unit of work); wall clock spans the first to the last event of each branch.", "",
              "| " + " | ".join(["branch"] + keys) + " |", "|" + "---|" * (len(keys) + 1)]
        md += ["| " + " | ".join(str(s[k]) for k in ["branch"] + keys) + " |" for s in stats]
        (out / "results" / "campaign_statistics.md").write_text("\n".join(md) + "\n")
    cols = ["branch", "task_id", "stage", "kind", "title", "source", "parent_id", "state", "revision", "worker",
            "verdict", "outcome", "verdict_value", "blocked", "supervisor", "validator", "novelty", "editor",
            "composite"]
    _write_csv(out / "results" / "tasks.csv", all_rows, cols)
    _write_csv(out / "results" / "gates.csv", gates, ["branch", "stage", "passed", "t"])
    lb = []
    for r in all_rows:
        s = r["_score"]
        if r["kind"] == "method" and s:
            row = {"branch": r["branch"], "task_id": r["task_id"], "title": r["title"], "state": r["state"],
                   "outcome": r["outcome"], "composite": s.get("composite"),
                   "partial_composite": s.get("partial_composite"), "complete": s.get("complete")}
            for k, c in sorted((s.get("criteria") or {}).items()):
                row[k] = c.get("value") if isinstance(c, dict) else c
            lb.append(row)
    lb.sort(key=lambda x: -(x["composite"] if isinstance(x["composite"], (int, float)) else -1))
    lcols = ["branch", "task_id", "title", "state", "outcome", "composite", "partial_composite", "complete",
             "C1", "C2", "C3", "C4", "C5", "C6", "C7"]
    _write_csv(out / "methods" / "leaderboard.csv", lb, lcols)
    (out / "knowledge_base").mkdir(parents=True, exist_ok=True)
    (out / "knowledge_base" / "knowledge.md").write_text("# Curated knowledge base\n\n" + "\n".join(kb_md))
    return {"branches": [s["branch"] for s in stats if s["branch"] != "TOTAL"], "tasks": len(all_rows),
            "filed_reports": written, "methods_scored": len(lb), "out": str(out)}
