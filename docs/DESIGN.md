# ManagerAgent Design (v12)

> A lightweight, human-governed supervision layer for long-running Codex sessions.
>
> Roles: **human** holds absolute direction authority; a **judge LLM** (called DS1214 in this codebase) exercises delegated judgment inside explicit autonomy boundaries; **Manager** orchestrates the direction environment tree, context compilation, human interaction, and static dashboards; **Codex** executes scoped tasks.

---

## 1. Why this exists

Long-running coding agents drift: they finish a task, lose track of direction, or stall because a supervising process mistakes an idle resident CLI for an active model turn. A plain periodic watcher cannot answer "what did the manager actually do after I gave it an instruction?" and cannot keep parallel directions without polluting the main line.

ManagerAgent treats direction as a **versioned environment tree** with immutable snapshots, and treats supervision as a **visible conversation**: every human instruction produces a natural-language reply plus a step-by-step action trace.

## 2. Authority and autonomy

| Level | Meaning |
|---|---|
| A0 | Autonomous within a bounded time/confidence window; judge LLM picks execution order and routine fixes |
| A1 | Autonomous but report-only; no structural changes |
| A2 | At a key node with mutually exclusive directions: ask the human to arbitrate |
| A3 | Hard red lines (deletion, `rm -rf`, publishing, `kill`, editing constraints, rotating API keys, escaping `project_roots`): blocked even offline |

Human directives (`/override` or plain natural language) override any judge/manager decision. Offline provisional autonomy is allowed **only** at key nodes, freezes an immutable parent snapshot, tags the branch `pending_human_review`, and is reversible without `git reset --hard`.

## 3. Direction environment tree

`direction_tree/tree.json` holds nodes, `parent_map`, `node_turns`, branches, and rollback points; each node has an immutable `nodes/<project>/<node>/snapshot.json`.

- **K ∧ M gate**: a branch is opened only when a key node (phase transition, falsified core hypothesis, evaluation-criteria redefinition, narrative reframe, major cross-project tradeoff) coincides with mutually exclusive directions M.
- **Sparse branching**: at most 2 active branches; ordinary project boundaries create zero branches.
- **Freeze before branch**: parent snapshot is immutable before any switch; rollback is verified against the snapshot, never by destructive git commands.
- **Linear baseline**: `/init` chains baseline nodes as a parent-child sequence and aligns `current_node` to the latest established phase. `branch_scope`, the UI status bar, and the dashboard all derive from the same `tree.json`.
- **`--align-tree`**: repairs legacy flat node layouts into a parent chain without rewriting existing immutable snapshots.

## 4. Context and isolation

Four independent layers on disk:

| Layer | Purpose |
|---|---|
| H (`human_dialog.jsonl`) | Human directives, overrides, reports, arbitration |
| T (`direction_tree/`) | Immutable snapshots, branches, pending reviews, rollback log |
| E (`plans/`, `dashboard.json`) | Plan ledger, acceptance criteria derived progress, static dashboard |
| L0–L3 (`context/`) | Raw ledger, recent turns, L1 checkpoint facts, archives |

A 32k-character compiled view is fed to the judge LLM. Three-tier compact (L0 prune / L1 facts / L2 emergency) never drops unresolved directions or direction-tree snapshots. **Writing to the human-facing conversation timeline never writes to the judge LLM context.**

## 5. Online conversation and action visibility

The web UI (`input_server.py`) is a single-threaded, token-protected, low-resource HTTP server bound to `127.0.0.1`. A POST only atomically enqueues a message and spawns a short-lived `cli.py --drain-inbox` process.

- **Online judge chain**: natural-language instructions are judged immediately by the configured LLM, which returns a strict JSON decision plus a natural-language `reply`. Manager executes governance actions and writes each step to `action_trace.jsonl`.
- **Codex activity probe**: only an open model turn, recent session write, `codex exec` process, or tool child counts as "model working". An idle resident CLI never blocks supervision.
- **Queue and force**: when Codex is genuinely busy, Manager replies "queued, ready to submit", writes no judge context, and keeps the message in `queued_busy`. The human can **pin** it to the head of the queue or use **Force submit** — an explicit human authorization that releases the judge-context write for this turn and dispatches an independent new Codex session concurrently, without killing or preempting existing processes. A3 red lines remain active.
- **Conversation timeline** (`conversation.jsonl`): byte-offset incremental reads, structured origin metadata (`origin`, `inbox_seq`, `reply_to`, `backfilled`, `turn_id`), clean text bodies, foldable step cards, and a toggle to hide system audits.

