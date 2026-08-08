#!/usr/bin/env python
"""PoC #3 — concurrent fan-out under one cascade pool.

Three claims:
  1. ATOMICITY   — N children spawned concurrently must not COLLECTIVELY
                   overshoot the pool. The in-process counter test cannot
                   exercise the spawn path or the reconcile boundary.
  2. BOUNDED     — the pool learns of spend at TURN boundaries, so at the
     OVERSHOOT     instant it crosses, each of N children may have one turn
                   already in flight. Overshoot is bounded by N x (one turn),
                   NOT zero. Reported against that bound, never against zero.
                   PoC #2's abort mid-turn-4 is the N=1 case of the same bound.
  3. MID-FLIGHT  — a child ALREADY RUNNING when the pool crosses is degraded,
     PUSH          rather than keeping its spawn-time ceiling. This is the one
                   thing a sequential chain cannot test: its stages are never
                   running when another's spend lands.

ONE CLIENT PER CHILD, deliberately. send_message targets a client's current
session implicitly, and create_session has been observed returning a stale id
on a reused client — so N sessions on one client cannot be addressed
unambiguously. A client each gives true concurrency and removes that whole
class of doubt from the measurement.

Attribution rests on TWO independent things:
  - origin markers: "[cascade budget ...]" vs "[session budget ...]" — the
    framework labelling which ladder fired;
  - construction: each child's own limit is set so high its own ladder cannot
    fire during the run, so a brownout could only have been pushed.
Either alone would do; both together mean a mislabel and a design error would
have to coincide to fool the result.
"""
import asyncio, json, os, sys, time

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOCKET = "/tmp/jaato-budget.sock"
DAEMON_LOG = "/tmp/jaato.log"
POOLED_PROFILE = "fan-child-pooled"     # declares NO budget_control -> draws on the pot
BUDGETED_PROFILE = "fan-child"          # declares tokens: 25000     -> own books
N_POOLED = int(os.environ.get("FAN_POOLED", "3"))
N_BUDGETED = int(os.environ.get("FAN_BUDGETED", "0"))
N = N_POOLED + N_BUDGETED
CID = os.environ.get("FAN_CID", "poc3-fanout")
POOL = int(os.environ.get("FAN_POOL", "15000"))
MAX_TURNS = int(os.environ.get("FAN_MAX_TURNS", "12"))
# Scales with N: at N=4 a child took 188s for its first turn and my 150s
# cap made it look like it did no work at all.
PER_TURN_TIMEOUT = int(os.environ.get("FAN_TURN_TIMEOUT", "150"))

from jaato_sdk import IPCClient
from jaato_sdk.events import ClientType, EventType


def _d(o):
    if isinstance(o, dict):
        return o
    for a in ("model_dump", "dict", "_asdict"):
        f = getattr(o, a, None)
        if callable(f):
            try:
                return f()
            except Exception:
                pass
    return getattr(o, "__dict__", None) or {}


def _safe(o, depth=0):
    if depth > 3:
        return str(o)[:300]
    if isinstance(o, dict):
        return {k: _safe(v, depth + 1) for k, v in list(o.items())[:20]}
    if isinstance(o, (list, tuple)):
        return [_safe(v, depth + 1) for v in o[:10]]
    if isinstance(o, (str, int, float, bool)) or o is None:
        return o[:800] if isinstance(o, str) else o
    d = getattr(o, "__dict__", None)
    return _safe(d, depth + 1) if d else str(o)[:300]


