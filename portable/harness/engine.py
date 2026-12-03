"""File-based campaign state machine.

Every mutation goes through this module, under a per-object lock file created with
O_CREAT|O_EXCL, and every JSON write is temp-file + os.replace. That makes the queue safe
for many agents in many processes (and many git worktrees) sharing one state directory on
a local disk. The state directory MUST be outside any worktree: set CAMPAIGN_STATE.

Task life cycle (a task's `state` field):

  queued -> in_progress -> submitted -> in_review --ACCEPT--> [awaiting_validation -> in_validation]
     ^                                    |                    [awaiting_novelty -> in_novelty]
     +---------- REVISE (<= max) ---------+                    awaiting_curation -> in_curation -> accepted
                 REVISE (> max) -> stalled                      (reports: awaiting_edit -> in_edit -> filed|held)
  validator REFUTED -> refuted (terminal; recorded as a negative in the knowledge base)

A claim is a lease. An expired lease returns the task to the state it was claimed from, so
a crashed agent never strands work. Rules carried over from the source harness:
  * a reviewer never sees the worker's reasoning, only the task and the submitted JSON, and
    must be a different agent id from the worker (validator/novelty: different from both);
  * only "ok" submissions count -- schema-valid AND cross-field coherent;
  * follow-ups come only from accepted tasks; depth and count caps are enforced here,
    BEFORE triage is consulted; released follow-ups carry an unverified-referent warning;
  * a stage opens only after the previous stage's scripted gate passes, and a gate cannot
    pass while tasks of its stage are still in flight.
"""
import glob
import hashlib
import json
import os
import time
from pathlib import Path

from . import rules, schemas
from .jsonschema_lite import validate

TERMINAL = {"accepted", "stalled", "refuted", "filed", "held"}
WAITING_FOR = {  # role -> state it claims from
    "worker": "queued", "supervisor": "submitted", "validator": "awaiting_validation",
    "novelty": "awaiting_novelty", "curator": "awaiting_curation", "editor": "awaiting_edit"}
ACTIVE_STATE = {"worker": "in_progress", "supervisor": "in_review", "validator": "in_validation",
                "novelty": "in_novelty", "curator": "in_curation", "editor": "in_edit"}
DEFAULTS = {
    "max_revisions": 2, "max_followups": 40, "max_followup_depth": 2,
    "lease_minutes": {"worker": 120, "supervisor": 45, "validator": 90, "novelty": 45,
                      "curator": 20, "editor": 20, "triage": 15, "judge": 15},
    "concurrency": {"worker": 8, "supervisor": 4, "validator": 3, "novelty": 3, "curator": 1,
                    "editor": 1, "triage": 1, "judge": 4},
    "kb_max_entries": 40, "kb_max_chars": 6000,
    "verdict_names": schemas.VERDICT_NAMES,
}


class HarnessError(Exception):
    pass


def now():
    return time.time()


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp%d" % os.getpid())
    with open(tmp, "w") as fh:
        json.dump(obj, fh, indent=1, default=str)
    os.replace(tmp, path)


def _clip(s, n):
    """Shorten at a word boundary and mark the cut, so a truncated field never reads as complete."""
    s = s or ""
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0] + " [...]"


def read_json(path, default=None):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


