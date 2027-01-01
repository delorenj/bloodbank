# agent-hooks

Per-CLI bridges that turn agent-CLI lifecycle events (Claude Code, GitHub
Copilot CLI, Codex CLI, OpenClaw, …) into CloudEvents 1.0 envelopes on
the Bloodbank NATS bus, conforming to the **Bloodbank Event Naming
Contract v1** at `bloodbank/docs/event-naming.md`.

Each supported CLI gets a thin entry point under its own subdirectory; all
shared behavior — envelope construction, NATS publishing, session/causation
state, contract validation — lives in [`core/`](./core).

## Layout

```
agent-hooks/
├── hooks.master.json         # ★ SSOT — canonical lifecycle catalog + per-agent bindings
├── hooks.mappings.lock.json  # resolution memory for ambiguous/divergent mappings
├── sync.py                   # propagate SSOT → every agent's native config + event map
├── core/
│   ├── envelope.py       # build_envelope() — enforces v1 contract on every call
│   ├── validate.py       # §2 regex, §5 tense, §6–§9 allowlists, §11 fields
│   ├── event_map.py      # load a publisher's hook→type map from the SSOT projection
│   ├── nats_publish.py   # stdlib-only NATS text-protocol PUB
│   ├── session.py        # file-backed SessionState (correlation/causation chain)
│   ├── asm.py            # Agent State Machine — the hook-side proposer
│   ├── asm.lua           # …and its arbiter. The ONLY writer of asm:*
│   ├── hotreload.py      # a long-lived daemon re-execs itself when core/ changes
│   ├── statekit.py       # the shared kit for Redis state machines (ASM = consumer 1)
│   ├── statekit_prelude.lua  # `sk`: the Lua half, prepended to every arbiter
│   ├── sweep.py          # `stale` / `gone` — the two states no event can produce
│   └── resp.py           # length-aware RESP2 client
├── bin/
│   ├── asmctl            # look at the state machine
│   ├── asm-tabpaint      # paint it onto the zellij tab bar
│   └── asm-orcapaint     # …and onto Orca's worktree cards
├── claude/
│   ├── publish.py            # entry point for Claude Code hooks
│   ├── settings.hooks.json   # GENERATED — merge into ~/.claude/settings.json
│   └── event_map.generated.json  # GENERATED — hook-arg → (type, bucket)
├── copilot/
│   ├── publish.py            # entry point for Copilot CLI hooks
│   ├── hooks.json            # GENERATED — symlink into ~/.copilot/hooks/
│   └── event_map.generated.json  # GENERATED
├── codex/
│   ├── publish.py            # entry point for Codex CLI hooks
│   ├── hooks.json            # GENERATED — merge into ~/.codex/hooks.json
│   └── event_map.generated.json  # GENERATED
├── antigravity/
│   ├── publish.py            # entry point for Antigravity CLI hooks
│   ├── hooks.json            # GENERATED — 'bloodbank' bundle → ~/.gemini/config/hooks.json
│   └── event_map.generated.json  # GENERATED
├── openclaw/
│   └── watch.py          # tail OpenClaw session logs → Bloodbank (watcher; no config)
└── README.md
```

## SSOT propagation (`hooks.master.json`)

Every agent CLI has its own hook-config dialect and its own native hook names,
but they all publish the **same** v1 CloudEvents lifecycle. To keep them from
drifting, the mapping lives in exactly one place — `hooks.master.json` — and is
propagated outward:

```
hooks.master.json ──sync.py──┬─► claude/settings.hooks.json   (+ event_map.generated.json)
       (SSOT)                 ├─► copilot/hooks.json           (+ event_map.generated.json)
                              ├─► codex/hooks.json             (+ event_map.generated.json)
                              └─► antigravity/hooks.json       (+ event_map.generated.json)
                                        ▲
                  hooks.mappings.lock.json (remembered resolutions)
```

`hooks.master.json` defines a **canonical lifecycle catalog** (`role` → v1
`type` + ordering bucket) and, per agent, the **bindings** from that agent's
native hook names to those lifecycle roles, plus the dialect detail (`runner`,
`payload` mode, `matcher`, timeouts) needed to render its native config.

Publishers no longer hand-maintain their `EVENT_MAP` / `HOOK_MAP`: each loads
`<agent>/event_map.generated.json` (merged over a small embedded fallback) via
`core.event_map.resolve_map`. **Edit the SSOT, never the generated files or the
publisher maps.**

```bash
mise run hooks:check     # read-only: drift + unresolved-ambiguity report (CI gate)
mise run hooks:sync      # regenerate every agent's native config + event map (repo only)
mise run deploy          # sync + INSTALL into each agent's live config (see below)
python3 sync.py --check --json   # machine-readable report
python3 sync.py --apply --resolve  # resolve open ambiguities interactively, then apply
```

