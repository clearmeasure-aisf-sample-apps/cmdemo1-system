# factory/

Version-controlled instructions for the cmdemo1 factory bot: the Grok Bot account that works issues assigned to GitHub
user `cm-ai-ops-bot` across the `cmdemo1-*` repositories on organization project 679.

| File | For |
|---|---|
| [operating-instructions.md](operating-instructions.md) | What the bot does on every wake: scope, board flow, WIP, comments, releases, reporting. Read by the bot each wake; keep it short. |
| [pi/](pi/) | - `gpu.py` — the four GPUs behind the token-protected llm-proxy, their secrets, health and the rules that choose one (#907).
- `setup.sh` — installs Pi and links the `pi-gpu` / `pi-pro5000` shims on the bot's box.
- `health.sh` — health of all four GPUs, one models list each.
- `run-task` — one Pi task on one GPU, usage recorded (#817, #839).
- `usage-report` — tokens-and-time table for the issue.
- `gpu_gate.py` — the shared GPU gate checks.
- `item_loop.py` / `item-loop` — the per-item Pi driver: GPU → pickup → refactoring research → Pi edits → build → PR → CI and quality gates → evidence + independent review on another GPU → merge → main build → deploy moves, with red stopping intake; no Grok turns while it runs (#855, #1295).
- `scrub.py` — the shared scrub rule set (`SECRET_RE`, `scrub`) (#838).
- `stages.py` — the shared stage list for the driver and watchdog.
- `store.py` — the shared issue-store helpers.
- `runner.py` — the one command runner with a deadline (`run_cmd`) (#839, #817).
- `watchdog.py` — the shared watchdog checks and their hard-rule guards; `python3 factory/pi/watchdog.py run` runs them once, and `item_loop` runs them once at the end of every driver run; no schedule (#652, #1672).
- `test_item_loop.py` — the item driver's test (#1021).
- `test_watchdog.py` — the watchdog's test (#931).
- tests — `item_loop_test_fakes.py`, `test_claim_gate.py`, `test_ensure.py`, `test_gpu.py`, `test_item_loop_process_group.py`, `test_refactoring_research.py`, `test_scrub.py`, `test_stages.py`, `test_store.py`. |
| [bootstrap.md](bootstrap.md) | Connecting a new Grok Bot account: secrets (names only), connectors, the three routines and their exact triggers and prompts. |

How to write code in an application repository is not here: it is in that repository's `AGENTS.md` and `CLAUDE.md`,
which any agent, local or cloud, reads. Change the bot's behavior with a pull request to this folder; the routines'
prompts only point here and do not change.

Nothing here deploys: `system.yml` ignores `**/*.md` and `factory/**`, so merging a change here builds no release.