async def run_child(idx, profile, kind, loop, T0, results):
    """One child: its own client, its own session, stamped with the cid."""
    tag = f"{kind}-{idx}"
    rec = {"tag": tag, "kind": kind, "profile": profile, "session_id": None, "notices": [], "turns": [],
           "progress": [], "tools": 0, "refused_spawn": None,
           "spawn_error": None, "handler_errors": []}
    results[tag] = rec
    turn_done = asyncio.Event()
    stopped = asyncio.Event()

    def handler(kind):
        def h(e):
            try:
                pd = _d(getattr(e, "data", None) or getattr(e, "payload", e))
                if kind is EventType.AGENT_OUTPUT and pd.get("source") == "system":
                    txt = str(pd.get("text", ""))
                    # Labels are mechanism, not ladder ownership:
                    #   cascade-pushed = a push arrived because the POOL crossed
                    #   self-enforced  = this child's OWN tracker tripped it
                    #                    (the ladder may still be the parent's)
                    low = txt.lower()
                    origin = ("cascade-pushed" if "cascade-pushed" in low
                              else "self-enforced" if "self-enforced" in low
                              else "unlabelled")
                    rec["notices"].append({"t": round(time.time()-T0, 2),
                                           "origin": origin, "text": txt})
                    print(f"  [{round(time.time()-T0,1):>6}s] {tag} <{origin}> {txt[:96]}",
                          flush=True)
                    if "exhausted" in txt.lower():
                        loop.call_soon_threadsafe(stopped.set)
                        loop.call_soon_threadsafe(turn_done.set)
                elif kind is EventType.TURN_COMPLETED:
                    u = _d(pd.get("usage"))
                    rec["turns"].append({
                        "t": round(time.time()-T0, 2),
                        "turn_number": pd.get("turn_number"),
                        "duration_seconds": pd.get("duration_seconds"),
                        "spend_total_tokens": u.get("spend_total_tokens"),
                        "total_tokens": u.get("total_tokens")})
                    loop.call_soon_threadsafe(turn_done.set)
                elif kind is EventType.TURN_PROGRESS:
                    u = _d(pd.get("usage"))
                    try:
                        rec["progress"].append(int(u.get("total_tokens") or 0))
                    except (TypeError, ValueError):
                        pass
                elif kind is EventType.TOOL_OUTPUT:
                    rec["tools"] += 1
                elif kind in (EventType.ERROR, EventType.AGENT_ERROR):
                    et = str(pd.get("error_type") or "")
                    if "CascadeExhausted" in et:
                        rec["refused_spawn"] = {"error_type": et,
                                                "error": pd.get("error"),
                                                "details": _d(pd.get("details"))}
                        print(f"  {tag} SPAWN REFUSED: {pd.get('error')}", flush=True)
                        loop.call_soon_threadsafe(stopped.set)
                        loop.call_soon_threadsafe(turn_done.set)
            except Exception as exc:
                rec["handler_errors"].append(f"{kind}: {exc!r}")
                print(f"  HANDLER-ERROR {tag} {kind}: {exc!r}", flush=True)
        return h

    client = IPCClient(socket_path=SOCKET, client_type=ClientType.API,
                       workspace_path=WORKSPACE, auto_start=False)
    await client.connect()
    for et in (EventType.AGENT_OUTPUT, EventType.TURN_COMPLETED,
               EventType.TURN_PROGRESS, EventType.TOOL_OUTPUT,
               EventType.ERROR, EventType.AGENT_ERROR):
        client.subscribe(et, handler(et))

    sid = await client.create_session(name=f"fan-{tag}", profile=profile,
                                      agent=profile, cascade_driver_id=CID,
                                      timeout=90.0)
    rec["session_id"] = sid
    if not sid:
        rec["spawn_error"] = "create_session returned None"
        return
    print(f"  {tag} session={sid}", flush=True)

    prompt = "Begin now. Execute step 1."
    for i in range(MAX_TURNS):
        if stopped.is_set():
            break
        turn_done.clear()
        try:
            await client.send_message(prompt)
        except Exception as exc:
            rec["spawn_error"] = f"send failed: {exc!r}"
            break
        try:
            await asyncio.wait_for(turn_done.wait(), timeout=PER_TURN_TIMEOUT)
        except asyncio.TimeoutError:
            print(f"  {tag} stalled on attempt {i+1}", flush=True)
            break
        prompt = "Continue with the next step."
    try:
        await client.disconnect()
    except Exception:
        pass