### Host-neutral configs (multi-peer rule)

`sync.py --apply` writes the generated configs in **template mode**: hook
commands are committed as `$HOME/.agents/hooks/...`, never as one host's
absolute path — so `--check` is green and `--apply` byte-stable on every peer.
Install mode (`--install`, or `--check-installed`) re-renders the same
commands with this host's literal path, because not every consumer expands
`$HOME`:

| Dialect | Runs command through | Install-mode path spelling |
|---------|----------------------|----------------------------|
| claude / codex / copilot / gemini / kimi / antigravity | a shell | `$HOME/...` would work, but the literal path is written (health checks compare literally) |
| hermes | shlex argv, **no shell** (only a leading `~` expands) | **literal** — `$HOME` would never expand and the hook would silently never fire |
| opencode | node `spawn` argv, **no shell** | **literal** — the plugin default `~/.agents/hooks/bb-hook` is a JS-string default, also not shell-expanded |

`sync.py canonical_command()` normalizes `$HOME` / `${HOME}` / `~/` / literal
spellings of the hooks dir for all comparisons (merge, hermes allowlist,
installed-inventory), so a live config carrying an older spelling is not
reported as drift and the merge does not toggle the file every run.

### Deploy (install to live agent configs)

`mise run deploy` (= `sync.py --apply --install`) regenerates the artifacts and
then installs each agent's config into its live `live_target`:

| Agent | live_target | install method |
|-------|-------------|----------------|
| claude | `~/.claude/settings.json` | surgical JSON merge |
| copilot | `~/.copilot/hooks/bloodbank.json` | symlink → repo `copilot/hooks.json` |
| codex | `~/.codex/hooks.json` | surgical JSON merge |
| hermes | **fleet-wide** — every agent in `~/.hermes/agents-registry.yaml`: `<role_dir>/runtime/config.yaml` `hooks:` block + `runtime/shell-hooks-allowlist.json` | YAML merge + allowlist seed per agent |
| antigravity | `~/.gemini/config/hooks.json` | replace only the `bloodbank` named bundle (foreign bundles preserved) |
| openclaw | — | skipped (`watcher` — log tailer, no hook-config) |

For hermes, `deploy` reads the fleet registry and installs into **every** provisioned agent (uninitialized runtimes are skipped; a missing `config.yaml` is created). Newly-provisioned agents appear in the registry, so the next `mise run deploy` covers them.

### Health checks (deployed-config validation → Holocene)

`health/hook_healthcheck.py` validates that every config this service deploys (claude/codex/copilot/antigravity
+ the hermes fleet) actually produces **error-free hooks**, then publishes the result to the Holocene
control-plane dashboard.

```bash
mise run health:hooks:check        # gate: exit nonzero if any deployed config has a failing hook
mise run health:hooks              # run + publish snapshot to Holocene (Redis)
mise run health:hooks:install-timer  # systemd user timer → runs health:hooks every 5 min
```

What it checks, per config (no destructive side effects — safe to schedule):
- **our bloodbank publisher commands** are sandbox-validated: the configured `publish.py <arg>` must
  resolve in the publisher's map AND build a contract+schema-valid envelope (catches the `session-stop`
  class — a configured arg the publisher doesn't know). No NATS publish.
- **foreign commands** (hindsight, git-checkpoint, lint-skills, claude-notify, zellij, …) are
  **static-checked only** — referenced scripts exist + are executable + `bash -n` parses. Never executed.
- **hermes** configs additionally: each publisher command is present for all events and exact-match
  present in `shell-hooks-allowlist.json` (an un-allowlisted hook silently never fires).

