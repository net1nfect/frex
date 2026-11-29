# Native agent runtime

The native runtime replaces the CLI bridge for `explore` tasks: the
dispatcher talks to the model API directly and the model uses tools
inside the container. The CLI bridge remains the default.

## Configuration

```yaml
tasks:
  explore:
    timeout: 600
    conclude_timeout: 120
    native: true          # enable the agent loop

providers:
  - name: local-vllm
    type: openai_compat
    base_url: http://vllm.internal:8000/v1
    # api_key: ...        # optional

models:
  - name: fast
    provider: local-vllm
    model: Qwen/Qwen3-32B          # provider-native model id
    max_tokens: 4096
    temperature: 0.4
    input_cost_per_mtok: 0.0       # USD per million tokens; self-hosted = 0
    output_cost_per_mtok: 0.0

routing:
  explore: [fast]        # chain; first healthy model wins
```

Without `native: true` (or without providers/models/routing) the old
behavior is unchanged — the provider registry is built lazily and the
bridge is used.

## Flow

1. The scheduler picks a worker, claims the intent, then calls
   `run_native_explore_task`.
2. `ProviderRegistry.resolve("explore")` picks a model from the routing
   chain.
3. The container healthcheck still runs (recorded as a run).
4. `AgentLoop` runs: the model calls tools (`run_command`, `read_file`,
   `write_file`, `http_request`, `submit_result`) executed in the
   project container.
5. Steering hints from `POST /projects/{id}/hint-queue` are injected
   between steps (atomic consumption, never twice).
6. Events (`task.started`, `tool.started`, `tool.output`,
   `steering.received`, `task.finished`, `error`) are buffered by
   `EventPublisher` and sent in batches to `POST /projects/{id}/events`;
   the UI subscribes to `/events/stream` (SSE).
7. One `task_runs` row summarizes the loop with `tokens_in`,
   `tokens_out`, `cost_usd`; conclude cites that `run_id` so the
   evidence chain stays intact.

## Budget

`AgentBudget` (default): 30 steps, 200k tokens, $5, 30 minutes wall
clock. `tasks.explore.timeout` becomes `max_wall_seconds`. A prose
answer (no `submit_result` call) gets one nudge, then the loop ends.

## Related endpoints

- `POST /projects/{id}/hint-queue` — enqueue steering (ephemeral).
- `GET  /projects/{id}/hint-queue` — consume pending hints.
- `POST /projects/{id}/events` — batch events from the dispatcher.
- `GET  /projects/{id}/events?since=N` — cursor polling.
- `GET  /projects/{id}/events/stream` — SSE with heartbeat.
- `GET  /projects/{id}/usage` — token and cost rollup per task type.

## MVP limitations

- Interactive sessions (reverse shell, SSH) are not supported by tools
  yet. Stateful browser sessions (`browser_session`) cover web flows.
- `submit_result` is required: the loop does not accept a prose final
  answer.
- Scope checking is pluggable; real operational policy is defined in
  Phase 4.

## Operations (v0.3.3-ops)

- **Scope**: projects have a `scope` (domains, cidrs, exclusions). Tool
  calls outside scope are rejected back to the model, not executed.
  `PUT /projects/{id}/scope`.
- **Risk & approval**: intents with `risk_class` high/critical wait for
  `POST /intents/{id}/approve` before the dispatcher runs them;
  `/reject` records the rejection for audit.
- **Budget**: project `budget` (max_usd, max_tokens, max_tool_calls,
  deadline) stops new dispatches once reached; running tasks still
  finish.
- **Resource locks**: `POST /projects/{id}/locks/acquire` — exclusive
  ownership of a risky target with a TTL; expired locks are reclaimed
  automatically.
- **Secrets**: credentials are stored encrypted (FREX_SECRET_KEY);
  facts cite `secret://name`. Values are only available via
  `GET /secrets/{name}?reveal=1` with auth enabled.
- **Ingest**: `frex ingest --type nmap|nuclei --file <output>` fills
  the graph from tool output without an LLM (facts are born verified).

## Hardening (v0.5)

Four layers sit between the model and the target. None of them depend
on model output: they are code.

- **Permission gate** (`runtime/permissions.py`) — separate from the
  scope guard. Tiers: 0 auto, 1 auto+logged, 2 approval per session,
  3 approval per action (no cache). Unknown tools default to tier 3
  (fail-closed); a tier-2/3 tool without an approval channel is a
  DENY. Config (`tool_risk_tiers`) can only raise a tier, never lower
  tier 3. Every decision is appended as a `kind=action_log` fact.
