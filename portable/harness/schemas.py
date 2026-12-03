"""JSON Schemas for every role's submission.

Ported from science-campaign-harness (science_campaign.py, MODULE_VERSION 1.0) and made
model-agnostic: an agent submits a JSON file through the CLI, and the CLI validates it here
instead of a host validating `submit_output`. `additionalProperties: false` at every level
is load-bearing -- it turns a misspelled field into a rejection instead of a silently
ignored one.

Changes from the source, each deliberate:
  * artifacts are {path, sha256, description}: files live under the task's files/ dir and
    the CLI re-hashes them at submit, so a result cannot cite a file that is not there.
  * `scripts`: the saved scripts the numbers come from (must exist under files/).
  * two roles added -- statistical validator and literature novelty checker -- whose job is
    to try to DISPROVE an accepted finding (batch, donor, circularity, prior publication).
"""

VERDICT_NAMES = [
    "REPRODUCTION",      # stage 1: does a published number/figure reproduce
    "BASELINE",          # stage 1: a reference baseline for later comparison
    "METHOD",            # stage 2: a method's benchmark result
    "CONTROL",           # positive/negative control outcome
    "DISCOVERY",         # stage 3: a candidate biological finding
    "PRE-REGISTRATION",  # a frozen plan / threshold before outcomes are seen
    "NONE",              # staging / audit work with no hypothesis verdict
]
OUTCOMES = ["SUPPORTED", "NOT_SUPPORTED", "MIXED", "STOP_CONDITION_FIRED"]
CONFIDENCE = ["high", "medium", "low"]

_FOLLOWUPS = {
    "type": "array",
    "items": {"type": "object", "additionalProperties": False, "required": ["task", "why"],
              "properties": {"task": {"type": "string"}, "why": {"type": "string"}}},
}


def worker_schema(verdict_names=None, outcomes=None):
    names = list(verdict_names or VERDICT_NAMES)
    outs = list(outcomes or OUTCOMES)
    return {
        "type": "object", "additionalProperties": False,
        "required": ["task_id", "summary", "commands_run", "scripts", "artifacts", "findings",
                     "verdict", "blocked", "blocked_reason", "followups", "analyst_supplied",
                     "replication_structure"],
        "properties": {
            "task_id": {"type": "string"},
            "summary": {"type": "string"},
            # Every number must come from a command actually run.
            "commands_run": {"type": "array", "items": {"type": "string"}},
            # Saved scripts (relative to the task's files/ dir) the numbers come from.
            "scripts": {"type": "array", "items": {"type": "string"}},
            # The unit of replication (donors, samples, studies, cancers) and n per group.
            # Stated in the first result and carried into every inference after it.
            "replication_structure": {"type": "string"},
            # Data the worker supplied from its OWN KNOWLEDGE rather than a staged input.
            "analyst_supplied": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["what", "why_not_staged", "verifiable_how"],
                "properties": {"what": {"type": "string"}, "why_not_staged": {"type": "string"},
                               "verifiable_how": {"type": "string"}}}},
            "artifacts": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["path", "sha256", "description"],
                "properties": {"path": {"type": "string"}, "sha256": {"type": "string"},
                               "description": {"type": "string"}}}},
            "findings": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["claim", "evidence", "evidence_command", "confidence"],
                "properties": {"claim": {"type": "string"}, "evidence": {"type": "string"},
                               "evidence_command": {"type": "string"},
                               "confidence": {"type": "string", "enum": list(CONFIDENCE)}}}},
            "verdict": {
                "type": "object", "additionalProperties": False,
                "required": ["name", "evaluable", "outcome", "value", "reason"],
                "properties": {"name": {"type": "string", "enum": names},
                               "evaluable": {"type": "boolean"},
                               "outcome": {"type": ["string", "null"], "enum": outs + [None]},
                               "value": {"type": ["string", "null"]},
                               "reason": {"type": "string"}}},
            "blocked": {"type": "boolean"},
            "blocked_reason": {"type": ["string", "null"]},
            "followups": _FOLLOWUPS,
        },
    }


SUPERVISOR_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["task_id", "decision", "checked", "commands_rerun", "unsupported_claims", "required_changes",
                 "notes", "followups", "confidence"],
    "properties": {
        "task_id": {"type": "string"},
        "decision": {"type": "string", "enum": ["ACCEPT", "REVISE"]},
        # each claim or number you verified, and how (file + value, or the command)
        "checked": {"type": "array", "items": {"type": "string"}},
        # worker commands you re-ran yourself; an ACCEPT of a result with commands needs >= 1 matched re-run
        "commands_rerun": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["command", "matched", "detail"],
            "properties": {"command": {"type": "string"}, "matched": {"type": "boolean"},
                           "detail": {"type": "string"}}}},
        # optional: the supervisor's own independent checks (not worker commands)
        "own_checks": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["command", "result"],
            "properties": {"command": {"type": "string"}, "result": {"type": "string"}}}},
        "notes": {"type": "array", "items": {"type": "string"}},
        "unsupported_claims": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["quote", "why"],
            "properties": {"quote": {"type": "string"}, "why": {"type": "string"}}}},
        "required_changes": {"type": "array", "items": {"type": "string"}},
        "followups": _FOLLOWUPS,
        "confidence": {"type": "string", "enum": list(CONFIDENCE)},
    },
}

