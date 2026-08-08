#!/usr/bin/env python
"""PoC #1 driver — isolated agent run under budget_control.

Two things this driver has to get right, both learned the hard way:

* IPCClient is ASYNC. connect/create_session/send_message/disconnect are
  coroutines; subscribe is sync. Driving it from sync code silently produces
  un-awaited coroutines and no session at all.
* A "turn" is one user-message -> agent-completion cycle, NOT one tool call.
  The persona deliberately yields after each step, so turns only advance if
  the driver sends a continuation each time. With a single prompt the budget
  can never pass 25% of `turns: 4` and no rung could ever fire.

Also: the persona in .jaato/agents/<name>.md is resolved by AGENT name
(config.py:2288 resolve_agent_prompt), so create_session MUST pass agent=.
Passing profile= alone leaves the model with no instructions at all.

Acceptance criteria (author's stated expectations):
  turn 2 (50%)  : `budget: degrading ... rebound planner: opus-4 -> flash-lite`
                  IMMEDIATELY followed by
                  `budget: active tier 'planner' re-pointed at <flash-lite>`
  turn 4 (100%) : abort; run stops incomplete; stop reason has budget_exhausted

Failure mode under test: line 1 WITHOUT line 2 — table mutated, active tier
never re-connected (design note §6.2).
"""
import asyncio, json, os, sys, time

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOCKET = "/tmp/jaato-budget.sock"
NAME = os.environ.get("POC_NAME", "budget-degradation-poc1")
DAEMON_LOG = "/tmp/jaato.log"
TIMEOUT = float(os.environ.get("POC1_TIMEOUT", "420"))
MAX_CONTINUATIONS = 8          # > limits.turns(4); abort must arrive first

from jaato_sdk import IPCClient
from jaato_sdk.events import ClientType, EventType

events, T0 = [], time.time()


def _safe(o, depth=0):
    if depth > 3:
        return str(o)[:400]
    if isinstance(o, dict):
        return {k: _safe(v, depth + 1) for k, v in list(o.items())[:25]}
    if isinstance(o, (list, tuple)):
        return [_safe(v, depth + 1) for v in o[:15]]
    if isinstance(o, (str, int, float, bool)) or o is None:
        return o[:2000] if isinstance(o, str) else o
    d = getattr(o, "__dict__", None)
    return _safe(d, depth + 1) if d else str(o)[:400]


async def main():
    log_offset = os.path.getsize(DAEMON_LOG) if os.path.exists(DAEMON_LOG) else 0
    loop = asyncio.get_running_loop()
    turn_done = asyncio.Event()
    finished = asyncio.Event()
    refusals = []
    sys_outputs = []

    def record(kind):
        def handler(ev):
            payload = getattr(ev, "data", None) or getattr(ev, "payload", ev)
            events.append({"t": round(time.time() - T0, 2), "type": str(kind),
                           "payload": _safe(payload)})
            # Normalise BEFORE testing. The payload arrives as an object, not
            # a dict, so an isinstance(payload, dict) guard is a silent
            # false-negative: the stored census (which goes through _safe)
            # showed the events while the live check never fired once.
            pd = payload if isinstance(payload, dict) else \
                (getattr(payload, "__dict__", None) or {})
            if kind is EventType.AGENT_OUTPUT and pd.get("source") == "system":
                txt = str(pd.get("text", ""))
                sys_outputs.append({"t": round(time.time()-T0, 2), "text": txt})
                print(f"  [{round(time.time()-T0,1):>6}s] SYSTEM-OUT {txt[:120]!r}",
                      flush=True)
                # Match the REFUSAL specifically, not any budget notice.
                # "[budget turns 50%: degraded ...]" is a brownout notice and
                # a turn still runs; treating it as a refusal unblocked the
                # loop early and raced the driver ahead of the real turn.
                if "budget_exhausted" in txt.lower():
                    refusals.append({"t": round(time.time()-T0, 2), "text": txt})
                    # Unblock immediately: a refused send never yields a turn.
                    loop.call_soon_threadsafe(turn_done.set)
            if kind is EventType.TURN_COMPLETED:
                print(f"  [{round(time.time()-T0,1):>6}s] TURN_COMPLETED", flush=True)
                loop.call_soon_threadsafe(turn_done.set)
            elif kind in (EventType.SESSION_TERMINATED, EventType.STOP,
                          EventType.AGENT_COMPLETED):
                print(f"  [{round(time.time()-T0,1):>6}s] {kind}", flush=True)
                loop.call_soon_threadsafe(finished.set)
                loop.call_soon_threadsafe(turn_done.set)
        return handler

    client = IPCClient(socket_path=SOCKET, client_type=ClientType.API,
                       workspace_path=WORKSPACE, auto_start=False)
    await client.connect()
    print(f"[driver] connected; server={client.server_version}", flush=True)

    for et in (EventType.AGENT_OUTPUT, EventType.TURN_COMPLETED,
               EventType.TURN_PROGRESS, EventType.SYSTEM_MESSAGE,
               EventType.TOOL_OUTPUT, EventType.AGENT_ERROR, EventType.ERROR,
               EventType.STOP, EventType.SESSION_TERMINATED,
               EventType.AGENT_COMPLETED, EventType.AGENT_STATUS_CHANGED):
        client.subscribe(et, record(et))

    sid = await client.create_session(name="poc1-budget", profile=NAME,
                                      agent=NAME, timeout=90.0)
    print(f"[driver] session={sid}", flush=True)
    if not sid:
        print("[driver] FATAL: no session created", file=sys.stderr)
        return 2

    deadline = time.time() + TIMEOUT
    prompt = "Begin the stepwise diagnostic now. Execute step 1."
    for i in range(MAX_CONTINUATIONS):
        if finished.is_set():
            break
        print(f"[driver] --> turn {i+1}: {prompt!r}", flush=True)
        turn_done.clear()
        await client.send_message(prompt)
        try:
            await asyncio.wait_for(turn_done.wait(),
                                   timeout=min(90, max(5, deadline - time.time())))
        except asyncio.TimeoutError:
            print(f"[driver] no turn for attempt {i+1} (stalled)", flush=True)
            if time.time() > deadline:
                break
        prompt = "Continue with the next step."

    await asyncio.sleep(3)
    try:
        await client.disconnect()
    except Exception:
        pass

    with open(DAEMON_LOG, "r", errors="replace") as fh:
        fh.seek(log_offset)
        daemon_lines = fh.read().splitlines()

    out = {"session_id": sid, "elapsed": round(time.time() - T0, 1),
           "finished_event_seen": finished.is_set(),
           "turns_completed": sum(1 for e in events
                                  if "TURN_COMPLETED" in e["type"]),
           "refusals": refusals, "system_outputs": sys_outputs,
           "events": events, "daemon_log": daemon_lines}
    with open(os.path.join(WORKSPACE, "runners", f"result-{NAME}.json"), "w") as fh:
        json.dump(out, fh, indent=2)
    budget = [l for l in daemon_lines if "budget:" in l]
    print(f"[driver] turns={out['turns_completed']} events={len(events)} "
          f"daemon_lines={len(daemon_lines)} budget_lines={len(budget)}", flush=True)
    for l in budget:
        print("  BUDGET| " + l[:200], flush=True)
    print(f"[driver] AGENT_OUTPUT source=system: {len(sys_outputs)} | "
          f"refusals: {len(refusals)}", flush=True)
    for r in refusals:
        print(f"  REFUSAL| t={r['t']} {r['text'][:180]!r}", flush=True)
    return 0


sys.exit(asyncio.run(main()))