class Lock:
    """Short-held mutual exclusion over one object. Stale locks (holder died) are broken
    after `stale` seconds."""

    def __init__(self, path, stale=60, wait=30):
        self.path, self.stale, self.wait = str(path), stale, wait

    def __enter__(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        t0 = now()
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, ("%d %f" % (os.getpid(), now())).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if now() - os.path.getmtime(self.path) > self.stale:
                        os.remove(self.path)
                        continue
                except OSError:
                    continue
                if now() - t0 > self.wait:
                    raise HarnessError("could not acquire lock %s" % self.path)
                time.sleep(0.05)

    def __exit__(self, *a):
        try:
            os.remove(self.path)
        except OSError:
            pass


class Campaign:
    def __init__(self, state_root, campaign_id, branch="main"):
        if not state_root:
            raise HarnessError("no state directory: set CAMPAIGN_STATE to an absolute path "
                               "OUTSIDE every git worktree (all agents must share it)")
        self.root = Path(state_root).expanduser().resolve()
        self.campaign_id, self.branch = campaign_id, branch
        self.base = self.root / campaign_id / branch

    # ---------- paths / config ----------
    def tdir(self, tid):
        return self.base / "tasks" / tid

    @property
    def config(self):
        c = read_json(self.base / "config.json")
        if c is None:
            raise HarnessError("campaign %s/%s not initialised at %s" % (self.campaign_id, self.branch, self.base))
        return c

    def event(self, action, **kw):
        rec = dict(t=now(), action=action, **kw)
        with open(self.base / "events.jsonl", "a") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")

    # ---------- init / branches ----------
    def init(self, tasks, stages, config=None, brief_text="", hashes=None):
        if (self.base / "config.json").exists():
            raise HarnessError("already initialised: %s" % self.base)
        ids = {t["id"] for t in tasks}
        for t in tasks:
            bad = [x for x in (t.get("flags") or {}).get("source_task_ids", []) if x not in ids]
            if bad:
                raise HarnessError("task %s lists unknown source_task_ids %s" % (t["id"], bad))
        cfg = json.loads(json.dumps(DEFAULTS))
        for k, v in (config or {}).items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
        cfg.update({"campaign_id": self.campaign_id, "branch": self.branch, "created_at": now(),
                    "stages": stages, "hashes": hashes or {},
                    "declared_tasks": [[t["id"], t["text"][:400]] for t in tasks]})
        self.base.mkdir(parents=True, exist_ok=True)
        write_json(self.base / "config.json", cfg)
        (self.base / "brief.md").write_text(brief_text or "")
        write_json(self.base / "gates.json", {"open_stage": min(s["n"] for s in stages), "results": []})
        write_json(self.base / "knowledge.json", [])
        write_json(self.base / "counters.json", {"followups_released": 0, "proposals": 0})
        for t in tasks:
            self._new_task(t)
        self.event("init", n_tasks=len(tasks))
        return cfg

    def fork(self, new_branch, from_stage):
        """Independent discovery branch: same config and knowledge base at fork time, the
        seed tasks of stages >= from_stage re-queued fresh. Earlier stages' accepted results
        stay readable in the parent branch; they are not re-run."""
        src = self.config
        child = Campaign(self.root, self.campaign_id, new_branch)
        if (child.base / "config.json").exists():
            raise HarnessError("branch exists: %s" % new_branch)
        seeds = [read_json(p) for p in sorted(glob.glob(str(self.base / "tasks" / "*" / "task.json")))]
        seeds = [t for t in seeds if t.get("source") == "seed" and t["stage"] >= from_stage]
        cfg = {k: v for k, v in src.items() if k not in ("campaign_id", "branch", "created_at", "stages",
                                                          "hashes", "declared_tasks")}
        cfg["forked_from"] = {"branch": self.branch, "at": now(), "from_stage": from_stage}
        stages = [s for s in src["stages"] if s["n"] >= from_stage]
        child.init([{k: t[k] for k in ("id", "stage", "kind", "title", "text", "flags")} for t in seeds],
                   stages, cfg, (self.base / "brief.md").read_text(), src.get("hashes"))
        write_json(child.base / "knowledge.json", read_json(self.base / "knowledge.json", []))
        self.event("fork", branch=new_branch, from_stage=from_stage)
        return child

    def _new_task(self, t, source="seed", parent_id=None, depth=0):
        tid = t["id"]
        if (self.tdir(tid) / "task.json").exists():
            raise HarnessError("duplicate task id %s" % tid)
        task = {"id": tid, "stage": int(t["stage"]), "kind": t.get("kind", "analysis"),
                "title": t.get("title", tid), "text": t["text"], "flags": t.get("flags", {}),
                "source": source, "parent_id": parent_id, "followup_depth": depth,
                "revision_notes": [], "created_at": now()}
        write_json(self.tdir(tid) / "task.json", task)
        write_json(self.tdir(tid) / "status.json", {"state": "queued", "revision": 0, "history": [],
                                                   "agents": {}})
        (self.tdir(tid) / "files").mkdir(parents=True, exist_ok=True)
        return task

    # ---------- reads ----------
    def task(self, tid):
        t = read_json(self.tdir(tid) / "task.json")
        if t is None:
            raise HarnessError("no such task %s" % tid)
        return t

    def status(self, tid):
        return read_json(self.tdir(tid) / "status.json")

    def all_tasks(self):
        out = []
        for p in sorted(glob.glob(str(self.base / "tasks" / "*" / "task.json"))):
            t = read_json(p)
            if t:
                t["_status"] = read_json(Path(p).with_name("status.json"))
                out.append(t)
        return out

    def open_stage(self):
        return read_json(self.base / "gates.json")["open_stage"]

    def knowledge(self):
        return read_json(self.base / "knowledge.json", [])

    def render_knowledge(self):
        cfg = self.config
        kb = self.knowledge()[-cfg["kb_max_entries"]:]
        # Newest first; whole entries only (a limitation cut mid-sentence is worse than none). Older entries that
        # do not fit are counted, and `python harness/cli.py kb` prints the full knowledge base.
        out, used, dropped = [], 0, 0
        for e in reversed(kb):
            line = "- [%s] %s (evidence: %s; limits: %s; task %s%s)" % (
                e.get("status"), e.get("claim"), _clip(e.get("evidence"), 300), _clip(e.get("limitations"), 400),
                e.get("provenance_task_id"), "; " + e["checks"] if e.get("checks") else "")
            if used + len(line) + 1 > cfg["kb_max_chars"]:
                dropped += 1
                continue
            out.append(line); used += len(line) + 1
        if dropped:
            out.append("- (%d older entries omitted; run `python harness/cli.py kb` for all)" % dropped)
        return "\n".join(out)

    # ---------- leases ----------
    def _expire(self, tid, st):
        c = st.get("claim")
        if c and c["expires_at"] < now():
            st["history"].append({"t": now(), "event": "lease_expired", "role": c["role"], "agent": c["agent"]})
            st["state"] = WAITING_FOR[c["role"]]
            st["claim"] = None
            self.event("lease_expired", task=tid, role=c["role"], agent=c["agent"])
            return True
        return False

    def live_claims(self, role):
        n = 0
        for t in self.all_tasks():
            c = (t["_status"] or {}).get("claim")
            if c and c["role"] == role and c["expires_at"] >= now():
                n += 1
        if role in ("triage", "judge"):
            sub = "proposals" if role == "triage" else "games"
            for p in glob.glob(str(self.base / sub / "*.json")):
                c = (read_json(p) or {}).get("claim")
                if c and c["expires_at"] >= now():
                    n += 1
        return n

    # ---------- claim ----------
    def claim_next(self, role, agent):
        if role in ("triage", "judge"):
            return self._claim_item(role, agent)
        if role not in WAITING_FOR:
            raise HarnessError("unknown role %s" % role)
        cfg = self.config
        if self.live_claims(role) >= cfg["concurrency"][role]:
            return {"wait": "concurrency cap for %s reached (%d live)" % (role, cfg["concurrency"][role])}
        ostage = self.open_stage()
        cands = sorted(self.all_tasks(), key=lambda t: (t["stage"], t["followup_depth"], t["created_at"]))
        for t in cands:
            if t["stage"] > ostage:
                continue
            if role == "worker" and not self.sources_settled(t):
                continue  # a report task waits until every source task is terminal
            with Lock(self.tdir(t["id"]) / ".lock"):
                st = self.status(t["id"])
                self._expire(t["id"], st)
                if st["state"] != WAITING_FOR[role]:
                    write_json(self.tdir(t["id"]) / "status.json", st)
                    continue
                ag = st["agents"]
                if role == "supervisor" and agent == ag.get("worker_r%d" % st["revision"]):
                    continue
                if role in ("validator", "novelty") and agent in (
                        ag.get("worker_r%d" % st["revision"]), ag.get("supervisor_r%d" % st["revision"])):
                    continue
                lease = cfg["lease_minutes"][role] * 60
                st["claim"] = {"role": role, "agent": agent, "claimed_at": now(), "expires_at": now() + lease}
                st["state"] = ACTIVE_STATE[role]
                st["history"].append({"t": now(), "event": "claimed", "role": role, "agent": agent})
                write_json(self.tdir(t["id"]) / "status.json", st)
                self.event("claim", task=t["id"], role=role, agent=agent)
                return {"task_id": t["id"], "role": role, "revision": st["revision"]}
        return {"none": "no %s work available in open stage %d" % (role, ostage)}

    def sources_settled(self, t):
        srcs = (t.get("flags") or {}).get("source_task_ids") or []
        return all((self.status(x) or {}).get("state") in TERMINAL for x in srcs)

    def heartbeat(self, tid, agent):
        with Lock(self.tdir(tid) / ".lock"):
            st = self.status(tid)
            c = st.get("claim")
            if not c or c["agent"] != agent:
                raise HarnessError("%s holds no claim on %s" % (agent, tid))
            c["expires_at"] = now() + self.config["lease_minutes"][c["role"]] * 60
            write_json(self.tdir(tid) / "status.json", st)

    def _require_claim(self, st, tid, role, agent):
        c = st.get("claim")
        if not c or c["role"] != role or c["agent"] != agent:
            raise HarnessError("%s does not hold the %s claim on %s (claim: %s)" % (agent, role, tid, c))
        if c["expires_at"] < now():
            raise HarnessError("lease expired on %s; claim it again" % tid)

    # ---------- packets: what an agent is shown ----------
    def packet(self, tid, role):
        t, st = self.task(tid), self.status(tid)
        txt = t["text"]
        for i, note in enumerate(t["revision_notes"], 1):
            txt += "\n\nREVISION %d. A reviewer returned this task. Address every item, then resubmit:\n- %s" % (
                i, "\n- ".join(note))
        pk = {"campaign": self.campaign_id, "branch": self.branch, "task_id": tid, "stage": t["stage"],
              "kind": t["kind"], "role": role, "revision": st["revision"], "task_text": txt,
              "files_dir": str(self.tdir(tid) / "files"), "knowledge": self.render_knowledge(),
              # The brief travels with every packet: hit criteria, disqualifiers and controls are what the
              # supervisor will judge against (dry-run finding: workers had to grep the repo for them).
              "brief": (self.base / "brief.md").read_text() if (self.base / "brief.md").exists() else ""}
        if t.get("parent_id"):  # follow-ups see where their parent's code and outputs are
            par, pst = t["parent_id"], self.status(t["parent_id"]) or {}
            pres = read_json(self.tdir(par) / ("result.r%d.json" % pst.get("revision", 0))) or {}
            pk["parent"] = {"task_id": par, "files_dir": str(self.tdir(par) / "files"),
                            "scripts": pres.get("scripts", []), "commands_run": pres.get("commands_run", []),
                            "summary": pres.get("summary", "")}
        r = st["revision"]
        if role != "worker":
            pk["worker_result"] = read_json(self.tdir(tid) / ("result.r%d.json" % r))
        if role in ("validator", "novelty", "curator", "editor"):
            pk["supervisor_review"] = read_json(self.tdir(tid) / ("review.r%d.json" % r))
            pk["score"] = read_json(self.tdir(tid) / "score.json")
        if role in ("novelty", "curator", "editor"):
            pk["validation"] = read_json(self.tdir(tid) / "validation.json")
        if role in ("curator", "editor"):
            pk["novelty"] = read_json(self.tdir(tid) / "novelty.json")
        if role == "editor":
            pk["sources"] = [{"task_id": s, "summary": ((read_json(self.tdir(s) / ("result.r%d.json" % (
                (self.status(s) or {}).get("revision", 0)))) or {}).get("summary") or "")[:400],
                "state": (self.status(s) or {}).get("state")} for s in t["flags"].get("source_task_ids", [])]
        return pk

    # ---------- submissions ----------
    def _worker_schema(self):
        return schemas.worker_schema(self.config.get("verdict_names"))

    def submit(self, tid, role, agent, payload, hook=None):
        """Validate and record one role's submission. Returns {ok, problems, next_state}."""
        schema = self._worker_schema() if role == "worker" else schemas.ROLE_SCHEMAS[role]
        with Lock(self.tdir(tid) / ".lock"):
            st, t = self.status(tid), self.task(tid)
            self._require_claim(st, tid, role, agent)
            problems = validate(schema, payload)
            if not problems and role in rules.CHECKERS:
                problems = rules.CHECKERS[role](payload, expected_task_id=tid)
            if not problems and role in ("worker", "validator"):
                problems = self._check_files(tid, payload)
            if not problems and role == "supervisor" and payload["decision"] == "ACCEPT":
                wr = read_json(self.tdir(tid) / ("result.r%d.json" % st["revision"])) or {}
                if wr.get("commands_run") and not wr.get("blocked") and not any(
                        c.get("matched") for c in payload.get("commands_rerun", [])):
                    problems = ["ACCEPT needs at least one worker command re-run by you with matched = true "
                                "(commands_rerun); otherwise REVISE or keep reviewing"]
            if not problems and role == "worker" and hook is not None:
                problems = hook(t, payload, str(self.tdir(tid) / "files"), self.tdir(tid)) or []
            if problems:
                self.event("submit_rejected", task=tid, role=role, agent=agent, n=len(problems))
                return {"ok": False, "problems": problems, "state": st["state"]}
            r = st["revision"]
            nxt = getattr(self, "_after_" + role)(t, st, payload, agent, r)
            st["claim"] = None
            st["history"].append({"t": now(), "event": "submitted", "role": role, "agent": agent, "to": nxt})
            st["state"] = nxt
            write_json(self.tdir(tid) / "status.json", st)
            self.event("submit", task=tid, role=role, agent=agent, to=nxt)
        if nxt in ("accepted", "refuted"):
            self._propose_followups(t, r)
        return {"ok": True, "problems": [], "state": nxt}

    def _check_files(self, tid, payload):
        fd = self.tdir(tid) / "files"
        p = []
        for s in payload.get("scripts") or []:
            if not (fd / s).is_file():
                p.append("script %s not found under %s" % (s, fd))
        for a in payload.get("artifacts") or []:
            f = fd / a["path"]
            if not f.is_file():
                p.append("artifact %s not found under %s" % (a["path"], fd))
            elif sha256_file(f) != a["sha256"]:
                p.append("artifact %s sha256 mismatch (file changed after hashing?)" % a["path"])
        return p

    def _after_worker(self, t, st, payload, agent, r):
        write_json(self.tdir(t["id"]) / ("result.r%d.json" % r), payload)
        st["agents"]["worker_r%d" % r] = agent
        return "submitted"

    def _needs(self, t, payload, what):
        out = ((payload.get("verdict") or {}).get("outcome"))
        positive = out in ("SUPPORTED", "MIXED")
        if what == "validation":
            return bool(t["flags"].get("requires_validation")) and positive
        return bool(t["flags"].get("requires_novelty")) and positive

    def _after_supervisor(self, t, st, payload, agent, r):
        write_json(self.tdir(t["id"]) / ("review.r%d.json" % r), payload)
        st["agents"]["supervisor_r%d" % r] = agent
        worker = read_json(self.tdir(t["id"]) / ("result.r%d.json" % r))
        if payload["decision"] == "ACCEPT":
            if t["kind"] == "report":
                return "awaiting_edit"
            if self._needs(t, worker, "validation"):
                return "awaiting_validation"
            if self._needs(t, worker, "novelty"):
                return "awaiting_novelty"
            return "awaiting_curation"
        if r < self.config["max_revisions"]:
            t["revision_notes"].append(payload["required_changes"])
            write_json(self.tdir(t["id"]) / "task.json", t)
            st["revision"] = r + 1
            return "queued"
        st["stalled_reason"] = {"why": "REVISE after %d revisions" % r,
                                "required_changes": payload["required_changes"]}
        return "stalled"

    def _after_validator(self, t, st, payload, agent, r):
        write_json(self.tdir(t["id"]) / "validation.json", dict(payload, agent=agent))
        st["agents"]["validator"] = agent
        if payload["decision"] == "REFUTED":
            self._kb_add([{"claim": "REFUTED: " + (read_json(self.tdir(t["id"]) / ("result.r%d.json" % r))
                                                  or {}).get("summary", "")[:300],
                           "evidence": payload["summary"][:400], "status": "negative",
                           "limitations": "refuted by statistical validation"}], t["id"], "validator REFUTED")
            return "refuted"
        worker = read_json(self.tdir(t["id"]) / ("result.r%d.json" % r))
        return "awaiting_novelty" if self._needs(t, worker, "novelty") else "awaiting_curation"

    def _after_novelty(self, t, st, payload, agent, r):
        write_json(self.tdir(t["id"]) / "novelty.json", dict(payload, agent=agent))
        st["agents"]["novelty"] = agent
        return "awaiting_curation"

    def _after_curator(self, t, st, payload, agent, r):
        v = read_json(self.tdir(t["id"]) / "validation.json") or {}
        n = read_json(self.tdir(t["id"]) / "novelty.json") or {}
        checks = "; ".join(x for x in ["validation %s" % v["decision"] if v else "",
                                       "novelty %s" % n["decision"] if n else ""] if x)
        self._kb_add(payload["entries"], t["id"], checks)
        write_json(self.tdir(t["id"]) / "curation.json", dict(payload, agent=agent))
        return "accepted"

    def _after_editor(self, t, st, payload, agent, r):
        write_json(self.tdir(t["id"]) / "edit.json", dict(payload, agent=agent))
        return "filed" if payload["decision"] == "FILE" else "held"

    def _kb_add(self, entries, tid, checks=""):
        with Lock(self.base / ".kb.lock"):
            kb = self.knowledge()
            for e in entries:
                kb.append(dict(e, provenance_task_id=tid, branch=self.branch, checks=checks, t=now()))
            write_json(self.base / "knowledge.json", kb)

    # ---------- follow-ups and triage ----------
    def _propose_followups(self, t, r):
        cfg = self.config
        worker = read_json(self.tdir(t["id"]) / ("result.r%d.json" % r)) or {}
        review = read_json(self.tdir(t["id"]) / ("review.r%d.json" % r)) or {}
        props = [dict(f, source="worker") for f in worker.get("followups") or []] + \
                [dict(f, source="supervisor") for f in review.get("followups") or []]
        if not props:
            return
        with Lock(self.base / ".counters.lock"):
            ctr = read_json(self.base / "counters.json")
            pending = len([p for p in glob.glob(str(self.base / "proposals" / "*.json"))
                           if (read_json(p) or {}).get("decision") is None])
            for p in props:
                ctr["proposals"] += 1
                pid = "p%04d" % ctr["proposals"]
                rec = {"id": pid, "parent_id": t["id"], "parent_stage": t["stage"],
                       "parent_depth": t["followup_depth"], "task": p["task"], "why": p["why"],
                       "source": p["source"], "decision": None, "claim": None, "created_at": now()}
                if t["followup_depth"] >= cfg["max_followup_depth"]:
                    rec.update(decision="REJECT", by="cap", reason="depth cap: parent at depth %d >= %d"
                               % (t["followup_depth"], cfg["max_followup_depth"]))
                elif ctr["followups_released"] + pending >= cfg["max_followups"]:
                    rec.update(decision="REJECT", by="cap", reason="campaign follow-up cap %d reached"
                               % cfg["max_followups"])
                else:
                    pending += 1
                write_json(self.base / "proposals" / ("%s.json" % pid), rec)
            write_json(self.base / "counters.json", ctr)

    def _claim_item(self, role, agent):
        cfg = self.config
        if self.live_claims(role) >= cfg["concurrency"][role]:
            return {"wait": "concurrency cap for %s reached" % role}
        sub = "proposals" if role == "triage" else "games"
        for p in sorted(glob.glob(str(self.base / sub / "*.json"))):
            with Lock(p + ".lock"):
                rec = read_json(p)
                if rec.get("decision") is not None or rec.get("result") is not None:
                    continue
                c = rec.get("claim")
                if c and c["expires_at"] >= now():
                    continue
                rec["claim"] = {"role": role, "agent": agent, "claimed_at": now(),
                                "expires_at": now() + cfg["lease_minutes"][role] * 60}
                write_json(p, rec)
                return {"item_id": rec["id"], "role": role}
        return {"none": "no %s work available" % role}

    def triage_packet(self, pid):
        rec = read_json(self.base / "proposals" / ("%s.json" % pid))
        return {"proposal": {k: rec[k] for k in ("id", "parent_id", "task", "why", "source")},
                "brief": (self.base / "brief.md").read_text()[:6000], "knowledge": self.render_knowledge(),
                "declared_tasks": self.config["declared_tasks"],
                "parent_result_summary": ((read_json(self.tdir(rec["parent_id"]) / ("result.r%d.json" % (
                    self.status(rec["parent_id"])["revision"]))) or {}).get("summary") or "")[:1500]}

    def submit_triage(self, pid, agent, payload):
        p = self.base / "proposals" / ("%s.json" % pid)
        problems = validate(schemas.TRIAGE_SCHEMA, payload)
        if payload.get("proposal_id") != pid:
            problems.append("proposal_id mismatch")
        to_stage = payload.get("release_to_stage")
        if not problems and to_stage is not None:
            pst = self.task((read_json(p) or {}).get("parent_id"))["stage"]
            stages = [s["n"] for s in self.config["stages"]]
            if payload["decision"] != "RELEASE":
                problems.append("release_to_stage is only meaningful with RELEASE")
            elif to_stage not in stages or to_stage < pst:
                problems.append("release_to_stage %s must be a configured stage >= the parent's stage %s"
                                % (to_stage, pst))
        if problems:
            return {"ok": False, "problems": problems}
        with Lock(str(p) + ".lock"):
            rec = read_json(p)
            c = rec.get("claim")
            if not c or c["agent"] != agent:
                raise HarnessError("%s holds no triage claim on %s" % (agent, pid))
            rec.update(decision=payload["decision"], reason=payload["reason"], by="triage", agent=agent,
                       claim=None, decided_at=now())
            new_id = None
            if payload["decision"] == "RELEASE":
                with Lock(self.base / ".counters.lock"):
                    ctr = read_json(self.base / "counters.json")
                    ctr["followups_released"] += 1
                    new_id = "%s.f%d" % (rec["parent_id"], ctr["followups_released"])
                    write_json(self.base / "counters.json", ctr)
                text = payload.get("refined_task") or rec["task"]
                # Provenance = brief + knowledge base + the parent's result and review WITHOUT their
                # followups fields. (The source harness also counted the proposal's own text, so a
                # referent the proposer invented could never be flagged -- only ones triage added.)
                pr = self.status(rec["parent_id"])["revision"]
                pres = {k: v for k, v in (read_json(self.tdir(rec["parent_id"]) / ("result.r%d.json" % pr)) or {}).items()
                        if k != "followups"}
                prev = {k: v for k, v in (read_json(self.tdir(rec["parent_id"]) / ("review.r%d.json" % pr)) or {}).items()
                        if k != "followups"}
                prov = "\n".join([(self.base / "brief.md").read_text(), self.render_knowledge(),
                                  json.dumps(pres), json.dumps(prev)])
                bad = rules.unprovenanced_referents(text, prov)
                if bad:
                    text += ("\n\n[ORCHESTRATOR WARNING -- UNVERIFIED REFERENTS] These names appear in the task "
                             "above but in neither the parent task's result, the brief, nor the knowledge base: "
                             + ", ".join(bad) + ". Verify each resolves to what the task implies before relying "
                             "on it; if it does not, say so and use the correct referent. Do not invent data.")
                parent = self.task(rec["parent_id"])
                # A follow-up inherits its parent's kind (a method variant must be scored like
                # its parent), except that a report's follow-up is ordinary analysis.
                fkind = parent["kind"] if parent["kind"] != "report" else "analysis"
                self._new_task({"id": new_id, "stage": to_stage or parent["stage"], "kind": fkind,
                                "title": "follow-up of %s" % rec["parent_id"], "text": text,
                                "flags": {k: v for k, v in parent["flags"].items() if k.startswith("requires_")}},
                               source="followup", parent_id=rec["parent_id"], depth=rec["parent_depth"] + 1)
                rec["released_task_id"] = new_id
                rec["unprovenanced_referents"] = bad
            write_json(p, rec)
        self.event("triage", proposal=pid, decision=payload["decision"], released=new_id)
        return {"ok": True, "released_task_id": new_id}

    # ---------- gates ----------
    def gate(self, stage, plugin=None):
        spec = next((s for s in self.config["stages"] if s["n"] == stage), None)
        if spec is None:
            raise HarnessError("no stage %d" % stage)
        g = spec.get("gate", {})
        ts = [t for t in self.all_tasks() if t["stage"] == stage]
        states = {}
        for t in ts:
            states[t["_status"]["state"]] = states.get(t["_status"]["state"], 0) + 1
        in_flight = [t["id"] for t in ts if t["_status"]["state"] not in TERMINAL]
        pending_props = [read_json(p)["id"] for p in glob.glob(str(self.base / "proposals" / "*.json"))
                         if (read_json(p) or {}).get("decision") is None
                         and (read_json(p) or {}).get("parent_stage") == stage]
        acc = [t for t in ts if t["_status"]["state"] == "accepted"]
        filed = [t for t in ts if t["_status"]["state"] == "filed"]
        problems = []
        if in_flight:
            problems.append("%d task(s) still in flight: %s" % (len(in_flight), in_flight[:8]))
        if pending_props:
            problems.append("%d follow-up proposal(s) awaiting triage" % len(pending_props))
        if len(acc) < g.get("min_accepted", 0):
            problems.append("accepted %d < required %d" % (len(acc), g["min_accepted"]))
        if len(filed) < g.get("min_filed", 0):
            problems.append("filed reports %d < required %d" % (len(filed), g["min_filed"]))
        for req in g.get("required_tasks", []):
            st = (self.status(req) or {}).get("state")
            if st not in ("accepted", "filed"):
                problems.append("required task %s is %s" % (req, st))
        if g.get("require_no_stop_condition"):
            fired = [t["id"] for t in acc if (((read_json(self.tdir(t["id"]) / ("result.r%d.json" % t["_status"][
                "revision"])) or {}).get("verdict") or {}).get("outcome") == "STOP_CONDITION_FIRED")]
            if fired:
                problems.append("stop condition fired: %s" % fired)
        if plugin is not None:
            problems += plugin(self, stage, acc) or []
        ok = not problems
        rec = {"stage": stage, "t": now(), "passed": ok, "problems": problems, "states": states,
               "accepted": [t["id"] for t in acc], "filed": [t["id"] for t in filed]}
        with Lock(self.base / ".gates.lock"):
            gs = read_json(self.base / "gates.json")
            gs["results"].append(rec)
            later = sorted(s["n"] for s in self.config["stages"] if s["n"] > stage)
            if ok and gs["open_stage"] == stage and later:
                gs["open_stage"] = later[0]
                rec["opened_stage"] = later[0]
            write_json(self.base / "gates.json", gs)
        self.event("gate", stage=stage, passed=ok)
        return rec

    # ---------- tournament ----------
    def make_games(self, branches):
        players = []
        for b in branches:
            c = Campaign(self.root, self.campaign_id, b)
            for t in c.all_tasks():
                if t["_status"]["state"] == "filed":
                    players.append("%s/%s" % (b, t["id"]))
        gdir = self.base / "games"
        n = 0
        for a in players:
            for b in players:
                if a != b:
                    n += 1
                    write_json(gdir / ("g%05d.json" % n), {"id": "g%05d" % n, "A": a, "B": b,
                                                          "result": None, "claim": None})
        return {"players": players, "games": n}

    def report_text(self, player):
        b, tid = player.split("/", 1)
        c = Campaign(self.root, self.campaign_id, b)
        st = c.status(tid)
        res = read_json(c.tdir(tid) / ("result.r%d.json" % st["revision"])) or {}
        body = [res.get("summary", "")] + ["- %s [%s] (%s)" % (f["claim"], f["confidence"], f["evidence"][:300])
                                           for f in res.get("findings") or []]
        for a in res.get("artifacts") or []:
            if a["path"].endswith(".md"):
                try:
                    body.append((c.tdir(tid) / "files" / a["path"]).read_text()[:6000])
                except OSError:
                    pass
        return "\n".join(body)

    def game_packet(self, gid):
        from .tournament import RUBRIC
        g = read_json(self.base / "games" / ("%s.json" % gid))
        return {"game_id": gid, "rubric": RUBRIC, "report_A": self.report_text(g["A"])[:9000],
                "report_B": self.report_text(g["B"])[:9000]}

    def submit_game(self, gid, agent, payload):
        from .tournament import game_winner
        problems = validate(schemas.JUDGE_SCHEMA, payload)
        if problems:
            return {"ok": False, "problems": problems}
        p = self.base / "games" / ("%s.json" % gid)
        with Lock(str(p) + ".lock"):
            g = read_json(p)
            if not g.get("claim") or g["claim"]["agent"] != agent:
                raise HarnessError("%s holds no claim on game %s" % (agent, gid))
            g.update(result=payload, winner=game_winner(payload["scores_a"], payload["scores_b"]),
                     judge=agent, claim=None)
            write_json(p, g)
        return {"ok": True, "winner": g["winner"]}

    def rank(self):
        from .tournament import rank_from_games
        games = [read_json(p) for p in sorted(glob.glob(str(self.base / "games" / "*.json")))]
        done = [g for g in games if g.get("winner")]
        players = sorted({g["A"] for g in games} | {g["B"] for g in games})
        return {"games_total": len(games), "games_judged": len(done), "ranking": rank_from_games(players, done)}