## 6. `/init` baseline bootstrap

Without initialization, structured state is empty and the judge LLM cannot justify any tree update. `/init [--force]` resolves this:

1. Uses whitelisted read-only tools (`list_dir`, `read_file`, `get_git_log`, `get_git_status`) rooted at `direction_tree.repo_root` to scan project docs and git history (bounded, redacted, audited).
2. Asks the judge LLM for a strict JSON baseline (`summary`, `facts`, `initial_nodes`, `pending_direction_questions`) grounded strictly in observed material.
3. Appends deduplicated facts to the checkpoint, chains initial nodes with immutable snapshots (`decision_owner=manager_init`, `human_review_state=pending`), aligns `current_node` to the latest node, and redraws the static dashboard.

It never writes judge context, dispatches Codex, opens mutually exclusive branches, or overwrites existing immutable snapshots. The tree dashboard (`dashboard/tree.html`) renders a true hierarchy and attaches each node's steps, conversations, plans, and dispatches.

## 7. Invariants I0–I24

| ID | Invariant |
|---|---|
| I0 | Judge context is never written while Codex has an active model turn |
| I1 | Unresolved direction and direction-tree snapshots are never compacted away |
| I2–I4 | L3 budget preserves human directives; compact is atomic and rollbackable |
| I5–I6 | Network errors pause until the next scheduled node; no judge context during pause |
| I7 | Human direction authority is absolute while present |
| I8 | Human statements, tree snapshots, guard profile are stored independently |
| I9 | Judge LLM has delegated judgment inside A0/A1 boundaries |
| I10 | Runtime guardrails stay stable; red-line violations downgrade to hold; no touching other users' processes |
| I11 | Progress is derived from acceptance criteria and read-only evidence, never fabricated percentages |
| I12 | Sparse branching: K ∧ M only; ≤2 active branches |
| I13 | Parent snapshot frozen before branching |
| I14 | Offline autonomous changes are reversible, never deleted |
| I15 | Dashboard rendering is separated from Manager; static output only |
| I16 | Input wakes a short-lived drain; queue is ordered, idempotent, non-blocking on single failure |
| I17 | Human conversation timeline is visible and isolated from judge context |
| I18 | Only genuine Codex model activity suppresses a cycle |
| I19 | One visual design system; multi-view static dashboard |
| I20 | Non-overlapping main conversation flow + side governance panel |
| I21 | Structured origin fields; no queue numbers concatenated into message bodies |
| I22 | Online judge chain with visible action traces; queue / pin / human-authorized force submit |
| I23 | `/init` read-only baseline bootstrap with immutable pending nodes |
| I24 | Tree current-node alignment and hierarchical node work visibility |

## 8. Configuration

Copy `config.example.json` to `config.json` and fill in your endpoint and key:

```json
{
  "project": "DemoProject",
  "ds1214": {
    "url": "<YOUR_LLM_API_URL>",
    "api_key": "<YOUR_API_KEY>",
    "model": "<YOUR_MODEL_ID>",
    "reasoning_effort": "medium",
    "max_tokens": 4096,
    "timeout_seconds": 90,
    "max_retries": 3
  },
  "interval_hours": 3,
  "direction_tree": { "repo_root": "./workspace", "doc_root": "./workspace/paper" },
  "codex": { "bin": "codex", "sessions_dir": "./.codex/sessions", "cwd": "./workspace" },
  "tools": { "project_roots": ["./workspace"] },
  "input_box": { "host": "127.0.0.1", "port": 8792, "poll_seconds": 1.5 }
}
```

## 9. Commands

`/init [--force]` · `/override <direction>` · `/confirm <review_id>` · `/rollback <node_id>` · `/presence online|offline` · `/pause` · `/resume` · `/tree` · `/status` · `/dashboard` · `/cycle` · `/help`

CLI: `--daemon`, `--input-box`, `--drain-inbox`, `--force-seq N`, `--init`, `--once`, `--dry-run`, `--render-dashboard`, `--align-tree`, `--migrate-conversation`, `--backfill-conversation`, `--conversation`, `--doctor`, `--budget`, `--inspect`, `--rollback`.

## 10. Security notes

- `config.json`, runtime state (`inbox/`, `context/`, `direction_tree/`, `dashboard/`, `*.jsonl`, `ui_token.txt`, logs, PIDs) are gitignored and must never be committed.
- The web UI binds to `127.0.0.1` only and requires a generated token; expose it through an SSH tunnel rather than a public port.
- Read-only tools are whitelisted, path-guarded against `project_roots`, redacted, length-capped, and fully audited; there is no write tool.
