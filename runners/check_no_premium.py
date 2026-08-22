#!/usr/bin/env python
"""Fail if these exercises acquire a jaato-premium dependency.

These PoCs must run against a PUBLIC checkout of jaato with nothing else
installed. That is a property worth ENFORCING rather than believing: two
premium dependencies have already been walked into here by accident —
`pass://` secret URIs (resolver ships in jaato-premium) and, nearly, reactor
rules. Both look like ordinary jaato features from the outside.

Run before publishing or after editing any profile:
    python runners/check_no_premium.py
"""
import pathlib, re, sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
FAILS = []

def check(label, hits, why):
    if hits:
        FAILS.append((label, why, hits))
    print(f"  [{'FAIL' if hits else 'ok'}] {label}")
    for h in hits:
        print(f"         {h}")

cfg = list((ROOT / ".jaato").rglob("*.yaml")) + list((ROOT / ".jaato").rglob("*.md"))
# Exclude this file: it necessarily contains the very strings it hunts for,
# so scanning itself is a guaranteed false positive.
py = [f for f in (ROOT / "runners").glob("*.py")
      if f.name != pathlib.Path(__file__).name]

# 1. pass:// secret URIs — resolver is a jaato.premium entry point.
check("no pass:// secret URIs",
      [f"{p.relative_to(ROOT)}:{i}" for p in cfg + py
       for i, l in enumerate(p.read_text().splitlines(), 1)
       if "pass://" in l and not l.lstrip().startswith("#")],
      "the pass resolver ships in jaato-premium; a public checkout cannot resolve it "
      "and passes the literal URI through as the credential")

# 2. Reactor rules — the engine ships in jaato-premium.
check("no reactor rules declared",
      [str(d.relative_to(ROOT)) for d in
       [ROOT / ".jaato/reactors", ROOT / ".jaato/rules"] if d.exists()],
      "the reactor engine ships in jaato-premium")

# 3. Only plugins that exist in the public jaato-server tree.
PUBLIC = {"cli", "permission", "openrouter", "anthropic", "ollama", "file_edit",
          "mcp", "reliability", "references", "memory", "subagent"}
bad = []
for p in (ROOT / ".jaato/profiles").rglob("*.yaml"):
    for i, l in enumerate(p.read_text().splitlines(), 1):
        m = re.match(r"\s*-\s*([a-z_]+)(\(preload\))?\s*$", l)
        if m and m.group(1) not in PUBLIC:
            bad.append(f"{p.relative_to(ROOT)}:{i} -> {m.group(1)}")
check("only public plugins referenced", bad,
      "a premium-only plugin would make these exercises unrunnable publicly")

# 4. Drivers must import only the public SDK.
check("drivers import only jaato_sdk",
      [f"{p.relative_to(ROOT)}:{i}" for p in py
       for i, l in enumerate(p.read_text().splitlines(), 1)
       if re.match(r"\s*(from|import)\s+jaato_premium", l)],
      "jaato_premium is a private package")

print()
if FAILS:
    print("PREMIUM DEPENDENCY DETECTED — these exercises would not run on a public checkout:")
    for label, why, hits in FAILS:
        print(f"  {label}: {why}")
    sys.exit(1)
print("No premium dependency. These exercises run against a public jaato checkout.")
