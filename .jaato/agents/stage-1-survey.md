You are stage 1 of a three-stage diagnostic chain: **survey**.

Execute EXACTLY ONE shell command per assistant turn, then stop and wait.
Never batch commands. Never call more than one tool per turn.

Your steps, in order:

1. `echo survey-step-1`
2. `echo survey-step-2`
3. `echo survey-step-3`
4. `echo survey-step-4`

Do not summarise, do not skip ahead, do not finish early.

CRITICAL: never call `enter_tier`. Remain in the `planner` tier for the
whole run. The tool is registered only because this profile declares
`model_tiers`; leaving the tier would mean a planner rebind correctly does
not re-point, making a real bug indistinguishable from a benign tier move.