`--emit` writes a `ToolingStatSnapshot` to Redis key `holocene:tooling:stat:agent-hook-tests` (the key
Holocene's API reads; `TOOLING_REDIS_URL`/`REDIS_URL`, default `redis://127.0.0.1:6379/0`) plus a local
artifact at `_bmad_output/evidence/health/agent-hook-tests.json`. Holocene renders it as the **Agent Hook
Tests** panel (one row per agent type; hermes rolls up the fleet) — registered in
`holocene/apps/api/src/tooling.ts`. The systemd timer (`ops/systemd/bloodbank-agent-hooks-health.{service,timer}`)
keeps it current. This is the functional complement to Holocene's existing `agent-hook-health` panel
(which only checks config *presence*).

The merge is **inner-hook surgical**: it updates only the bloodbank publisher
hook (identified by the `<agent>/publish.py` substring) in place, preserving
every foreign hook (hindsight, git-checkpoint, notify, lint-skills, zellij, …),
their order, groups, and matchers. The live file is backed up
(`<file>.bak-<UTC>`) only when content actually changes; re-running is a no-op.
`deploy` does **not** manage non-bloodbank hooks — those stay exactly as the
operator left them.

### Ambiguous mappings & resolution memory

`sync.py` flags an **ambiguity** when:

- a catalog `type` is contract-illegal (bad domain/entity/action), or
- the same lifecycle `role` maps to *different* types across agents (e.g. one
  agent's post-tool hook → `tool.invoked`, another → `tool.completed`), or
- an emitted type has no schema under `bloodbank/schemas/`.

Each resolution is recorded in `hooks.mappings.lock.json` keyed by ambiguity id
(`role:<role>` / `type:<type>`). On the next sync the recorded decision is
applied automatically — so re-syncs, and even adding a brand-new agent whose
roles are already decided, are **seamless**. Unrecorded ambiguities block
`--apply` until resolved (`--resolve` prompts and appends to the lock).

Decisions baked into the current lock (resolved 2026-06-07):

| Ambiguity | Resolution | Why |
|-----------|------------|-----|
| `role:session_start` / `role:session_end` | `agent.session.started` / `agent.session.ended` | Session events live under the `agent` domain (legal 5-token type; supersedes `cli.session.*`). |
| `role:post_tool` | `agent.tool.completed` | The single post-tool hook fires post-execution and carries `outcome`. Claude moved off `tool.invoked`. |
| `role:subagent_stop` | `agent.invocation.completed` | Sub-agent runs are nested invocations; `agent.delegation.*` was not allowlisted. |

## Which hook it was: `data.hook`

Every event a hook publishes carries two names, stamped once in `core/publisher.py` for all CLIs:

- `data.hook` is the shared name, the `role` of its lifecycle entry in `hooks.master.json`
  (`pre_tool`, `post_tool`, `prompt_submit`, `turn_completed`, ...). One concept has one spelling, and
  the event's schema declares it.
- `data.native_hook` is the CLI's own spelling (`PreToolUse`, `pre_tool_call`, `tool.execute.before`).

Events from before January 2027 hold the CLI's spelling in `data.hook`, and Claude Code's hold nothing.
An event's type gives the same shared name, which is how Candystore reads those.

A delegated run (`agent.invocation.started`, `.completed`) carries the child's id as `invocation_id` at
both ends. `parent_invocation_id` is the session that started it, and is absent when the CLI does not
say who the child was.

## Envelope contract

Every envelope conforms to `bloodbank/schemas/_common/cloudevent_base.v1.json`
and the v1 naming contract. `core.envelope.build_envelope()` raises
`ContractViolation` on any deviation. There is no legacy 3-token path and
no compat aliases — see "Hard rename, no aliases" in
`docs/event-naming.md` §15.

| Field             | Source                                                                          |
|-------------------|---------------------------------------------------------------------------------|
| `type`            | 5-token `bloodbank.<domain>.<entity>.<action>` — validated against §2 regex  |
| `subject`         | derived: `bloodbank.<kind>.v1.<...>` — validated against §3                     |
| `kind`            | `event` (hooks emit only events; commands flow through a different path)        |
| `actor`           | per-CLI constant (`actor.cli`, `actor.provider`); §10                           |
| `correlationid`   | `SessionState.session_id` — stable for the CLI session                          |
| `causationid`     | `SessionState.last_event_id` — id of the previously published event             |
| `ordering_key`    | `<bucket>:<session_id>` where bucket ∈ {session, thread, invocation, …}          |
| `id`              | new UUID (or `session_id` on the first event of a chain)                        |
| `source` / `producer` / `service` | per-CLI constants                                                       |

The chain self-roots: on the session-start event the entry point passes
`event_id=session_id` so the first event's `id == correlationid ==
causationid`. Every subsequent event sets `causationid` to the previous
event's id, giving downstream consumers a linkable chain.

Provider/CLI/model identity goes into `actor.cli`, `actor.provider`,
`actor.model` — and is **banned from `type`** (§9).

### Secrets never reach the bus (`core/secret_scrub.py`)

Every string in `data`, at any depth and for every CLI, is checked once in `core/publisher.py` before the
envelope is built, so a retry, a replay and the saved envelope all carry the cleaned copy. Replaced by
`[redacted:<kind>]`: `sk-` API keys, GitHub and Slack tokens, AWS access key ids, bearer tokens, JWTs, private
key blocks, `X-API-Key` headers, `PGPASSWORD` values and the password in `scheme://user:password@host`. Only the
secret goes, and a value that names one (`op://…`, `$VARIABLE`, `{placeholder}`) stays. Such an event says so in
`data.secrets_redacted`, a sorted list of the kinds. Events already stored are not rewritten. A new kind is one
row in `_RULES` with its case in `tests/test_secret_scrub.py`; keep its pattern linear, this runs in every hook.

### Who sent a prompt

`bloodbank.conversation.turn.started` carries `data.origin_kind`: `operator`, `crank`, `crank_relay`, `automated`
or `unknown` (`wingman` is reserved, Wingman leaves no mark yet). `core/prompt_origin.py` owns the rules. Crank is
read from its own `[crank]` / `[crank relay]` tag and software from how its prompts start. `operator` means an
unmarked prompt in a session somebody is sitting at, which only Claude Code reports
(`CLAUDE_CODE_SESSION_ATTENDED`), so an unmarked prompt in any other CLI is `unknown`. It follows the operator's
rule that an untagged prompt is normally his; it is not proof, because a tool that types without a tag looks the
same. The field is set for a session whose words are withheld too. Events stored before it have no field.

### Exact Deckard attention fan-out

Every attention hook is published twice under one id (BB-47). Deckard gets the
private message below; JetStream gets `bloodbank.agent.attention.raised`, which
Candystore keeps and which the hook receipt reports (`stored`, with its stream
and sequence). The stored event says where the agent is waiting (`scope`: the
pane, or `<cli>:<agent>:<session>` for one that has none, such as a Hermes
profile, BB-52), on which hook (`reason_code`) and whether it is stopped until
somebody answers (`severity`: `warning` for a gate, `info` for a bell). It never
carries the message, the command or the tool. Without a pane there is nothing
for Deckard to light, so only the stored event is sent.

For Deckard, registry bindings with `"publish": false, "alert": "attention"`
bypass the lifecycle schema path and shape one private exact-attribution envelope:
`deckard.v1.agent.attention` on `deckard.evt.attention`. The payload must
carry inherited `ZELLIJ_SESSION_NAME` + `ZELLIJ_PANE_ID`, normalized
`data.alert_kind=attention`, and a fresh UUID per native invocation. Optional
diagnostics are scalar-only and truncated; serialized envelopes are capped at
64 KiB. Alert hook bindings have explicit runner timeouts of at most two
seconds, while lifecycle bindings keep their existing defaults.

During hook-hub phase 0, Deckard attention deliberately remains in
`services/agent-hooks`. Hook-hub is dispatch-only in that phase and Deckard is
not registered as a hub handler. `deckard install-hooks` remains a standalone
Claude fallback; the canonical Bloodbank installer replaces recognized legacy
Deckard publishers in place and preserves foreign hook siblings and matchers.

## Transport

NATS-direct on `127.0.0.1:4222` via a bounded stdlib socket client. No
nats-py, no virtualenv, no Dapr sidecar on the publish path. Justified by
the fire-and-forget shape of CLI hooks. Override via:

| env                      | default     | purpose                                                                 |
|--------------------------|-------------|-------------------------------------------------------------------------|
| `BLOODBANK_NATS_HOST`    | `127.0.0.1` | NATS host                                                               |
| `BLOODBANK_NATS_PORT`    | `4222`      | NATS port                                                               |
| `BLOODBANK_NATS_TIMEOUT` | `3.0`       | Connect/publish timeout (s)                                             |
| `DECKARD_NATS`           | unset       | Compatibility `host:port` fallback when Bloodbank host/port are unset   |
| `BLOODBANK_ENABLED`      | `true`      | `false` disables publishing entirely                                    |
| `BLOODBANK_DEBUG`        | unset       | `true` logs each publish to stderr                                      |
| `BLOODBANK_HOOK_VERBOSE` | unset       | when set, log `published <subject>` to stderr                           |
| `BLOODBANK_HOOK_STRICT`  | unset       | `1` exits non-zero on publish failure (default: fail open)              |
| `BLOODBANK_HOOK_VALIDATE`| unset       | `1` runs JSON Schema validation against the matching `bloodbank/schemas/` schema  |
| `BLOODBANK_SCHEMAS_DIR`  | unset       | overrides the schema-tree lookup; defaults to repo-local `bloodbank/schemas/`     |

The timeout is one whole-operation deadline from DNS resolution through the
required NATS `PONG`; EOF or deadline without `PONG` is a publish failure. Hook
entrypoints still fail open.

## Claude Code

| Hook              | event-type arg     | v1 CloudEvents `type`                       | NATS subject                                       |
|-------------------|--------------------|---------------------------------------------|----------------------------------------------------|
| `SessionStart`    | `session-start`    | `bloodbank.agent.session.started`          | `bloodbank.evt.agent.session.started`             |
| `UserPromptSubmit`| `prompt-submitted` | `bloodbank.conversation.turn.started`    | `bloodbank.evt.conversation.turn.started`       |
| `PreToolUse`      | `tool-request`     | `bloodbank.agent.tool.requested`     | `bloodbank.evt.agent.tool.requested`        |
| `PostToolUse`     | `tool-action`      | `bloodbank.agent.tool.completed`     | `bloodbank.evt.agent.tool.completed`        |
| `SubagentStop`    | `subagent-stopped` | `bloodbank.agent.invocation.completed`   | `bloodbank.evt.agent.invocation.completed`      |
| `Stop`            | `session-end`      | `bloodbank.agent.session.ended`            | `bloodbank.evt.agent.session.ended`               |

Claude Code also fires `SubagentStop`, with an empty `agent_type`, for side agents of its own that never had a
`SubagentStart`. Those are not published (`skip_reason`, receipt reason `internal_side_agent`, BB-133).

Session state lives at `~/.claude/bloodbank-session.json` (single global
session, cwd-independent). On `session-end` it's archived to
`~/.claude/bloodbank-sessions/<session_id>.json`. Per-event `working_directory`
and `git_branch` are captured live from cwd at event time.

`actor` constant: `cli=claude`, `provider=anthropic`, `model=null`.

Install: registered in user-global `~/.claude/settings.json`. Fires for
**every** Claude Code session regardless of launch directory.

## Copilot CLI

Reference: <https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/use-hooks>

| Copilot hook         | v1 CloudEvents `type`                       | NATS subject                                       |
|----------------------|---------------------------------------------|----------------------------------------------------|
| `sessionStart`       | `bloodbank.agent.session.started`          | `bloodbank.evt.agent.session.started`             |
| `sessionEnd`         | `bloodbank.agent.session.ended`            | `bloodbank.evt.agent.session.ended`               |
| `userPromptSubmitted`| `bloodbank.conversation.turn.started`    | `bloodbank.evt.conversation.turn.started`       |
| `preToolUse`         | `bloodbank.agent.tool.requested`     | `bloodbank.evt.agent.tool.requested`        |
| `postToolUse`        | `bloodbank.agent.tool.completed`     | `bloodbank.evt.agent.tool.completed`        |
| `errorOccurred`      | `bloodbank.agent.invocation.failed`      | `bloodbank.evt.agent.invocation.failed`         |
| `agentStop`          | `bloodbank.agent.invocation.completed`   | `bloodbank.evt.agent.invocation.completed`      |

Session state lives at `~/.copilot/bloodbank-session.json`.

`actor` constant: `cli=copilot`, `provider=github_copilot`, `model=null`.

Install:

```bash
mkdir -p ~/.copilot/hooks
ln -snf "$(pwd)/copilot/hooks.json" ~/.copilot/hooks/bloodbank.json
```

Copilot CLI picks up `~/.copilot/hooks/*.json` on next launch.

## Codex CLI

Codex hooks are read from `~/.codex/hooks.json`. The tracked
`codex/hooks.json` is a mergeable example for Bloodbank-specific hook
entries; don't blindly replace a live config that also contains Hindsight
or local operator hooks.

| Codex hook        | v1 CloudEvents `type`                       | NATS subject                                       |
|-------------------|---------------------------------------------|----------------------------------------------------|
| `SessionStart`    | `bloodbank.agent.session.started`          | `bloodbank.evt.agent.session.started`             |
| `Stop`            | `bloodbank.agent.session.ended`            | `bloodbank.evt.agent.session.ended`               |
| `UserPromptSubmit`| `bloodbank.conversation.turn.started`    | `bloodbank.evt.conversation.turn.started`       |
| `PreToolUse`      | `bloodbank.agent.tool.requested`         | `bloodbank.evt.agent.tool.requested`            |
| `PostToolUse`     | `bloodbank.agent.tool.completed`         | `bloodbank.evt.agent.tool.completed`            |
| `SubagentStart`   | `bloodbank.agent.invocation.started`     | `bloodbank.evt.agent.invocation.started`        |
| `SubagentStop`    | `bloodbank.agent.invocation.completed`   | `bloodbank.evt.agent.invocation.completed`      |

Session state lives at `~/.codex/bloodbank-session.json`.

`actor` constant: `cli=codex`, `provider=openai`, `model=<payload or null>`.

Install by merging the entries from `codex/hooks.json` into the existing
`~/.codex/hooks.json`. For a fresh Codex profile with no existing hooks:

```bash
cp "$(pwd)/codex/hooks.json" ~/.codex/hooks.json
```

## Hermes

Hermes-agent fires **shell hooks** declared in the `hooks:` block of its
`config.yaml` (`agent/shell_hooks.py`); each command runs `shell=False` (shlex
argv) with the payload piped as JSON on stdin, gated by `shell-hooks-allowlist.json`.

| Hermes event | v1 CloudEvents `type` |
|--------------|------------------------|
| `on_session_start` | `bloodbank.agent.session.started` |
| `on_session_end`   | `bloodbank.agent.session.ended` |
| `pre_tool_call`    | `bloodbank.agent.tool.requested` |
| `post_tool_call`   | `bloodbank.agent.tool.completed` |
| `subagent_stop`    | `bloodbank.agent.invocation.completed` |

`actor.cli=hermes`, `actor.agent_id=bloodbank.agent.hermes`. Each agent sets
`HERMES_HOME=<role_dir>/runtime`, so `mise run deploy` is **fleet-wide**: it reads
`~/.hermes/agents-registry.yaml` and, for every agent, merges the `hooks:` block
into `<role_dir>/runtime/config.yaml` and pre-approves the commands in
`runtime/shell-hooks-allowlist.json`. Verify any agent's live path with
`<role_dir>/hermes hooks test on_session_start` (fires the real hook → publishes
`agent.session.started`). Hermes has no clean user-prompt event, so
`conversation.turn.started` is not mapped.

## Antigravity CLI

Antigravity (the Gemini CLI fork) reads **named hook bundles** from
`~/.gemini/config/hooks.json` — each top-level key is a bundle mapping a native
event to handlers. Flat events (`PreInvocation`/`PostInvocation`/`Stop`) take
handler objects directly; tool events take `{matcher, hooks[]}` groups. Every
hook must answer with a JSON object on stdout (`{}` passive, `{"decision":""}`
for `Stop`), so the generated commands append the right `printf`.

| Antigravity hook | v1 CloudEvents `type`                     |
|------------------|-------------------------------------------|
| `PreInvocation`  | `bloodbank.agent.invocation.started`   |
| `PostInvocation` | `bloodbank.agent.invocation.completed` |
| `PostToolUse`    | `bloodbank.agent.tool.completed`       |
| `Stop`           | `bloodbank.agent.session.ended`        |

Deliberate gaps (platform constraints, not oversights):

- **`PreToolUse` is unbound** — its hooks gate tool permissions (a `decision`
  is required), and an observational hook can block or auto-allow user tools.
  Orca's own antigravity installer skips it for the same reason.
- **No `prompt_submit`** — no antigravity payload carries the user prompt.
- **`PostToolUse` has no tool identity** — the payload is `{stepIdx, error?}`
  only, so `tool_name` publishes as `unknown` (the `stepIdx`-seeded
  `tool_call_id` still keeps the causation chain intact).

Payloads are camelCase protojson (`conversationId`, `workspacePaths`,
`invocationNum`, `terminationReason`, …); hooks run with cwd at the hooks.json
directory, so the adapter takes the workspace from `workspacePaths[0]`.
Session state lives at `~/.gemini/antigravity-cli/bloodbank-session.json`.

`actor` constant: `cli=antigravity`, `provider=google`, `model=<payload modelName or null>`.

`mise run deploy` replaces **only** the `bloodbank` bundle in the live file —
foreign bundles (`orca-status`, `skill-check-reminder`, …) are preserved, and
Orca's installer likewise only rewrites its own `orca-status` bundle, so the
two managers never fight.

## OpenClaw

`openclaw/watch.py` tails OpenClaw session logs and trajectory files,
synthesizing the same v1 event shapes (`agent.session.*`,
`conversation.turn.started`, `agent.tool.*`, `agent.invocation.*`).
`actor.cli=openclaw`, `actor.agent_id=bloodbank.agent.openclaw.<per-session-agent-id>`.

## Agent State Machine

One fold of every CLI's lifecycle into **what each agent is doing right now**,
in Redis. It is the SSOT for agent state on this box — surfaces read it, and
**nothing else re-derives it from the bus**. Two folds of one stream are two
answers to one question, and they will disagree.

```
hooks (proposer) ─┐
sweeper /proc     ├─► core/asm.lua (EVAL: the serialization point) ─► asm:* ─► surfaces
surface `ack`     ─┘
```

`asm.lua` is the only writer. Redis is single-threaded and EVAL is atomic, so N
racing hooks from N panes need no owning daemon, no CAS retry and no WATCH — and
the `from` in every transition is provably the value that was replaced.

### States

| state | means |
|---|---|
| `starting` | the session just began |
| `working` | in a turn |
| `tool_running` | ≥1 tool in flight |
| `delegating` | ≥1 subagent lane live |
| `awaiting_human` | blocked on a person — permission, a question, idle-nudge |
| `failed` | the turn errored |
| `stale` | silent past the threshold with work outstanding, and still in /proc — **wedged** |
| `gone` | `/proc/<pid>` is missing. An observation of exit, not a TTL guess |
| `idle` | in the table, nothing outstanding |
| `unknown` | discovered from /proc, never observed publishing |

Priority is the semantics: `awaiting_human` outranks everything, because an
agent that is blocked *and* mid-tool is blocked, not busy.

`stale` and `gone` have no triggering hook **by definition** — they are the two
facts the bus can never carry — so `asm-sweep.timer` asks /proc every 15s and
fires its verdicts through the same arbiter.

### Keys

| key | type | holds |
|---|---|---|
| `asm:a:{scope}` | hash | current state + identity |
| `asm:t:{scope}` | stream | that agent's transition log |
| `asm:lane:{scope}` | zset | live subagent lanes |
| `asm:live` | zset | every live scope, by last signal |
| `asm:idx:pane:{sess}:{pane}` | string | pane → scope, a secondary index |
| `asm:transitions` | pubsub | every edge, as JSON |

The scope is the agent **process** (`cli:p:pid.starttime`), never the pane and
never the correlationid — both were measured and both split one agent across
several rows. See `resolve_scope()` for the numbers.

### Surfaces

A surface reads `asm:*` and renders. It may PROPOSE through `asm.fire()`; it
may not decide.

- `bin/asmctl` — `ls`, `watch`, `tail`, `log`, `agents`, `who`
- `bin/asm-tabpaint` — the zellij tab bar (`ops/systemd/asm-tabpaint.service`)
- `bin/asm-orcapaint` — Orca worktree cards on the Mac/phone: worst agent per
  worktree (by `cwd`) in the card comment, plus the ticket's Plane lane as the
  board column, read from Candystore `bloodbank.repo.task.*`
  (`ops/systemd/asm-orcapaint.service`). Never acks, never writes back.

The one signal a surface originates is `ack`: arriving at a pane answers the
question that raised `awaiting_human`, so the bell stops on sight rather than at
the 30-minute cap. It clears *only* the attention window — `failed` survives a
glance, because a red that vanishes when you look at it is a red nobody can
read.

## statekit

The shared kit for Redis state machines (`core/statekit.py`,
`core/statekit_prelude.lua`, stdlib only). The ASM above was the first;
the kit is what it taught us, extracted so the next machine does not
rediscover the plumbing. The pattern:

- **One Lua arbiter, the only writer.** Proposers (hooks, CLIs, UIs, sweepers)
  send signals; Redis runs the arbiter atomically, so racing proposers need no
  owning process and cannot lose an update.
- **A resolved HASH per subject** holds the current state.
- **A capped transition STREAM per subject** (`XADD MAXLEN ~`) is its log, and
  **one PUBSUB channel per machine** announces every edge as JSON. Only edges
  escape: a signal that changes nothing writes and publishes nothing.
- **A TTL on the hash** garbage-collects a subject nobody re-asserts.
- **A HEARTBEAT hash** (`ts` + fields, optional TTL) says the observer that
  re-asserts state is alive. Absent means dead, never "age 0".

### Script vs Library

| | `Script(path)` | `Library(name, path)` |
|---|---|---|
| ships as | `EVAL` / `EVALSHA` | Redis Functions: `FUNCTION LOAD` / `FCALL` |
| code lives | on the caller's disk; sha derived from the body every call, `SCRIPT LOAD` on `NOSCRIPT` | in Redis, persisted with the dataset |
| call | `script(conn, keys, args)` | `lib.call(conn, fn, keys, args, ro=False)`; loads and retries once on "Function not found" |
| versioning | the sha is the version, an edit is a new sha by construction | `<name>_version` returns the body sha; `ensure()` reloads when it differs |
| fits | a hot path whose caller always has the body on disk (the ASM hooks) | callers in any language that must not ship a copy (pjangler calls crank with `redis-cli FCALL`) |

Both prepend the prelude by default (`prelude=False` ships the bare body).
`python3 -m core.statekit load <name> <file.lua>`, run from this directory,
loads a library by hand. Python helpers: `connect`, `redis_url`,
`heartbeat`, `heartbeat_age_ms`, `stream_tail`.

### Consumers

1. **ASM**: `core/asm.lua`, run as `asm._SCRIPT = Script(...)`.
2. **crank**: `delorenj/crank bin/crank.lua`, Library `crank`
   (`crank_attach`, `crank_fire`, `crank_end`, `crank_get`).

An outside consumer imports it by path:

```python
import sys; sys.path.insert(0, "<bloodbank>/services/agent-hooks")
from core.statekit import Library, connect
lib = Library("crank", "/path/to/crank.lua")
with connect() as conn:
    lib.call(conn, "crank_get", [], [zellij_session, "terminal_3"], ro=True)
```

### The prelude (`sk`)

`sk.now_ms()` server clock; `sk.str(v)` null-safe coercion (a JSON `null`
decodes to the truthy `cjson.null` and would abort the script); `sk.present(v)`;
`sk.hgetall(key)`, `sk.hset(key, tbl)`; `sk.emit(stream, maxlen, flat_fields,
channel, payload_json)` XADD plus PUBLISH, either half skipped when nil;
`sk.heartbeat(key, ttl_ms, fields)`; `sk.iso(ms)` UTC ISO-8601 (Redis Lua has
no `os.date`); `sk.json_list(list)` (cjson encodes an empty list as `{}`).
`asm.lua` keeps its own `s()` because it floors floats and blanks booleans, and
the transition payload has always carried exactly that.

Tests: `tests/test_statekit.py` (disposable Redis, never 6379).

### Daemons that import `core/` (`core/hotreload.py`)

A hook loads the `core/` on disk every run; a systemd daemon (`bin/asm-tabpaint`,
`bin/asm-orcapaint`) loads it once and keeps it for weeks. After d7ce6aa the
running painters held the pre-statekit `asm.py` and sent `asm.lua` without its
prelude, so every tab-focus `ack` failed. A long-lived importer of `core`
therefore creates `reloader = HotReload()` and calls `reloader.check()` once per
loop: when any `core/*.py`, `core/*.lua` or the daemon's own script changed
mtime (or appeared/vanished) it `os.execv`s itself, same PID. A changed `.py`
that does not compile is not exec'd into; the daemon logs it and keeps its good
copy. Tests: `tests/test_hotreload.py`.

## Verify

With NATS up (`mise run up` from the bloodbank root):

```bash
# Single-hook smoke
echo '{"tool_name":"Bash","tool_input":{"command":"ls"}}' \
  | python3 services/agent-hooks/publish.py --client claude --hook tool-action

echo '{"probe":"sessionStart"}' \
  | BLOODBANK_HOOK_VERBOSE=1 python3 services/agent-hooks/publish.py --client copilot --hook sessionStart

echo '{"tool_name":"Bash","tool_input":{"command":"ls"}}' \
  | BLOODBANK_HOOK_VERBOSE=1 python3 services/agent-hooks/publish.py --client codex --hook PreToolUse

# Tail the catch-all toaster, then trigger a hook in another shell.
docker logs -f bloodbank-event-toaster
```

End-to-end, durable audit/inspection is handled by Candystore, whose Dapr
sidecar consumes `bloodbank.evt.>` so it receives every event subject admitted
by `BLOODBANK_EVENTS`. Agent-hook publications remain canonical v1 subjects.

## Contract verifier

```bash
mise run smoketest:bloodbank-naming
```

Pure stdlib-only verifier — no Docker/NATS required. Runs every event in the
§14 canonical sequence through `cli/bb.py verify-envelope` for Claude,
Copilot, and Codex actors plus a set of negative-case probes.

## Adding a new CLI

1. Add an entry under `agents.<cli>` in **`hooks.master.json`**: pick a
   `dialect` (`claude_settings` | `copilot` | `codex` | `hermes_config` |
   `antigravity_bundle` | `watcher`), set
   `runner` (use `{service_dir}` for an absolute publisher path), `actor`,
   `config_target` / `event_map_target`, and the `bindings` mapping each
   native hook name → a lifecycle `role` + canonical `lifecycle` key.
2. `mise run hooks:check`. If a binding's role is already decided in the lock
   (e.g. `post_tool`) it resolves automatically; any *new* ambiguity is
   surfaced — run `python3 sync.py --apply --resolve` to record the decision.
3. `mise run hooks:sync` to generate `<cli>/hooks.json` (or the settings
   fragment) and `<cli>/event_map.generated.json`.
4. Create `agent-hooks/<cli>/publish.py` that:
   - imports `core.envelope.build_envelope`, `core.nats_publish.publish`,
     `core.session.SessionState`, and `core.event_map.resolve_map`,
   - picks a stable on-disk `SessionState` path (`~/.<cli>/bloodbank-session.json`),
   - sources its hook→type map via `resolve_map(Path(__file__).parent, _DEFAULT_MAP)`
     (the `_DEFAULT_MAP` is a fallback; the SSOT projection wins),
   - declares the same per-CLI `actor` constant as the SSOT entry,
   - publishes via `nats_publish(...)` and updates `session.record_event(envelope["id"])` on success.
5. Document the hook table here. The `smoketest:agent-hooks-ssot` task will
   validate every binding's envelope against the contract + schema.
6. If the CLI introduces a new provider name, add it to the banned-token
   list in `docs/event-naming.md` §9 and `core.validate.BANNED_TOKENS`.

Anti-patterns:

- Don't hand-edit the generated artifacts (`*/hooks.json`,
  `claude/settings.hooks.json`, `*/event_map.generated.json`) or a publisher's
  `EVENT_MAP` / `HOOK_MAP`. Edit `hooks.master.json` and run
  `mise run hooks:sync`. `mise run hooks:check` is the CI gate.
- Don't widen the runtime deps past stdlib — that's why every publisher is
  single-file, drop-in usable from any agent CLI hook.
- Don't reintroduce a Dapr sidecar on the publish path. The bus is the
  contract; sidecars are an implementation detail of subscribers.
- Don't build envelopes by hand outside `core.envelope.build_envelope()`.
  Contract enforcement (regex, tense, banned tokens) runs there.
- Don't put provider, CLI, or model names in `type`. They live in `actor`.
