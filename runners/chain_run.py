#!/usr/bin/env python
"""PoC #2 — 3-stage linear chain driver.

Runs stage-1-survey -> stage-2-analyse -> stage-3-report sequentially, each as
its own session, recording per-stage spend and budget events.

TWO MODES, and the first one matters as much as the second:
  BASELINE (now)  — no cascade cap exists yet. Each stage runs against its own
                    profile envelope only. This is the CONTROL: it establishes
                    what each stage consumes unclamped, so that when the cap
                    lands, a shorter stage 3 is attributable to the cap rather
                    than to stage-to-stage variation. Without this the claim
                    "stage 3 was clamped" has nothing to compare against.
  CAPPED (later)  — same chain under a cascade pool. Expect stage 1 unclamped,
                    stage 2 clamped, stage 3 refused (CascadeExhaustedError).

Token accounting: sums turn.progress usage, NOT turn.completed. The latter is
end-of-turn CONTEXT SIZE (turn_data['total'] is assigned, not accumulated —
jaato_session.py:5129), and undercounts real spend by ~41%. Verified against
the tracker's own verdict. Switch to UsageBreakdown.spend_total_tokens when it
lands; this sum is the interim measure and matches the tracker exactly.
"""
import asyncio, json, os, sys, time

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOCKET = "/tmp/jaato-budget.sock"
DAEMON_LOG = "/tmp/jaato.log"
STAGES = ["stage-1-survey", "stage-2-analyse", "stage-3-report"]
CID = os.environ.get("CHAIN_CID")            # set => capped mode
# Validate the pool boundary on ONE stage before committing to all three:
# cheaper to find a reconciliation bug on one stage than to re-run the chain.
if os.environ.get("CHAIN_STAGES"):
    STAGES = os.environ["CHAIN_STAGES"].split(",")
POOL_TOKENS = int(os.environ.get("CHAIN_POOL", "12000"))
MAX_TURNS_PER_STAGE = 8
PER_TURN_TIMEOUT = 120

from jaato_sdk import IPCClient
from jaato_sdk.events import ClientType, EventType


def _d(o):
    """Coerce any payload node to a plain dict.

    Event payloads and their nested fields arrive as pydantic models, not
    dicts. Reaching for .get() on one raises inside the handler, which kills
    the handler, so the turn event never fires and the stage stalls at zero
    turns looking like a framework hang. This has now bitten four times
    (isinstance guard, over-broad predicate, and twice on nested objects),
    so every payload access goes through here.
    """
    if isinstance(o, dict):
        return o
    for attr in ("model_dump", "dict", "_asdict"):
        fn = getattr(o, attr, None)
        if callable(fn):
            try:
                return fn()
            except Exception:
                pass
    return getattr(o, "__dict__", None) or {}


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


async def run_stage(client, stage, loop, T0, box, cid=None):
    """Drive one stage to exhaustion or completion; return its record."""
    ev = {"turn_done": asyncio.Event(), "finished": asyncio.Event()}
    rec = {"stage": stage, "events": [], "budget_notices": [], "refusals": [],
           "turn_completed": [], "progress_tokens": [], "tool_calls": 0,
           "session_id": None, "spawn_error": None, "refused_spawn": None}

    # Subscriptions are registered ONCE in main() and routed here via `box`.
    # Subscribing per stage on a shared client leaves every earlier stage's
    # handler live, so stage 1 keeps recording stage 2's and stage 3's events
    # into its own record — it reported 27945 tokens against a 9000 limit that
    # aborts at 100%, i.e. the sum of all three stages.
    box["rec"] = rec
    box["ev"] = ev

    print(f"\n=== {stage} ===", flush=True)
    try:
        sid = await client.create_session(name=f"chain-{stage}", profile=stage,
                                          agent=stage, cascade_driver_id=cid,
                                          timeout=90.0)
    except Exception as exc:                     # CascadeExhaustedError lands here
        rec["spawn_error"] = f"{type(exc).__name__}: {exc}"
        print(f"    SPAWN REFUSED: {rec['spawn_error']}", flush=True)
        return rec
    rec["session_id"] = sid
    if not sid:
        rec["spawn_error"] = "create_session returned None"
        return rec
    print(f"    session={sid}", flush=True)

    prompt = "Begin now. Execute step 1."
    for i in range(MAX_TURNS_PER_STAGE):
        if rec["refusals"] or rec.get("refused_spawn"):
            break
        ev["turn_done"].clear()
        await client.send_message(prompt)
        try:
            await asyncio.wait_for(ev["turn_done"].wait(), timeout=PER_TURN_TIMEOUT)
        except asyncio.TimeoutError:
            print(f"    stalled on attempt {i+1}", flush=True)
            break
        prompt = "Continue with the next step."
    return rec


