#!/usr/bin/env python3
"""Campaign CLI. Every agent, whatever model or tool drives it, interacts with the campaign
ONLY through these commands. Output is JSON on stdout.

  export CAMPAIGN_STATE=/abs/path/outside/every/worktree     # shared by all agents
  python harness/cli.py init      --campaign-dir campaign
  python harness/cli.py status
  python harness/cli.py next      --role worker --agent w01          # claim + print work packet
  python harness/cli.py schema    --role worker                       # exact JSON to submit (no state needed)
  python harness/cli.py validate  --role worker --task T --file result.json   # offline pre-submit check
  python harness/cli.py submit    --role worker --agent w01 --task T --file result.json
  python harness/cli.py heartbeat --task T --agent w01                # extend a long lease
  python harness/cli.py gate      --stage 1                           # scripted stage gate
  python harness/cli.py fork      --name d2 --from-stage 3            # independent discovery branch
  python harness/cli.py tournament make --branches main,d2,d3 ; ... tournament rank
  python harness/cli.py export    [--out DIR]   # results/ methods/ knowledge_base/ discovery/ from state
Roles: worker supervisor validator novelty curator editor triage judge.
Common flags: --campaign ID (default from $CAMPAIGN_ID or campaign.toml), --branch B (default main).
"""
import argparse
import glob
import hashlib
import importlib.util
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from harness import engine, schemas  # noqa: E402
from harness.engine import Campaign, HarnessError  # noqa: E402

try:
    import tomllib
except ImportError:  # python < 3.11
    import tomli as tomllib  # type: ignore

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def out(obj, code=0):
    print(json.dumps(obj, indent=1, default=str))
    sys.exit(code)


def load_campaign_def(cdir):
    cdir = os.path.abspath(cdir)
    with open(os.path.join(cdir, "campaign.toml"), "rb") as fh:
        spec = tomllib.load(fh)
    tasks = []
    for p in sorted(glob.glob(os.path.join(cdir, spec.get("tasks_glob", "tasks/**/*.md")), recursive=True)):
        raw = open(p).read()
        if not raw.startswith("+++"):
            raise HarnessError("task card %s lacks +++ TOML front matter" % p)
        _, fm, body = raw.split("+++", 2)
        meta = tomllib.loads(fm)
        for k in ("id", "stage"):
            if k not in meta:
                raise HarnessError("task card %s missing %s" % (p, k))
        meta["text"] = body.strip()
        meta["card_path"] = os.path.relpath(p, REPO)
        tasks.append(meta)
    ids = [t["id"] for t in tasks]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        raise HarnessError("duplicate task ids: %s" % dup)
    brief = open(os.path.join(cdir, spec.get("brief", "brief.md"))).read()
    hashes = {"brief_sha256": hashlib.sha256(brief.encode()).hexdigest(),
              "tasks_sha256": hashlib.sha256("".join(t["id"] + t["text"] for t in tasks).encode()).hexdigest()}
    for k, rel in (spec.get("frozen_files") or {}).items():  # e.g. the benchmark scorer
        with open(os.path.join(REPO, rel), "rb") as fh:
            hashes[k] = hashlib.sha256(fh.read()).hexdigest()
    return spec, tasks, brief, hashes


def load_hooks(cdir):
    spec_path = os.path.join(os.path.abspath(cdir), "campaign.toml")
    if not os.path.exists(spec_path):
        return None
    with open(spec_path, "rb") as fh:
        spec = tomllib.load(fh)
    hp = spec.get("hooks")
    if not hp:
        return None
    p = os.path.join(os.path.abspath(cdir), hp)
    s = importlib.util.spec_from_file_location("campaign_hooks", p)
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


