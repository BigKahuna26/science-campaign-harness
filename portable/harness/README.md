# harness/ — a model-agnostic campaign engine

Ported from [science-campaign-harness](https://github.com/BigKahuna26/science-campaign-harness) v1.0, which
reimplements the agent architecture of Yoon et al. 2026 on Claude Science's `host.delegate`. This version needs no
host API: **the campaign state is a directory, and every agent acts on it through one CLI.** Antigravity agents,
Claude Code, Gemini CLI, Codex or a human at a terminal can all take roles in the same campaign at the same time.

Stdlib only (Python >= 3.11, or 3.9 + `tomli`). `python harness/selftest.py` -> 49/49.

## Roles
| role | claims tasks in state | submits | can it be the same agent as... |
|---|---|---|---|
| worker | `queued` | result: commands, scripts, artifacts with sha256, findings, verdict, follow-ups | - |
| supervisor | `submitted` | ACCEPT / REVISE with quoted unsupported claims | never the worker |
| statistical validator (new) | `awaiting_validation` | CONFIRMED / REFUTED / INCONCLUSIVE with checks it ran | never the worker or supervisor |
| novelty checker (new) | `awaiting_novelty` | KNOWN / PARTIALLY_KNOWN / NOVEL with resolvable identifiers | never the worker or supervisor |
| curator | `awaiting_curation` | knowledge-base entries (established / negative / limitation / open) | - |
| editor | `awaiting_edit` (reports) | FILE / HOLD | - |
| triage | pending follow-up proposals | RELEASE (optionally refined) / REJECT with reason | - |
| judge | tournament games | 1-5 on impact, novelty, soundness, actionability for A and B | - |
| orchestrator | - | dispatches agents, runs gates, forks branches | - |

## Life cycle of a task
`queued -> in_progress -> submitted -> in_review -> (REVISE: back to queued, <= max_revisions, then stalled) ->
[awaiting_validation -> in_validation] -> [awaiting_novelty -> in_novelty] -> awaiting_curation -> accepted`.
Report tasks go `in_review -> awaiting_edit -> filed | held`. A validator REFUTED ends at `refuted` and is recorded
as a negative in the knowledge base. Validation applies to tasks flagged `requires_validation` with a SUPPORTED or
MIXED outcome; novelty to `requires_novelty`.

## What the engine enforces (and the selftest checks)
- **Typed submissions.** JSON Schemas with `additionalProperties: false`; cross-field rules ported verbatim
  (evidence_command must be in commands_run; blocked and evaluable cannot both be true; REVISE needs changes; ...).
- **Files exist and match.** Every artifact path is re-hashed at submit; every listed script must exist.
- **Replication structure.** A result with findings must state its unit of replication.
- **Independent review.** Reviewer agent id != worker id; validator/novelty id != worker and supervisor.
- **Atomic claims with leases.** `O_CREAT|O_EXCL` locks; no double claims under 24-way contention; expired leases
  return work to the queue; `heartbeat` extends a lease.
- **Configurable concurrency.** Per-role caps in `campaign.toml`; `next` answers `wait` at the cap.
- **Reports wait for their sources.** A task with `flags.source_task_ids` (e.g. a stage report) is
  not handed to a worker until every source task is terminal (accepted, refuted, stalled, filed or held); `init`
  rejects unknown source ids.
- **Self-extension with brakes.** Follow-ups only from finished tasks; depth and count caps applied BEFORE triage;
  released follow-ups are scanned for files/accessions with no provenance in the parent's work (the parent result
  and review with their own follow-up text removed), and a warning is attached.
- **Stage gates.** A gate cannot pass while any task of the stage is in flight or a proposal awaits triage; it then
  checks min accepted / filed / required tasks / no stop condition plus a campaign plugin; passing opens the next stage.
- **Independent discovery branches.** `fork` copies the config and knowledge base and re-queues the seed tasks of
  the chosen stage; branches share nothing afterwards (Yoon et al.: the original discovery was missed in all ten reruns).
- **Tournament.** All ordered pairs of filed reports; soundness <= 2 loses; Bradley-Terry ranking.
- **Frozen inputs.** `campaign.toml [frozen_files]` are hashed into the state at init; the campaign hook refuses to
  score a method if any of them changed.

## Differences from the source harness
1. Agents pull work (`next`) instead of a parent pushing it (`host.delegate`); the orchestrator only staffs roles.
2. Curator, editor and triage are agents with schemas, not single LLM calls - any model can play them.
3. Two roles added: statistical validator and literature novelty checker, as the campaign brief requires.
4. Provenance check excludes the follow-up's own proposal text (the source counted it, so an invented referent
   in a proposal could never be flagged).
5. Cost and context ceilings are replaced by concurrency caps and leases; Antigravity exposes no cost API.

## State layout (`$CAMPAIGN_STATE/<campaign>/<branch>/`)
`config.json` (frozen config + hashes), `brief.md`, `gates.json`, `knowledge.json`, `counters.json`,
`events.jsonl` (append-only audit log), `tasks/<id>/{task,status,result.rN,review.rN,validation,novelty,curation,
edit,score}.json` and `files/`, `proposals/`, `games/`. Keep it outside every git worktree: `/swarm` gives each
worker its own worktree, and all of them must see the same state.

## After the run: `python harness/cli.py export [--out DIR]`
Read-only on state. Writes `results/campaign_statistics.{md,csv}` (per branch and total: research tasks,
agent-generated follow-ups, agent sessions = claims, distinct agents, rejected submissions, expired leases,
revisions, filed reports, wall clock; tasks, follow-ups, sessions, wall clock and reports are comparable to Yoon et al.'s
campaign statistics, while leases, rejections and revisions are harness-specific), `results/tasks.csv`, `results/gates.csv`,
`methods/leaderboard.csv` (frozen-scorer composite and C1-C7 for every scored method task),
`knowledge_base/knowledge.md`, and `discovery/<branch>/<task>.md` (one report per filed task, assembled from the
worker result and every reviewer record). Every value is copied from a record; nothing is re-judged.