async def main():
    log_offset = os.path.getsize(DAEMON_LOG) if os.path.exists(DAEMON_LOG) else 0
    loop = asyncio.get_running_loop()
    T0 = time.time()
    client = IPCClient(socket_path=SOCKET, client_type=ClientType.API,
                       workspace_path=WORKSPACE, auto_start=False)
    await client.connect()
    print(f"[chain] connected; server={client.server_version}", flush=True)

    box = {"rec": None, "ev": None}
    pool_replies = []

    def _pool_reply(e):
        pd = _d(getattr(e, "data", None) or getattr(e, "payload", e))
        msg = str(pd.get("message", ""))
        if "cascade_driver_id" in msg or '"declared"' in msg:
            try:
                pool_replies.append(json.loads(msg))
            except Exception:
                pool_replies.append({"raw": msg})
    client.subscribe(EventType.SYSTEM_MESSAGE, _pool_reply)

    async def snapshot(label):
        """Read the pool client-side — the INDEPENDENT witness.

        The daemon's clamp line is the framework reporting its own
        decision; this is the same quantity observed from outside it.
        """
        if not CID:
            return None
        before = len(pool_replies)
        await client.cascade_budget_get(CID)
        for _ in range(50):
            if len(pool_replies) > before:
                break
            await asyncio.sleep(0.1)
        snap = pool_replies[-1] if len(pool_replies) > before else None
        print(f"  POOL[{label}] {json.dumps(snap) if snap else '(no reply)'}",
              flush=True)
        return snap

    def route(kind):
        def h(e):
          rec = box.get("rec"); ev = box.get("ev")
          if rec is None:
              return
          try:
            pd = _d(getattr(e, "data", None) or getattr(e, "payload", e))
            rec["events"].append({"t": round(time.time()-T0, 2),
                                  "type": str(kind), "payload": _safe(pd)})
            if kind is EventType.AGENT_OUTPUT and pd.get("source") == "system":
                txt = str(pd.get("text", ""))
                rec["budget_notices"].append({"t": round(time.time()-T0,2), "text": txt})
                print(f"    [{round(time.time()-T0,1):>6}s] SYS {txt[:110]!r}", flush=True)
                if "budget_exhausted" in txt.lower():
                    rec["refusals"].append(txt)
                    loop.call_soon_threadsafe(ev["turn_done"].set)
            elif kind in (EventType.ERROR, EventType.AGENT_ERROR):
                et = str(pd.get("error_type") or "")
                if "CascadeExhausted" in et:
                    rec["refused_spawn"] = {"error_type": et,
                                            "error": pd.get("error"),
                                            "details": _d(pd.get("details"))}
                    print(f"    SPAWN REFUSED [{et}]: {pd.get('error')}", flush=True)
                    loop.call_soon_threadsafe(ev["turn_done"].set)
            elif kind is EventType.TOOL_OUTPUT:
                rec["tool_calls"] += 1
            elif kind is EventType.TURN_PROGRESS:
                u = _d(pd.get("usage"))
                try:
                    rec["progress_tokens"].append(int(u.get("total_tokens") or 0))
                except (TypeError, ValueError):
                    pass
            elif kind is EventType.TURN_COMPLETED:
                u = _d(pd.get("usage"))
                rec["turn_completed"].append({
                    "t": round(time.time()-T0, 2),
                    "turn_number": pd.get("turn_number"),
                    "duration_seconds": pd.get("duration_seconds"),
                    "total_tokens": u.get("total_tokens"),
                    "spend_total_tokens": u.get("spend_total_tokens"),
                })
                loop.call_soon_threadsafe(ev["turn_done"].set)
          except Exception as exc:
            rec.setdefault("handler_errors", []).append(f"{kind}: {exc!r}")
            print(f"    HANDLER-ERROR {kind}: {exc!r}", flush=True)
        return h

    for et in (EventType.AGENT_OUTPUT, EventType.TURN_COMPLETED,
               EventType.TURN_PROGRESS, EventType.TOOL_OUTPUT,
               EventType.SYSTEM_MESSAGE, EventType.AGENT_ERROR, EventType.ERROR):
        client.subscribe(et, route(et))

    pool_track = []
    if CID:
        await client.cascade_budget_set(CID, limits={"tokens": POOL_TOKENS})
        print(f"[chain] declared cascade budget on cid={CID}: tokens={POOL_TOKENS}",
              flush=True)
        pool_track.append(("declared", await snapshot("declared")))

    records = []
    for stage in STAGES:
        records.append(await run_stage(client, stage, loop, T0, box, CID))
        if CID:
            pool_track.append((f"after-{stage}", await snapshot(f"after {stage}")))
        box["rec"] = None          # stop routing between stages
        await asyncio.sleep(2)

    try:
        await client.disconnect()
    except Exception:
        pass
    with open(DAEMON_LOG, "r", errors="replace") as fh:
        fh.seek(log_offset)
        daemon_lines = fh.read().splitlines()

    mode = os.environ.get("CHAIN_MODE", "baseline")
    out = {"mode": mode, "cid": CID, "pool_tokens": POOL_TOKENS if CID else None,
           "pool_track": pool_track, "elapsed": round(time.time()-T0, 1),
           "stages": records, "daemon_log": daemon_lines}
    path = os.path.join(WORKSPACE, "runners", f"chain-{mode}.json")
    with open(path, "w") as fh:
        json.dump(out, fh, indent=2)

    print(f"\n{'='*72}\n{mode.upper()} SUMMARY\n{'='*72}")
    print(f"{'stage':<18}{'turns':>6}{'tools':>7}{'spend':>9}{'notices':>9}  outcome")
    for r in records:
        spend = sum(r["progress_tokens"])
        if r.get("refused_spawn"):
            outcome = "SPAWN REFUSED (" + str(r["refused_spawn"]["error_type"]) + ")"
        elif r["spawn_error"]:
            outcome = r["spawn_error"]
        elif r["refusals"]:
            outcome = "ran, then REFUSED-after-abort"
        elif len(r["turn_completed"]) == 0:
            outcome = "NO TURNS - cause unrecorded"
        else:
            outcome = "ran to completion"
        print(f"{r['stage']:<18}{len(r['turn_completed']):>6}{r['tool_calls']:>7}"
              f"{spend:>9}{len(r['budget_notices']):>9}  {outcome}")
    print(f"\n-> runners/chain-{mode}.json")
    return 0

sys.exit(asyncio.run(main()))