# Statistical validator: tries to break an accepted finding. It must RUN something.
VALIDATION_CHECKS = ["batch_or_study_confound", "donor_or_sample_driven", "circular_reasoning",
                     "multiple_testing", "effect_size_vs_noise", "depth_or_qc_confound",
                     "held_out_replication", "label_leakage", "other"]
VALIDATOR_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["task_id", "decision", "checks", "commands_run", "scripts", "summary"],
    "properties": {
        "task_id": {"type": "string"},
        # CONFIRMED: survived every check run. REFUTED: a check explains the finding away.
        # INCONCLUSIVE: a check could not be run or was underpowered (say which).
        "decision": {"type": "string", "enum": ["CONFIRMED", "REFUTED", "INCONCLUSIVE"]},
        "checks": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["check", "result", "evidence_command", "detail"],
            "properties": {"check": {"type": "string", "enum": VALIDATION_CHECKS},
                           "result": {"type": "string", "enum": ["passed", "failed", "not_assessable"]},
                           "evidence_command": {"type": "string"},
                           "detail": {"type": "string"}}}},
        "commands_run": {"type": "array", "items": {"type": "string"}},
        "scripts": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
}

# Literature novelty checker: is the finding already published? Citations must be resolvable.
NOVELTY_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["task_id", "decision", "prior_reports", "search_log", "summary"],
    "properties": {
        "task_id": {"type": "string"},
        "decision": {"type": "string", "enum": ["KNOWN", "PARTIALLY_KNOWN", "NOVEL", "NOT_ASSESSABLE"]},
        "prior_reports": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["identifier", "title", "relation", "what_it_shows"],
            "properties": {"identifier": {"type": "string"},   # DOI, PMID or PMCID - must resolve
                           "title": {"type": "string"},
                           "relation": {"type": "string",
                                        "enum": ["same_finding", "overlapping", "contradicts", "context"]},
                           "what_it_shows": {"type": "string"}}}},
        "search_log": {"type": "array", "items": {"type": "string"}},  # queries actually run
        "summary": {"type": "string"},
    },
}

TRIAGE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["proposal_id", "decision", "reason", "refined_task"],
    "properties": {"proposal_id": {"type": "string"},
                   "decision": {"type": "string", "enum": ["RELEASE", "REJECT"]},
                   "reason": {"type": "string"},
                   "refined_task": {"type": ["string", "null"]},
                   # optional: release into a LATER stage's queue (deferred; does not hold the parent's gate)
                   "release_to_stage": {"type": ["integer", "null"]}},
}

CURATOR_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["task_id", "entries"],
    "properties": {"task_id": {"type": "string"},
                   "entries": {"type": "array", "items": {
                       "type": "object", "additionalProperties": False,
                       "required": ["claim", "evidence", "status", "limitations"],
                       "properties": {"claim": {"type": "string"}, "evidence": {"type": "string"},
                                      "status": {"type": "string",
                                                 "enum": ["established", "negative", "limitation", "open"]},
                                      "limitations": {"type": "string"}}}}},
}

EDITOR_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["task_id", "decision", "reason"],
    "properties": {"task_id": {"type": "string"},
                   "decision": {"type": "string", "enum": ["FILE", "HOLD"]},
                   "reason": {"type": "string"}},
}

AXES = ("impact", "novelty", "soundness", "actionability")
_SCORES = {"type": "object", "additionalProperties": False, "required": list(AXES),
           "properties": {a: {"type": "integer", "minimum": 1, "maximum": 5} for a in AXES}}
JUDGE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["game_id", "scores_a", "scores_b", "rationale"],
    "properties": {"game_id": {"type": "string"}, "scores_a": _SCORES, "scores_b": _SCORES,
                   "rationale": {"type": "string"}},
}

ROLE_SCHEMAS = {
    "worker": None,  # built per campaign from worker_schema(verdict_names)
    "supervisor": SUPERVISOR_SCHEMA, "validator": VALIDATOR_SCHEMA, "novelty": NOVELTY_SCHEMA,
    "triage": TRIAGE_SCHEMA, "curator": CURATOR_SCHEMA, "editor": EDITOR_SCHEMA, "judge": JUDGE_SCHEMA,
}
