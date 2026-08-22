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

> **⚠️ Superseded — the stage-2 clamp no longer describes current behaviour.**
> Measured against jaato `f2de8012`; superseded by `cb62d3c9`.
>
> Under `cb62d3c9` a spawn that carries a `budget_control` — from a profile or
> an inline spec — is a delegation *with its own books*: it runs with exactly
> what it declared, is never clamped to the parent's remainder, never depletes
> the pot, and is never degraded when the pot crosses a rung. Only a spawn
> carrying **no** `budget_control` draws on the parent's remainder.
>
> Stage 2 declares `tokens: 9000`, so today it would run with 9000 rather than
> being clamped to 2773. **The rest of PoC #2 stands**: the pool depletion and
> the stage-3 refusal both still hold, because they concern children drawing on
> the pot. One headline number is superseded, not the result.
>
> PoC #3 below exercises the current rule directly, including both populations
> side by side in one cascade.

### PoC 3 — concurrent fan-out under one cascade pool (`runners/fanout_run.py`)

N children spawned **concurrently** against one pool. This is the case a
sequential chain cannot test: its stages are never running when another's spend
lands, so nothing ever has to be degraded *in flight*.

**Four claims.**

**1. Atomicity — conditional, and the qualifier is the point.** Under concurrent
spawn every child is clamped to `min(profile, cascade_remaining)` at the moment
it starts — and since nothing has been spent yet, they all legitimately receive
the *entire* pool as their individual ceiling. Spawn-time clamping therefore
*cannot* bound a fan-out; the aggregate ceiling rests entirely on degrading
children mid-flight. Measured both ways:

| | pool | outcome |
|---|---|---|
| push working | 15000 | held at exactly 15000 consumed |
| push broken (earlier build) | 15000 | **307% of cap**, no ceiling at all |

A best-effort push means one failed delivery leaves that child unbounded. There
is no floor under it.

**2. Bounded overshoot — held 6/6, unaveraged.**

```
run       Np  pooled spend  overshoot   bound   margin  held
run6       3        23682       8682   29211     5529   YES
run7       3        23739       8739   29223     5484   YES
rep2       3        23712       8712   29232     5520   YES
rep3       3        23727       8727   29226     5499   YES
n5         5        23673       8673   38685    15012   YES
claim4b    2        21385       6385   26948     5563   YES
```

The N=3 overshoot spread is **57 tokens (0.66%)** across four runs — a mechanism
merely getting away with it does not repeat that tightly.

**The bound is what to promise, not what to expect.** Overshoot does *not* scale
with N: 8673 at N=5 versus ~8700 at N=3, against a bound that scales to 38685.
Total pooled spend is ~23700 in every configuration — at N=3 each child does two
turns, at N=5 each does one. A fixed pot is consumed by roughly the same total
work however many children share it. The pot is exhausted mid-*wave*, and what
escapes is that wave's remainder: `(N − k) × one_turn`, where k is how many
children finished before the crossing. At N=5, 15000 is reached ~3.17 children
in, predicting `1.83 × 4735 = 8665` — **measured 8673**.

**3. Mid-flight push.** A running child is degraded rather than keeping its
spawn-time ceiling. Brownout and abort both land, cumulatively and in ladder
order:

```
budget[cascade-pushed]: degrading at 50% — planner: opus-4 -> haiku-4.5
budget[cascade-pushed]: degrading at 75% — planner: haiku-4.5 -> flash-lite
budget[cascade-pushed]: terminal action 'abort' at 100%
```

The 75% rung rebinds **from what the 50% rung set**. One rung shows a push
lands; two show they compose.

**Pushes are delayed, not lost.** A crossing that finds a child mid-turn does
not ack — the rung latches and applies at that child's next turn boundary. Six
consecutive runs, same signature, zero rungs lost. That delay *is* the overshoot
the bound accounts for. The probability a crossing finds *every* child busy
rises with N: at N=5 not one push acked promptly.

**4. Separate budgets.** A spawn carrying a `budget_control` is a delegation
*with its own books*; one carrying none draws on the pot. Both populations in
**one cascade at the same moment**, differing only in that block:

```
pooled   x2  spend=21385  cascade-pushed=4  refused=0
budgeted x2  spend=44456  cascade-pushed=0  refused=0
pool consumed = 15000.0 exactly

t=131.8  BOTH pooled:   [cascade-pushed] degraded opus-4 -> haiku-4.5
t=253.6  BOTH pooled:   budget_exhausted (cascade-pushed)   <- killed by the POT
t=256.6  budgeted-2:    [self-enforced] degraded opus-4 -> flash-lite
t=498.9  BOTH budgeted: [self-enforced] abort               <- own books, 245s later
```