- **Skills** (`runtime/skills.py`) — markdown + YAML playbooks. Steps
  run through the SAME executor and gate as manual calls; a DENY stops
  the playbook. Stop conditions are evaluated in code, not by the model.
- **Browser sessions** (`runtime/browser.py`) — stateful Playwright
  actions: `open_session`, `navigate`, `extract`, `screenshot`,
  `click`, `fill`, `close_session`. The scope guard re-checks every
  URL, so a session cannot drift out of scope mid-flow. `click`/`fill`
  are tier 2. Backend is optional (`uv sync --extra browser`) and
  reuses an existing Chromium (`FREX_CHROMIUM_EXECUTABLE`).
- **Engagement budget** (`runtime/engagement.py`) — shared ledger:
  `max_total_tool_calls`, `max_wall_clock_minutes`,
  `max_estimated_cost_usd`. The loop checks it before every model
  call; on a trip it stops and reports the remaining caps plus
  unexamined scoped hosts (`engagement.exhausted`).
- **Fan-out** (`runtime/fanout.py`) — when `tasks.explore.fanout.enabled`
  and the project scope lists more than one domain, explore runs one
  child loop per host. Each child has its own step cap and a tool-call
  sub-budget charged to the engagement ledger. Facts go to the central
  graph through the shared executor sink; unreached or failed hosts are
  reported and the task fails as partial. Sequential by default
  (`max_workers: 1`) because the shared executor and approval prompt
  are not built for concurrent access.
- **Checkpoint/resume** (`runtime/checkpoint.py`) — atomic JSON
  cursor (messages, step, usage, ledger). Written after every tool
  response. Resume continues counters and never re-adds the system or
  task prompt.

Config sketch:

```yaml
tasks:
  explore:
    native: true
    tools_enabled: [http_probe, crawl_site, browser_session, submit_result]
    tool_risk_tiers:
      crawl_site: 1
    engagement:
      max_total_tool_calls: 200
      max_wall_clock_minutes: 45
      max_estimated_cost_usd: 3.0
    checkpoint_path: /tmp/frex/engagement-checkpoint.json
    resume_from_checkpoint: true
    fanout:
      enabled: true          # needs a multi-domain scope
      max_hosts: 8
      max_workers: 1         # sequential unless you know the tools are safe to parallelise
      per_host_max_steps: 10
      per_host_tool_calls: 20
```

## Live verification (2026-11-27)

Native explore ran end-to-end through the 9router OpenAI-compatible
gateway with the open-weight model `oc/hy4-flash-free`, a
`python:3.12-slim` container, and `network_mode: host`. No fake provider
was in this path.

Project `proj_001`, intent `i001`:

- `run_006` (`explore`/`execute`) succeeded in 2 steps, 6577 tokens in
  and 105 out, cost 0 (free model).
- The model called `run_command` (`echo FREX_LIVE_OK`) then
  `submit_result`; the container output became fact `f001` =
  `FREX_LIVE_OK` with `created_by_run=run_006`.
- Intent `i001` concluded to `f001`; the fact status stays `hypothesis`
  until separately verified.
- Event order: `task.started` → `tool.started` → `tool.output` →
  `tool.started` → `tool.output` → `task.finished`.
- A rerun with `max_tokens`/`temperature` active (project `proj_002`)
  also succeeded: `run_002`, 2 steps, 2612 tokens in, 116 out, fact
  `f001` = `FREX_LIVE_OK_2`.

This live run exposed three bugs that unit tests missed, all fixed: the
scheduler's registry/project argument order, invalid `task_runs` phases
(422, so runs were never recorded), and the tool call/result wire format
rejected by the gateway. A follow-up review found that
`max_tokens`/`temperature` from config were never sent; that is fixed
and was verified live via `proj_002`. A DVWA benchmark (referee-verified
goal, two free models, one run each) reached verified `uid=33(www-data)`
execution on both: `oc/hy4-flash-free` in 130 s, `sn/glm-5.3-flash:flex`
in 436 s — see `frex/bench/README.md`. Container E2E against the upstream
worker image also passed locally on 2026-11-27 (`FREX_E2E=1`); CI stays
opt-in because the image is 15 GB. The container workflow built and
published `ghcr.io/net1nfect/frex-worker-container:latest` (anonymous
pull verified); the E2E run used the upstream image. Not yet verified:
self-hosted vLLM or Ollama directly.
