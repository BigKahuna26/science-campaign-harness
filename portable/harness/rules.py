"""Cross-field rules the JSON Schema cannot express. Ported from science_campaign.py
(check_worker_consistency, check_supervisor_consistency, unprovenanced_referents) with the
measured reasons kept short; plus rules for the validator and novelty roles.
A payload that is well-typed but incoherent is still a failure."""
import re


def check_worker_consistency(payload, expected_task_id=None):
    p = []
    if not isinstance(payload, dict):
        return ["payload is not an object"]
    v = payload.get("verdict") or {}
    evaluable, outcome, name = v.get("evaluable"), v.get("outcome"), v.get("name")
    # Findings under a named verdict need an outcome; NONE (staging/audit) needs none.
    if evaluable is True and outcome is None and name != "NONE" and (payload.get("findings") or []):
        p.append("verdict.evaluable is true and findings were reported under verdict.name %r, "
                 "but verdict.outcome is null" % (name,))
    if evaluable is False and outcome is not None:
        p.append("verdict.evaluable is false but verdict.outcome is %r" % (outcome,))
    if outcome == "STOP_CONDITION_FIRED" and name == "NONE":
        p.append("STOP_CONDITION_FIRED requires a verdict, got name 'NONE'")
    if evaluable is False and not (v.get("reason") or "").strip():
        p.append("verdict.evaluable is false with an empty verdict.reason")
    blocked, reason = payload.get("blocked"), payload.get("blocked_reason")
    if blocked is True and not (reason or "").strip():
        p.append("blocked is true with an empty blocked_reason")
    if blocked is False and reason is not None:
        p.append("blocked is false but blocked_reason is set")
    if blocked is True and evaluable is True:
        p.append("blocked is true but verdict.evaluable is true -- could not run, yet evaluated")
    cmds = payload.get("commands_run") or []
    if not isinstance(cmds, list):
        p.append("commands_run is not a list")
        cmds = []
    for i, f in enumerate(payload.get("findings") or []):
        if f.get("evidence_command") not in cmds:
            p.append("findings[%d].evidence_command is not in commands_run: %r" % (i, f.get("evidence_command")))
    if payload.get("findings") and not cmds:
        p.append("findings present with an empty commands_run")
    if payload.get("findings") and not (payload.get("scripts") or []):
        p.append("findings present but no saved script listed in scripts")
    if payload.get("findings") and not (payload.get("replication_structure") or "").strip():
        p.append("findings present but replication_structure is empty -- state the unit of replication and n")
    if expected_task_id is not None and payload.get("task_id") != expected_task_id:
        p.append("task_id %r does not match the claimed task %r" % (payload.get("task_id"), expected_task_id))
    return p


def check_supervisor_consistency(payload, expected_task_id=None):
    p = []
    if not isinstance(payload, dict):
        return ["payload is not an object"]
    decision, changes = payload.get("decision"), payload.get("required_changes") or []
    if decision == "REVISE" and not changes:
        p.append("decision is REVISE with no required_changes")
    if decision == "ACCEPT" and changes:
        p.append("decision is ACCEPT but required_changes is non-empty (use notes)")
    for i, c in enumerate(payload.get("unsupported_claims") or []):
        if not (c.get("quote") or "").strip():
            p.append("unsupported_claims[%d] has an empty quote" % i)
    if expected_task_id is not None and payload.get("task_id") != expected_task_id:
        p.append("task_id %r does not match the reviewed task %r" % (payload.get("task_id"), expected_task_id))
    return p


def check_validator_consistency(payload, expected_task_id=None):
    p = []
    cmds = payload.get("commands_run") or []
    checks = payload.get("checks") or []
    if not checks:
        p.append("a validation must run at least one check")
    for i, c in enumerate(checks):
        if c.get("result") != "not_assessable" and c.get("evidence_command") not in cmds:
            p.append("checks[%d].evidence_command is not in commands_run" % i)
    res = {c.get("result") for c in checks}
    if payload.get("decision") == "CONFIRMED" and "failed" in res:
        p.append("decision CONFIRMED but a check failed")
    if payload.get("decision") == "REFUTED" and "failed" not in res:
        p.append("decision REFUTED needs at least one failed check")
    if payload.get("decision") == "CONFIRMED" and res == {"not_assessable"}:
        p.append("decision CONFIRMED with every check not_assessable -- that is INCONCLUSIVE")
    if checks and not (payload.get("scripts") or []) and res - {"not_assessable"}:
        p.append("checks were run but no script is listed in scripts")
    if expected_task_id is not None and payload.get("task_id") != expected_task_id:
        p.append("task_id mismatch")
    return p


_ID_RE = re.compile(r"^(10\.\d{4,9}/\S+|PMID:?\s*\d+|PMC\d+|\d{7,8}|arXiv:\S+|bioRxiv:\S+)$", re.I)


def check_novelty_consistency(payload, expected_task_id=None):
    p = []
    if not (payload.get("search_log") or []) and payload.get("decision") != "NOT_ASSESSABLE":
        p.append("a novelty call needs a non-empty search_log of queries actually run")
    for i, r in enumerate(payload.get("prior_reports") or []):
        if not _ID_RE.match((r.get("identifier") or "").strip()):
            p.append("prior_reports[%d].identifier %r is not a DOI/PMID/PMCID/arXiv/bioRxiv id"
                     % (i, r.get("identifier")))
    rel = {r.get("relation") for r in payload.get("prior_reports") or []}
    if payload.get("decision") == "KNOWN" and "same_finding" not in rel:
        p.append("decision KNOWN needs a prior report with relation same_finding")
    if payload.get("decision") == "NOVEL" and "same_finding" in rel:
        p.append("decision NOVEL contradicts a prior report marked same_finding")
    if expected_task_id is not None and payload.get("task_id") != expected_task_id:
        p.append("task_id mismatch")
    return p


_REFERENT_RE = re.compile(
    r"""(?:
          [A-Za-z0-9_./-]+\.(?:json|csv|tsv|txt|h5ad|rds|RDS|py|md|gz|parquet)\b
        | \bGSE\d+\b | \bGSM\d+\b | \bE-MTAB-\d+\b
    )""", re.X)


def unprovenanced_referents(task_text, provenance_text):
    """Files/accessions a follow-up names that appear nowhere in its provenance (parent result,
    brief, knowledge base). Triage invented such referents in three consecutive campaigns."""
    found = {m.group(0) for m in _REFERENT_RE.finditer(task_text or "")}
    hay = provenance_text or ""
    return sorted(r for r in found if r not in hay)


CHECKERS = {"worker": check_worker_consistency, "supervisor": check_supervisor_consistency,
            "validator": check_validator_consistency, "novelty": check_novelty_consistency}