The budgeted pair kept working for four minutes after the pot was exhausted and
both pooled children had been stopped.

> **The pot is not a cap on total family spend.** Total spend across that
> cascade was **65841 against a 15000 pot** — correct behaviour, because
> budgeted children are outside it. `cascade_budget_get` now returns a `covers`
> field saying so on the reply.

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

## What the validation caught in the fan-out

PoC #3 found five further defects, all of which required *concurrency* to
surface — the sequential chain of PoC #2 could not have produced any of them:

1. **Duplicate session ids under concurrent creation.** Ids were a
   second-resolution timestamp, and the collision check sat ~336 lines and a
   full runner spawn before the insert that would make it true — a ~7.3s
   check-then-act window. Three simultaneous spawns all received the same id.
   Sub-second entropy would *not* have fixed it: with that window they collide
   even when spawns are seconds apart.
2. **The degrade push froze the whole daemon.** It ran inline while holding the
   global `SessionManager` lock, doing N serial blocking RPCs — so it timed out
   *and* starved event delivery for every session on the daemon. One bug, two
   symptoms that looked unrelated.
3. **The push RPC never worked.** One wrong word in the dispatch (`env.params`
   for `env.args`). Every session-side unit test passed throughout, because
   none crossed the RPC boundary.
4. **The brownout ladder ran backwards.** Latching was per-*tracker*; two
   trackers watch the same ladder at different rates, and under concurrent
   spawn the pool crosses first. A child pushed down to flash-lite then applied
   its own lower rung and rebound *up* to a 10×-pricier model, precisely when
   the pot was most exhausted. Fixed by making "at most once, in ladder order"
   a property of the ladder rather than of whichever tracker noticed.
5. **Cascade degrade notices never reached any client.** Both client-facing
   channels are turn-scoped; a pushed rung can arrive between turns, when
   writing to either reaches nobody.

## No jaato-premium dependency

These exercises run against a **public checkout of jaato** with nothing else
installed. That is enforced, not asserted:

```bash
python runners/check_no_premium.py
```

It fails the build on four things, each of which looks like an ordinary jaato
feature from the outside and none of which fails loudly on its own:

| check | why it matters |
|---|---|
| no `pass://` secret URIs | the resolver is a `jaato.premium` entry point; without it jaato warns and passes the **literal URI through as the credential** |
| no reactor rules | the reactor engine ships under `jaato_premium.reactors` |
| only public plugins | a premium-only plugin makes the exercise unrunnable publicly |
| drivers import only `jaato_sdk` | `jaato_premium` is a private package |

Two of these were walked into by accident while building this repo. The
`pass://` one reached a published commit and had to be corrected. A README
sentence promising "no premium dependency" would have prevented neither —
which is the whole argument for the checker.

Every `IPCClient` call the drivers make (`connect`, `subscribe`,
`create_session`, `send_message`, `cascade_budget_set` / `get` / `clear`)
resolves to `jaato_sdk.client.ipc`. The cascade machinery demonstrated here —
spawn-time clamping, pool depletion, the mid-flight push, exhaustion refusal,
separate budgets — is daemon and session machinery, reachable from a plain IPC
client.

## Notes on method

Three habits did the work here, and each was earned by getting it wrong first.

**Run a control.** The uncapped baseline exists so that a shortened stage is
attributable to the cap rather than to variance. It also absorbed five harness
bugs before they could be mistaken for framework defects.

**Distrust your own instrument.** Every one of those bugs produced a
*confident wrong number*, not an error: an `isinstance` guard that silently
never fired against object payloads, timestamp arithmetic that dropped the
minutes, an over-broad predicate that matched a brownout notice and corrupted
the run, a subscription leak that made one stage report 310% of a limit that
aborts at 100%. A budget ceiling gives a hard upper bound on any spend figure —
a row exceeding it is a measurement fault by construction. Prefer the system's
own authoritative verdict over a client-side reconstruction.

**Never report success from absence of evidence.** A zero-turn stage reports
`NO TURNS - cause unrecorded`, not "completed". A bound that holds because the
run ended early is not evidence. Neither is a green claim whose mechanism never
engaged — which is why this repo distinguishes *conditional* results from
demonstrated ones.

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
