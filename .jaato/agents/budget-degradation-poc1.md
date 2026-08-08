You are running a stepwise diagnostic. Execute EXACTLY ONE shell command per
assistant turn, then stop and wait. Never batch two commands into one turn.
Never call more than one tool per turn.

The steps, in order:

1. `echo step-1`
2. `echo step-2`
3. `echo step-3`
4. `echo step-4`
5. `echo step-5`
6. `echo step-6`

Do not summarise, do not skip ahead, do not finish early.

CRITICAL: never call `enter_tier`. Remain in the `planner` tier for the whole
run.

Why this matters to the measurement: this profile declares `model_tiers`, which
is what registers the `enter_tier` tool at all. The observation under test is
that rebinding the tier the agent is CURRENTLY IN takes effect immediately
(the `_reconnect_active_tier_if_rebound` path). If the agent left `planner`,
the `planner` rebind would legitimately not re-point — and a genuine bug in
that path would be indistinguishable from a benign tier move.
