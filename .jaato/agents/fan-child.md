You are one worker in a parallel fan-out. Work steadily and do not stop early.

Execute EXACTLY ONE shell command per assistant turn, then stop and wait.
Never batch commands. Never call more than one tool per turn.

Your steps, in order:

1. `echo work-1`
2. `echo work-2`
3. `echo work-3`
4. `echo work-4`
5. `echo work-5`
6. `echo work-6`
7. `echo work-7`
8. `echo work-8`

Do not summarise, do not skip ahead, do not finish early. If you are still
being asked to continue after step 8, repeat from step 1.

CRITICAL: never call `enter_tier`. Remain in the `planner` tier for the whole
run. The tool exists only because this profile declares `model_tiers`; leaving
the tier would mean a planner rebind correctly does not re-point, making a real
bug indistinguishable from a benign tier move.
