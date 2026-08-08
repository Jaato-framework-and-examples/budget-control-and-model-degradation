# Task: make the org's public examples runnable without jaato-premium

## The problem

Public example repos in the `Jaato-framework-and-examples` GitHub org tell users
to reference API keys as `pass://` secret URIs in their jaato profiles. **That
resolver ships in `jaato-premium`, a separate PRIVATE package.** Anyone who
clones a public example without premium cannot use those profiles.

### Verify this yourself before starting (do not take it on trust)

```bash
python -c "
import importlib.metadata as md
for ep in md.entry_points().select(group='jaato.premium'):
    print(ep.name, '->', ep.value, '| dist:', ep.dist.name, ep.dist.version)
"
# expect: secret_resolvers -> jaato_premium.secret_resolvers | dist: jaato-premium ...
```

The public `jaato` repo contains only the *consumer* side of that seam
(`_discover_secret_resolvers` in `jaato-server/shared/plugins/subagent/config.py`
looks for a `jaato.premium` entry point). `pass` is currently the only
registered scheme.

### Why it matters more than "unsupported"

The failure is **silent**. `resolve_secret_uri`
(`jaato-server/shared/config_resolver.py`, ~line 206) does not raise on an
unregistered scheme. It logs a warning and then **uses the literal URI string as
the value** — so `pass://jaato/openrouter/api-key` is sent to the provider *as
the API key*. The user gets an authentication error that never mentions secret
resolution, `jaato-scaffold validate` passes clean, and the failure only appears
at connect time.

## The correct patterns

Two rules, and only the second one varies:

1. **The provider is declared in the profile** — top level and per `model_tiers`
   entry. Never as a `JAATO_PROVIDER` environment variable. This is correct
   regardless of premium, so **do not change it** where it is already right.

2. **The credential is referenced from the profile**, one of two ways:

   | in the profile | needs premium? |
   |---|---|
   | `api_key: "${SOME_ENV_VAR}"` | no |
   | `api_key: "pass://some/path"` | **yes** |

   Public examples must use the **env-var** form.

Reference implementation (already done, use as the model):
`https://github.com/Jaato-framework-and-examples/budget-control-and-model-degradation`
— see its profiles under `.jaato/profiles/` and the
"⚠️ Providers and API keys" section of its README.

The org-wide heads-up is already published in the `.github` repo
(`profile/README.md`); individual repo READMEs should be consistent with it and
may link to it rather than restating it in full.

## Scope

Public repos in the org that reference `pass://` (counts from a shallow clone,
re-verify — they may have changed):

| repo | `pass://` refs |
|---|---|
| `the_Jaato_Arch_visualization` | ~27 |
| `enphase-energy-monitoring` | ~7 |
| `jaato-computer-use-example` | ~4 |
| `jaato-client-telegram` | ~3 |
| `jaato-langfuse-prompts-integration-poc` | ~1 |
| `jaato-tui-driven-tests` | ~1 |

Already handled, skip: `budget-control-and-model-degradation`, `.github`.

**`jaato` itself (~50 refs) is OUT OF SCOPE for unilateral edits.** It is the
framework repo and its docs are actively maintained. Report what you find there
and let its maintainer decide; do not push to it without asking.

## What to do, per repo

1. Clone it. Find every `pass://` occurrence.
2. **Triage before converting.** Not every occurrence is a public-checkout
   problem:
   - `api_key` / credential knobs in profiles a user is expected to RUN → convert
     to `${VAR}`.
   - Prose, architecture diagrams, or docs *describing* jaato's secret-URI
     capability → leave the mechanism described, but make sure the surrounding
     text says it requires jaato-premium.
   - A repo that genuinely only works with premium for other reasons → do not
     convert; add the note saying so.
   `the_Jaato_Arch_visualization` is likely mostly the second category — check
   before mass-editing 27 references.
3. For converted profiles, pick an obvious env var name (`JAATO_<PROVIDER>_API_KEY`
   matching what the repo already uses elsewhere if anything).
4. Make sure the repo's README documents the variable, and that `.env` (or
   whatever holds it) is in `.gitignore`. **Add the ignore rule if missing** —
   converting to env vars means users will now create a file with a live key in
   it, so an absent `.gitignore` entry turns this fix into a leak risk.
5. Add a short README note: which pattern the repo uses, that `pass://` needs
   jaato-premium, and the silent-failure warning. Link to the org README.
6. Commit per repo with a message explaining the premium dependency and the
   silent-failure mode. Push.

## Guardrails

- **Never commit a credential.** Before every push:
  `git diff --cached | grep -E 'sk-or-|sk-ant-|nvapi-|AIza[0-9A-Za-z_-]{30}'`
  must return nothing. Check the repo's history too if you add a `.gitignore`
  rule late.
- **Do not break a working setup.** If a repo's profiles are currently the only
  thing a maintainer runs, a rename of the env var is a breaking change — prefer
  the name already in use.
- **Validate, then RUN if you can.** `jaato-scaffold validate <workspace>` will
  NOT catch this class — an unresolvable secret URI and a nonexistent model id
  both validate clean and fail at connect. If a daemon is available, actually
  run one session per converted repo.
- Do not change `provider:` placement; it is already correct.
- If a repo has no profiles and no key handling, **skip it** — a note about
  secret resolvers there is noise.

## Deliverable

A per-repo summary: what was found, what was converted vs left as description,
what was added to the README/`.gitignore`, and whether it was verified by
validate-only or by a real run. Plus the `jaato` findings, unpushed, for its
maintainer.
