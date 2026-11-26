# Portable engine (no host.delegate)

The engine in `../harness/` runs on Claude Science and needs `host.delegate`. `portable/harness/` is the same
campaign design for **any** agent framework -- Google Antigravity, Claude Code, Gemini CLI, Codex, or people at
terminals: the campaign state is a directory, and every agent acts on it through one CLI. Stdlib only.

```bash
export CAMPAIGN_STATE=/abs/path/outside/every/worktree
python portable/harness/selftest.py                                   # 40/40
python portable/harness/cli.py init   --campaign-dir portable/example_campaign
python portable/harness/cli.py next   --campaign-dir portable/example_campaign --role worker --agent w01
python portable/harness/cli.py schema --role worker
python portable/harness/cli.py submit --campaign-dir portable/example_campaign --role worker --agent w01 --task t001 --file result.json
python portable/harness/cli.py gate   --campaign-dir portable/example_campaign --stage 1
```
Roles, the task life cycle, what is enforced, and the differences from the host engine are documented in
[harness/README.md](harness/README.md). First used by the
[tcell-exhaustion-campaign](https://github.com/BigKahuna26/tcell-exhaustion-campaign).