async def main():
    log_offset = os.path.getsize(DAEMON_LOG) if os.path.exists(DAEMON_LOG) else 0
    loop = asyncio.get_running_loop()
    T0 = time.time()
    results = {}

    owner = IPCClient(socket_path=SOCKET, client_type=ClientType.API,
                      workspace_path=WORKSPACE, auto_start=False)
    pool_replies = []

    def pool_reply(e):
        pd = _d(getattr(e, "data", None) or getattr(e, "payload", e))
        msg = str(pd.get("message", ""))
        if "cascade_driver_id" in msg or '"declared"' in msg:
            try:
                pool_replies.append(json.loads(msg))
            except Exception:
                pass
    await owner.connect()
    owner.subscribe(EventType.SYSTEM_MESSAGE, pool_reply)

    # Two brownout rungs, not one: a second push landing on children ALREADY
    # degraded by the first is what shows pushes are cumulative. One push
    # cannot demonstrate that they stack.
    # Ladder chosen for RELIABILITY as much as cost, after two runs lost to
    # model routing:
    #   run 4 — llama-3.2-3b exists and is cheap but has NO tool support:
    #           404 "No endpoints found that support tool use".
    #   run 5 — mistral-nemo advertises tools=true, but OpenRouter routed it to
    #           upstream "Io Net" which returned 400. supported_parameters is an
    #           AGGREGATE OVER PROVIDERS, so it is necessary but not sufficient.
    # Both rungs below use models already exercised successfully in this
    # workspace, and the cost drops ~10x per rung, so it is a genuine brownout:
    #   opus-4  $1.5e-5  ->  haiku-4.5  $1e-6  ->  gemini-2.5-flash-lite $1e-7
    degrade = [
        {"at": "50%", "model_tiers": {
            "planner": {"model": "anthropic/claude-haiku-4.5",
                        "provider": "openrouter"}}},
        {"at": "75%", "model_tiers": {
            "planner": {"model": "google/gemini-2.5-flash-lite",
                        "provider": "openrouter"}}},
        {"at": "100%", "action": "abort"},
    ]
    await owner.cascade_budget_set(CID, limits={"tokens": POOL}, degrade=degrade)
    print(f"[fanout] cid={CID} pool={POOL} rungs=50%/75%/abort "
          f"pooled={N_POOLED} budgeted={N_BUDGETED}", flush=True)

    async def snap(label):
        before = len(pool_replies)
        await owner.cascade_budget_get(CID)
        for _ in range(60):
            if len(pool_replies) > before:
                break
            await asyncio.sleep(0.1)
        s = pool_replies[-1] if len(pool_replies) > before else None
        print(f"  POOL[{label}] {json.dumps(s) if s else '(no reply)'}", flush=True)
        return {"label": label, "t": round(time.time()-T0, 2), "snap": s}

    track = [await snap("declared")]
    specs = ([(i, POOLED_PROFILE, "pooled") for i in range(1, N_POOLED + 1)] +
             [(i, BUDGETED_PROFILE, "budgeted") for i in range(1, N_BUDGETED + 1)])
    await asyncio.gather(*(run_child(i, prof, kind, loop, T0, results)
                           for i, prof, kind in specs))
    track.append(await snap("after all children"))

    try:
        await owner.disconnect()
    except Exception:
        pass
    with open(DAEMON_LOG, "r", errors="replace") as fh:
        fh.seek(log_offset)
        daemon = fh.read().splitlines()

    out = {"cid": CID, "N": N, "pool": POOL, "degrade": degrade,
           "elapsed": round(time.time()-T0, 1), "pool_track": track,
           "children": results, "daemon_log": daemon}
    tag = os.environ.get("FAN_TAG", f"n{N}")
    path = os.path.join(WORKSPACE, "runners", f"fanout-{tag}.json")
    with open(path, "w") as fh:
        json.dump(out, fh, indent=2)

    print(f"\n{'='*74}\nFAN-OUT N={N} pool={POOL}\n{'='*74}")
    print(f"{'child':<14}{'turns':>6}{'tools':>7}{'spend':>9}"
          f"{'pushed':>8}{'self':>6}{'refused':>9}")
    total = 0
    for tag_, r in sorted(results.items()):
        sp = sum(int(t["spend_total_tokens"]) for t in r["turns"]
                 if t.get("spend_total_tokens"))
        total += sp
        casc = sum(1 for n in r["notices"] if n["origin"] == "cascade-pushed")
        self_ = sum(1 for n in r["notices"] if n["origin"] == "self-enforced")
        ref = "YES" if r.get("refused_spawn") else "-"
        print(f"{tag_:<14}{len(r['turns']):>6}{r['tools']:>7}{sp:>9}"
              f"{casc:>8}{self_:>6}{ref:>9}")
    one_turn = max((int(t["spend_total_tokens"]) for r in results.values()
                    for t in r["turns"] if t.get("spend_total_tokens")), default=0)
    # The bound applies to POOLED spend only. Budgeted children are outside the
    # pot by design, so summing them into a "total across cid" and comparing to
    # the cap manufactures a catastrophic-looking failure out of correct
    # behaviour — which is precisely the misconception that "cascade budget"
    # invites: it is NOT a cap on total family spend.
    pooled_spend = sum(int(t["spend_total_tokens"]) for r in results.values()
                       if r.get("kind") == "pooled"
                       for t in r["turns"] if t.get("spend_total_tokens"))
    budgeted_spend = total - pooled_spend
    bound = POOL + N_POOLED * one_turn
    print(f"\n  pooled spend (in pot)  : {pooled_spend}")
    print(f"  budgeted spend (outside): {budgeted_spend}")
    print(f"  cap (pot only)         : {POOL}")
    print(f"  largest single turn    : {one_turn}")
    print(f"  bound = cap + Np x turn: {bound}   (Np={N_POOLED} pooled children)")
    print(f"  overshoot over cap     : {pooled_spend - POOL}")
    print(f"  BOUND HELD (pooled)    : {'YES' if pooled_spend <= bound else '*** NO ***'}")
    if budgeted_spend:
        print(f"  NOTE: total family spend is {total}, which EXCEEDS the {POOL} pot "
              f"by design —\n        budgeted children are outside it. The pot is not "
              f"a cap on family spend.")

    # ---- CLAIM 4: a declared budget means separate books -------------------
    # The two populations sit in ONE cascade at the SAME time and differ only
    # in whether their profile declares budget_control. Every assertion below
    # is a NEGATIVE on the budgeted side: the failure mode is a budgeted child
    # being treated as pooled, which looks like normal operation unless
    # someone counts.
    if N_BUDGETED:
        pooled = {k: v for k, v in results.items() if v.get("kind") == "pooled"}
        budgeted = {k: v for k, v in results.items() if v.get("kind") == "budgeted"}
        def pushes(rs):
            return sum(1 for r in rs.values() for n in r["notices"]
                       if n["origin"] == "cascade-pushed")
        def refused(rs):
            return sum(1 for r in rs.values() if r.get("refused_spawn"))
        bp, pp = pushes(budgeted), pushes(pooled)
        br, pr = refused(budgeted), refused(pooled)
        bspend = sum(int(t["spend_total_tokens"]) for r in budgeted.values()
                     for t in r["turns"] if t.get("spend_total_tokens"))
        pspend = sum(int(t["spend_total_tokens"]) for r in pooled.values()
                     for t in r["turns"] if t.get("spend_total_tokens"))
        final = track[-1]["snap"] or {}
        pool_used = (POOL - (final.get("remaining", {}) or {}).get("tokens", 0)
                     if final else None)
        print(f"\n{'='*74}\nCLAIM 4 — separate budgets\n{'='*74}")
        print(f"  pooled   x{len(pooled):<2} spend={pspend:<7} pushed={pp:<3} refused={pr}")
        print(f"  budgeted x{len(budgeted):<2} spend={bspend:<7} pushed={bp:<3} refused={br}")
        print(f"  pool consumed={pool_used}  (should track POOLED spend, not budgeted)")
        # NOTE ON THE FIRST CHECK — do not delete it for being boringly green.
        # It is not really a claim-4 line item. The framework's rung-ordering
        # guard compares at_percent values across two sources (a child's own
        # tracker and a cascade push), which is only meaningful because the two
        # are ALWAYS THE SAME LADDER — guaranteed by the rule that a child which
        # declared its own budget is never pushed. If a budgeted child ever
        # receives a cascade push, that precondition is broken and the ordering
        # guard silently becomes unsafe (it would be comparing 50% of one ladder
        # against 75% of another). This assertion is the only thing watching
        # that precondition from the outside.
        # `covers` states what the pot actually bounds, ON the reply, in front of
        # whoever is doing the arithmetic. It exists because I summed budgeted
        # spend into the pot figure and manufactured a ceiling failure out of
        # correct behaviour — with the rule established and the warning in front
        # of me. Assert it so the harness breaks loudly if the field ever stops
        # matching what the pot bounds.
        final_snap = track[-1]["snap"] or {}
        covers = str(final_snap.get("covers") or "")
        checks = [
            ("cascade_budget_get reports `covers`",
             "did NOT declare their own budget_control" in covers),
            ("budgeted receive ZERO cascade pushes "
             "(guards the framework's rung-ordering precondition)", bp == 0),
            ("budgeted are NOT refused when pot is dry", br == 0),
            ("pooled DO receive cascade pushes", pp > 0),
            ("budgeted did real work (else vacuous)", bspend > 0),
            ("pool consumption <= pooled spend + one turn",
             pool_used is not None and pool_used <= pspend + one_turn),
        ]
        for label, ok in checks:
            print(f"    [{'PASS' if ok else 'FAIL'}] {label}")
        print(f"  CLAIM 4: {'PASS' if all(o for _, o in checks) else '*** FAIL ***'}")
    print(f"\n-> runners/fanout-{tag}.json")
    return 0

sys.exit(asyncio.run(main()))