def main():
    ap = argparse.ArgumentParser(description="model-agnostic campaign harness")
    ap.add_argument("cmd")
    ap.add_argument("sub", nargs="?")
    ap.add_argument("--state", default=os.environ.get("CAMPAIGN_STATE"))
    ap.add_argument("--campaign", default=os.environ.get("CAMPAIGN_ID"))
    ap.add_argument("--campaign-dir", default=os.environ.get("CAMPAIGN_DIR", os.path.join(REPO, "campaign")))
    ap.add_argument("--branch", default=os.environ.get("CAMPAIGN_BRANCH", "main"))
    ap.add_argument("--role")
    ap.add_argument("--agent")
    ap.add_argument("--task")
    ap.add_argument("--item")
    ap.add_argument("--file")
    ap.add_argument("--stage", type=int)
    ap.add_argument("--name")
    ap.add_argument("--from-stage", type=int)
    ap.add_argument("--branches")
    ap.add_argument("--out", help="export: output directory (default: repository root)")
    a = ap.parse_args()
    try:
        if a.cmd in ("schema", "validate"):
            names = None
            try:
                spec, _, _, _ = load_campaign_def(a.campaign_dir)
                names = (spec.get("config") or {}).get("verdict_names")
            except Exception:
                pass
            sch = schemas.worker_schema(names) if a.role == "worker" else schemas.ROLE_SCHEMAS[a.role]
            if a.cmd == "schema":
                out(sch)
            from harness.jsonschema_lite import validate as _validate
            from harness import rules as _rules
            payload = json.load(open(a.file))
            probs = _validate(sch, payload)
            if not probs and a.role in _rules.CHECKERS:
                probs = _rules.CHECKERS[a.role](payload, expected_task_id=a.task)
            out({"ok": not probs, "problems": probs,
                 "note": "offline check of schema + cross-field rules only; submit also re-hashes files and runs hooks"},
                0 if not probs else 2)
        if not a.campaign:
            spec, _, _, _ = load_campaign_def(a.campaign_dir)
            a.campaign = spec["id"]
        c = Campaign(a.state, a.campaign, a.branch)
        hooks = load_hooks(a.campaign_dir)

        if a.cmd == "init":
            spec, tasks, brief, hashes = load_campaign_def(a.campaign_dir)
            cfg = c.init(tasks, spec["stages"], spec.get("config"), brief, hashes)
            out({"initialised": str(c.base), "tasks": len(tasks), "open_stage": c.open_stage(),
                 "concurrency": cfg["concurrency"], "hashes": hashes})
        if a.cmd == "status":
            ts = c.all_tasks()
            by = {}
            for t in ts:
                by.setdefault("stage%d" % t["stage"], {}).setdefault(t["_status"]["state"], []).append(t["id"])
            props = [engine.read_json(p) for p in glob.glob(str(c.base / "proposals" / "*.json"))]
            out({"campaign": a.campaign, "branch": a.branch, "open_stage": c.open_stage(), "tasks": by,
                 "proposals": {"pending": sum(1 for p in props if p.get("decision") is None),
                               "released": sum(1 for p in props if p.get("decision") == "RELEASE"),
                               "rejected": sum(1 for p in props if p.get("decision") == "REJECT")},
                 "live_claims": {r: c.live_claims(r) for r in c.config["concurrency"]},
                 "knowledge_entries": len(c.knowledge()),
                 "waiting_on_sources": [t["id"] for t in ts if t["_status"]["state"] == "queued"
                                        and not c.sources_settled(t)]})
        if a.cmd == "next":
            r = c.claim_next(a.role, a.agent)
            if "task_id" in r:
                pk = c.packet(r["task_id"], a.role)
                pk["submit_with"] = ("python harness/cli.py submit --role %s --agent %s --task %s --file <json> "
                                     "--branch %s" % (a.role, a.agent, r["task_id"], a.branch))
                pk["schema_with"] = "python harness/cli.py schema --role %s" % a.role
                pk["role_prompt"] = os.path.join("harness", "roles", "%s.md" % a.role)
                out(pk)
            if "item_id" in r:
                pk = c.triage_packet(r["item_id"]) if a.role == "triage" else c.game_packet(r["item_id"])
                pk["submit_with"] = ("python harness/cli.py submit --role %s --agent %s --item %s --file <json> "
                                     "--branch %s" % (a.role, a.agent, r["item_id"], a.branch))
                pk["role_prompt"] = os.path.join("harness", "roles", "%s.md" % a.role)
                out(pk)
            out(r)
        if a.cmd == "show":
            out(c.packet(a.task, a.role or "worker"))
        if a.cmd == "heartbeat":
            c.heartbeat(a.task, a.agent)
            out({"ok": True})
        if a.cmd == "submit":
            payload = json.load(open(a.file))
            if a.role == "triage":
                out(c.submit_triage(a.item, a.agent, payload))
            if a.role == "judge":
                out(c.submit_game(a.item, a.agent, payload))
            hook = getattr(hooks, "on_worker_submit", None) if hooks else None
            r = c.submit(a.task, a.role, a.agent, payload, hook=hook if a.role == "worker" else None)
            out(r, 0 if r["ok"] else 2)
        if a.cmd == "gate":
            plugin = getattr(hooks, "gate_plugin", None) if hooks else None
            r = c.gate(a.stage, plugin=plugin)
            out(r, 0 if r["passed"] else 1)
        if a.cmd == "fork":
            ch = c.fork(a.name, a.from_stage)
            out({"forked": str(ch.base), "open_stage": ch.open_stage()})
        if a.cmd == "export":
            from harness.export import export as _export
            out(_export(c.root, a.campaign, a.out or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        if a.cmd == "kb":
            out(c.knowledge())
        if a.cmd == "tournament":
            if a.sub == "make":
                out(c.make_games(a.branches.split(",")))
            if a.sub == "rank":
                out(c.rank())
        out({"error": "unknown command %s" % a.cmd}, 64)
    except HarnessError as e:
        out({"error": str(e)}, 3)


if __name__ == "__main__":
    main()
