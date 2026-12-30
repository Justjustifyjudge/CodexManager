# CodexManager

[简体中文](README.zh-CN.md) · English

Human-governed Codex supervisor: direction tree, immutable snapshots, visible agent actions.

![ManagerAgent chat UI (English)](docs/ui-preview-en.png)

A lightweight, self-hosted supervision layer for long-running Codex sessions. The human holds absolute direction authority, a configured judge LLM exercises delegated judgment inside explicit autonomy boundaries, and Manager orchestrates a versioned direction environment tree while making every action visible in a low-resource chat UI and static dashboards.

## Features

- **Direction environment tree** — sparse branching (key node ∧ mutually exclusive directions only), immutable parent snapshots, verified rollback points (never `git reset --hard`), at most 2 active branches.
- **Human-governed autonomy** — A0–A3 boundaries, online absolute override, offline provisional autonomy tagged `pending_human_review`, hard red lines even offline.
- **Online judge chain** — natural-language instructions are judged immediately with a structured JSON decision plus a natural-language reply; every tool call, decision, dispatch, and result is recorded in `action_trace.jsonl` and rendered as foldable step cards.
- **Queue, pin, force submit** — an idle resident Codex CLI never blocks supervision; when the model is genuinely busy, messages queue without writing judge context, with explicit pin / force-submit controls (force submit is a human-authorized exception that dispatches an independent new Codex session without killing existing processes).
- **`/init` bootstrap** — reads local project docs and git history through whitelisted read-only tools, builds baseline facts and a chained initial direction tree, and aligns `current_node` to the latest established phase.
- **Bilingual low-resource web UI** — Chinese/English switch (`?lang=zh|en`) covering the chat interface, status labels, execution steps, queue actions, and manager notices; single-threaded, token-protected HTTP server bound to `127.0.0.1` on port `8792` by default, byte-offset incremental conversation polling, no SSE or resident dashboard service. Manager renders static multi-view dashboards (`index`, `tree`, `plans`, `activity`), including a true hierarchy view with per-node work details.
- **Context isolation** — four disk layers (H / T / E / L0–L3), 32k compiled view, three-tier compact; writing to the human timeline never writes to the judge LLM context.

## Quick start

Requirements: Python 3.10+, [Codex CLI](https://github.com/openai/codex), and an OpenAI-compatible chat-completions endpoint for the judge LLM.

```bash
git clone https://github.com/Justjustifyjudge/CodexManager.git
cd CodexManager
cp config.example.json config.json
# Edit config.json: set ds1214.url, ds1214.api_key, ds1214.model, and workspace paths

# Optional: run the isolated test suite first
python -m unittest discover -s tests -p "test_*.py"

# Start the manager daemon and the low-resource web UI
./start.sh
```

Open `http://127.0.0.1:8792/` to talk with Manager, or `http://127.0.0.1:8792/dashboard/tree.html` for the direction tree. To expose the UI remotely, forward it over SSH rather than binding to a public interface:

```bash
ssh -N -L 127.0.0.1:8792:127.0.0.1:8792 user@example.com
```

Stop both services with `./stop.sh`.

## First use

Send `/init` in the chat UI (or click the `/init` shortcut). Manager reads the docs and git history under `direction_tree.repo_root`, writes baseline facts, chains initial nodes with immutable snapshots, and aligns `current_node` to the latest phase. Each node can be expanded in the tree dashboard to inspect its steps, conversations, plans, and Codex dispatches.

## Commands

| Command | Effect |
|---|---|
| `/init [--force]` | Read local files and build the baseline tree + facts (idempotent) |
| `/override <direction>` | Absolute human direction; supersedes conflicting proposals |
| `/confirm <review_id>` | Confirm a provisional offline branch |
| `/rollback <node_id>` | Roll back governance view to a snapshot (no git reset) |
| `/presence online\|offline` | Set human presence |
| `/pause`, `/resume` | Pause or resume cycles |
| `/tree`, `/status`, `/dashboard`, `/cycle`, `/help` | Inspect state / redraw dashboard / trigger a cycle |

Additional CLI flags: `--daemon`, `--input-box`, `--drain-inbox`, `--force-seq N`, `--init`, `--once`, `--dry-run`, `--render-dashboard`, `--align-tree`, `--migrate-conversation`, `--backfill-conversation`, `--conversation`, `--doctor`, `--budget`, `--inspect`, `--rollback`.

## Architecture

See [docs/DESIGN.md](docs/DESIGN.md) for the full design, autonomy model, context layers, and invariants I0–I24.

```
input_server.py (127.0.0.1, token) --enqueue--> inbox/*.jsonl
        |                                            |
        +-- short-lived cli.py --drain-inbox <--------+
                       |
              commands.py / online_turn.py / init_command.py
                       |
        +--------------+--------------+
        |                             |
 kernel.py (3h cycle)          action_trace.jsonl / conversation.jsonl
        |                             |
 direction_tree.py             dashboard_render.py (static site)
 context_manager.py / policy.py / tools.py (read-only) / progress_ledger.py
```

## Security

- Never commit `config.json`, `ui_token.txt`, runtime JSONL state, or generated dashboards. See `.gitignore`.
- Read-only tools are whitelisted (`list_*`, `read_*`, `search_*`, `get_*`), path-guarded against `tools.project_roots`, redacted, length-capped, and fully audited. No write tool is exposed.
- The web UI binds to loopback only and requires a generated token.

## License

Released under the [MIT License](LICENSE).
