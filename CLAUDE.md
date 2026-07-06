# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

PFCC is a Claude Code clone built on PocketFlow's 100-line graph orchestration. PocketFlow provides only the loop/routing skeleton; everything else (tool use, streaming, context management, permissions) is implemented as Nodes. The agent talks to Volcengine Ark's Anthropic-compatible endpoint using **native tool use** (not prompt+YAML parsing).

## Commands

```bash
source .venv/bin/activate           # uv-created venv (Python 3.11)
uv pip install -e .                 # one-time, registers the `pfcc` console script
pfcc                                # REPL
pfcc "task description"             # single-shot, exits after
pfcc --resume <session-id>          # resume a saved session
pfcc --list                         # list sessions
uv run python src/main.py           # run without installing
```

Env via `.env` (gitignored): `ARK_API_KEY`, `ARK_BASE_URL` (=`https://ark.cn-beijing.volces.com/api/coding`), `ARK_MODEL` (=`glm-5.2`), `ARK_MAX_TOKENS`. `PFCC_CWD` overrides the working directory; `PFCC_CONTEXT_BUDGET` / `PFCC_KEEP_RECENT` tune compaction thresholds.

There is no test suite or linter configured. Verification is done by running the agent against fixture directories under `PFCC_CWD`.

## Architecture

The agent is a PocketFlow graph. All source lives in `src/` and uses **bare imports** (`from flow import ...`, `from nodes import ...`) — this works because `_entry.py` inserts `src/` onto `sys.path` before calling `main:main`. Do not convert these to package-relative imports without also changing the entrypoint packaging.

### The loop (`src/flow.py` + `src/nodes.py`)

```
Prepare ─context─▶ ContextManager ─decide─▶ DecideAction ─tool─▶ ToolDispatcher ─▶ <ToolNode|TodoNode|SubAgentNode>
                       ▲                                                                                │
                       └──────────────────────── context ─────────────────────────────────────────────┘
                   DecideAction ─done─▶ End
```

- **`Prepare`** appends the user input as a user message (does NOT reset `messages` — REPL relies on accumulation).
- **`ContextManager`** runs before every `DecideAction`; calls `compact_if_needed` and may replace `shared["messages"]`.
- **`DecideAction`** (`nodes.py`) is the core: streams the LLM response, collects `tool_use` blocks. Returns `"tool"` (more work) or `"done"`. On `shared["interrupt"]` it injects a "user interrupted you" message so the model wraps up gracefully instead of hard-stopping.
- **`ToolDispatcher`** pops one tool from `pending_tools` and routes by `name` (the action string is the tool name).
- **`ToolNode`** is a base; `make_tool_node(name)` dynamically subclasses it per tool. `exec` runs the permission gate first, then the tool function; failures are returned as `is_error` tool_results (never raised) so the LLM self-corrects.

### Parallel tool calls

glm can return multiple `tool_use` blocks in one assistant turn. The design pops them one at a time via `ToolDispatcher` → `ToolNode`, each returning `"dispatch"` to come back to the dispatcher until `pending_tools` is empty, then a single user message containing all `tool_result` blocks is appended. **Every `tool_use` must get a paired `tool_result`** — this invariant is why `ContextManager` compacts in whole rounds (assistant+tool_result), never mid-pair.

### Tool registration (`src/tools/registry.py`)

Each tool = (Anthropic `input_schema` in `TOOL_SCHEMAS`, implementation fn in `TOOL_FUNCTIONS`). `flow.py._wire` auto-creates a `ToolNode` per `TOOL_FUNCTIONS` entry and a dispatcher edge named after the tool. To add a tool: add schema + fn, and the graph wires itself. Tools with special execution (write `shared` or nest a flow) go in `SPECIAL_NODES` instead: `TodoNode` (writes `shared["todos"]`), `SubAgentNode` (`spawn_agent`).

### Sub-agents (`SubAgentNode`)

`spawn_agent` takes `prompt` (single) or `tasks` (list). Each sub-agent runs `build_subagent_flow()` with its own `shared` (`quiet=True`, inherits cwd + tools, does NOT inherit parent message history). Multiple tasks run via `ThreadPoolExecutor` (max 4), not PocketFlow's `AsyncParallelBatchNode` — see `IMPLEMENTATION_PLAN.md` Step 7.2 for the rationale.

### Context management (`src/context.py`)

Token estimate is heuristic (chars/3.5). `compact_if_needed` groups messages[1:] into rounds, summarizes older rounds into one user message via an LLM call, keeps `KEEP_RECENT_ROUNDS`. `shared["quiet"]` must be respected in any new node that prints, to keep parallel sub-agent output sane.

### Permissions (`src/permissions.py`)

`permissions.decide(tool, args)` returns `(allowed, reason)`. Priority: danger blacklist > deny > allow > ask. Non-tty environments auto-deny `ask` (so piping input into `pfcc` won't silently execute side-effects). `READONLY_TOOLS` bypass the gate entirely. File tools are sandboxed to cwd via `_rooted` in `registry.py` (rejects `..` escapes). Rules are hardcoded in `RULES` — there is no settings.json loader yet.

## Conventions

- `shared` dict is the only cross-node state. Nodes communicate via `shared`, never direct references. Transient keys: `pending_tools`, `current_tool`, `tool_results`, `interrupt`, `quiet`, `todos`, `answer`.
- Side effects live in `ToolNode.exec` / tool fns. `DecideAction.exec` stays pure-ish (only the LLM call) to keep retry/cache clean.
- Assistant content blocks are persisted via `_blocks_to_dicts` (model_dump) so `thinking`/`text`/`tool_use` blocks round-trip into the next request verbatim.
- The system prompt is in `src/prompt.py` and is the cache anchor (`cache_control: ephemeral` on system + last tool schema). Keep it stable and free of volatile content.
- PocketFlow is vendored as an editable local dep at `./PocketFlow` (gitignored). It is the 100-line `pocketflow/__init__.py` — read it if you need to understand `Flow._orch` / `_run` / node lifecycle.
