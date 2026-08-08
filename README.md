# budget-control-and-model-degradation

Proof-of-concept exercises validating jaato's `budget_control` feature —
multi-dimensional budget ceilings with graceful degradation ("brownout, not
blackout"). These are the **exercises**, not the framework: the feature itself
lives in [jaato](https://github.com/Jaato-framework-and-examples/jaato), design
note `docs/design/budget-control-degradation.md`.

The work was split across two Claude Code panes — one authoring the framework
changes, one (this workspace) authoring and running the exercises against a
live daemon over IPC. Keeping the exerciser out of the framework checkout was
deliberate: two checkouts would mean the pane running the demo is not running
the code just pushed, so "confirmed working" would be worthless.

## What these PoCs demonstrate

### PoC 1 — isolated agent run (`runners/poc1_run.py`)

A 6-step task under a 4-turn budget. Rung 1 at 50% rebinds the `planner` tier
opus-4 → gemini-flash-lite *while the agent is actively in that tier*; rung 2
at 100% aborts. The run is designed **not** to complete — incompletion is the
evidence that abort fired.

```
budget: degrading at 50% (turns 50%) — rebound planner: claude-opus-4 -> gemini-2.5-flash-lite
budget: active tier 'planner' re-pointed at google/gemini-2.5-flash-lite   <- 1ms later
budget: terminal action 'abort' at 100% (turns 100%)
```

Exactly 4 turns of real work against a 4-turn limit, then 4 refusals with no
model calls. All of it client-visible.

**An independent witness of the brownout, needing no logs at all:** per-turn
duration collapsed 5× at the rung boundary (7.411s, 6.415s → 1.319s, 1.350s).
The log line *reports* that the swap happened; the duration collapse is an
observable *consequence* of it. A notice that fired without the provider
actually being re-pointed would still print, and the durations would not move.

### PoC 2 — linear 3-stage cascade (`runners/chain_run.py`)

Three stages, each its own session with its own 9000-token envelope, under a
cascade-wide pool of 12000. **No stage's profile mentions the cascade** — that
is the point.

| boundary | client `cascade_budget_get` | daemon log |
|---|---|---|
| declared | remaining 12000 | `limits {'tokens': 12000}` |
| stage-1 spawn | — | `profile=9000 cascade_remaining=12000.0 -> 9000` |
| after stage-1 | remaining **2773** | `reconciled (remaining 2773.0)` |
| stage-2 spawn | — | `profile=9000 cascade_remaining=2773.0 -> 2773.0 CLAMPED` |
| after stage-2 | remaining **0.0** | `reconciled (remaining 0.0)` |
| stage-3 spawn | `CascadeExhaustedError` + payload | refused, never spawned |

Attribution comes from the **uncapped baseline** — same profiles, same harness,
one environment variable apart:

```
stage-2   uncapped ~9300 tokens / 2-4 turns  ->  capped 3654 tokens / 1 turn
stage-3   uncapped ~9300 tokens / 2 turns    ->  capped NEVER SPAWNED
```

Stage 2 aborted at 132% of its *clamped* 2773, not its profile's 9000. So the
shortening is `min(profile, cascade_remaining)` acting, not stage variance —
demonstrated rather than asserted.

## What the validation caught

Five framework defects, **none** caught by a green test suite, all caught by
running it:

1. **The envelope producer never populated `budget_control`** — the feature was
   entirely dead on the daemon/runner path. Config parsed, serialisation
   round-tripped, the runner read the field; nothing ever set it. The unit
   tests passed because they construct the session directly and bypass the
   envelope.
2. **`abort` did not cap anything past the first turn** — cooperative cancel
   ended the in-flight turn but neither terminated the session nor refused the
   next one, so a client that kept sending did real work indefinitely.
3. **A 41% token undercount** in the source first chosen for the cascade pool —
   `turn_data['total']` *assigns* rather than accumulates, so it holds only the
   last response. The pool and the per-session envelope would have counted on
   different scales, making `min(profile, cascade_remaining)` a composition of
   two incompatible numbers.
4. **A cancelled turn's spend reached no completion event** — leaking on
   precisely the children that exhausted their budget, since that is exactly
   how such a child ends.
5. **The exhaustion refusal never reached the client** — a driver saw a session
   id, then silence, and could not distinguish "refused, pool dry" from "daemon
   hung", which want opposite responses.

Two of the fixes for these needed fixes themselves. The recurring pattern:
patching at the first plausible site rather than at the boundary that owns the
semantic.

### The measurement lesson

The event stream proved unreliable in **both** directions, on real runs:

- **Inflated** by a duplicate `turn.progress` re-emission — raw 12261 vs
  deduplicated 9227 on one stage, a 33% overstatement. In the run that proved
  it, the pool contribution read **9227.0**, matching the deduplicated figure
  exactly, because it reconciles against absolute tracker totals rather than
  accumulating from events. Had it still trusted the stream it would have
  believed stage 1 spent 12261 and refused stage 2 outright.
- **Deflated** by the dropped completion event above.

Corollary for anyone extending this: whatever a ceiling reads must have
exactly-once semantics, or be an absolute reading.

## Authoring traps

Each of these validates clean and then fails — none is catchable by
`jaato-scaffold validate`:

- **`max_turns` must exceed a turn-shaped ceiling.** With both at 4 the run
  stops at turn 4 either way and the abort is unattributable.
- **Discovery-gated tools burn budget before the work starts.** Use
  `cli(preload)`, or the agent spends turns on `list_tools` and the rungs fire
  during discovery.
- **Model ids are validated nowhere in the chain.** `anthropic/claude-haiku-4-5`
  does not exist on OpenRouter (the id uses a dot). Validates clean, fails at
  connect.
- **A `model_tiers`-only profile could not bootstrap** — a gate consulted
  `MODEL_NAME`/`profile.model` before tier resolution. Hence the deliberately
  inert `model:` line in these profiles, set identical to the planner tier.
- **`usd` is environment-dependent.** With no pricing table and no
  provider-reported cost the dimension sits at 0 and no `usd` rung can ever
  fire. Verify it advances before relying on it; these PoCs use `tokens`.
- **The persona lives in `.jaato/agents/<name>.md` and resolves by *agent*
  name** — `create_session(profile=...)` alone leaves the model with no
  instructions at all.

## Harness design

`runners/chain_run.py` runs baseline and capped off **one code path**, switched
by `CHAIN_CID`. That is the property that makes the comparison sound — it
cannot drift by someone changing the harness between runs.

```bash
# baseline: each stage on its own envelope, no cascade cap
CHAIN_MODE=baseline python runners/chain_run.py

# capped: same code, same profiles, plus a cascade pool
CHAIN_MODE=capped CHAIN_CID=my-cid CHAIN_POOL=12000 python runners/chain_run.py

# probe a single stage before committing to a full chain
CHAIN_STAGES=stage-1-survey python runners/chain_run.py
```

Three details in it encode bugs hit while building it, and are load-bearing:

- `_d()` coerces pydantic payloads before any `.get()`. Event payloads are
  objects, not dicts; an `isinstance(payload, dict)` guard is a silent
  false-negative that populates nothing while looking correct.
- Handlers are wrapped so a fault prints `HANDLER-ERROR` instead of stalling
  and looking like a framework hang.
- A zero-turn stage reports `NO TURNS - cause unrecorded` rather than
  defaulting to success. A harness must not report success from absence of
  evidence.

It reads `spend_total_tokens` but does not depend on it; the pool reading via
`cascade_budget_get` is authoritative.

## Running it

Needs a jaato daemon listening on a socket, and a workspace `.env`
(git-ignored) supplying the provider credential:

```
JAATO_OPENROUTER_API_KEY=sk-or-...
JAATO_PROFILE_SET=cascade
```

```bash
# baseline: each stage on its own envelope, no cascade cap
CHAIN_MODE=baseline python runners/chain_run.py

# capped: same code, same profiles, plus a cascade pool
CHAIN_MODE=capped CHAIN_CID=my-cid CHAIN_POOL=12000 python runners/chain_run.py
```

`runners/*.json` are the captured results, including each run's daemon-log
slice — kept as the evidence behind the tables above.

## ⚠️ Providers and API keys — what works without jaato-premium

**The provider always belongs in the profile, never in the environment.** These
profiles declare it per-profile and per `model_tiers` entry:

```yaml
provider: openrouter
model_tiers:
  planner:  { model: anthropic/claude-opus-4,    provider: openrouter }
  executor: { model: anthropic/claude-haiku-4.5, provider: openrouter }
```

That is what lets a single tier ladder span providers, and it is why no
`JAATO_PROVIDER` variable appears anywhere here.

**The API key is referenced from the profile too — but how you reference it
depends on whether you have jaato-premium.**

| | pattern | needs premium? |
|---|---|---|
| env-var interpolation | `api_key: "${JAATO_OPENROUTER_API_KEY}"` | **no** |
| secret URI | `api_key: "pass://jaato/openrouter/api-key"` | **yes** |

These PoCs use the **env-var** form deliberately, so they run against a public
checkout of jaato with nothing else installed.

`pass://` is the nicer pattern — the credential then has no representation in
the workspace at all, so there is nothing to leak — but the resolver behind it
ships in **jaato-premium**, which is a separate, private package. The public
`jaato` repo contains only the consumer side of that seam
(`_discover_secret_resolvers` looks for a `jaato.premium` entry point).

**The failure mode if you use `pass://` without premium is quiet, so it is worth
knowing.** An unregistered scheme does not raise. jaato logs a warning and then
**uses the literal URI string as the value** — so `pass://jaato/openrouter/api-key`
is sent to the provider *as the API key*, and you get an authentication error
that says nothing about secret resolution. The profile validates clean and fails
at connect, which is the same trap class as an unresolvable model id (see
*Authoring traps* above).

So: if you have premium, prefer `pass://`. If you are working from the public
repos alone, use `${VAR}` referenced from the profile and keep the value in a
git-ignored `.env`.

## Not included

The framework fixes are in jaato, each with its evidence chain in the commit
message of the fix. Nothing in this repo belongs there, and nothing here is
imported by it.
