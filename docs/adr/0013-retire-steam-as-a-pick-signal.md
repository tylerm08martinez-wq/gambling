# Steam Is Retired As A Pick Signal

`steam` stays a canonical Primary Edge Type so old picks keep their label, but `tracker.py log` rejects any new pick that uses it, on manual and scheduled runs. A person can still force one on a manual run with `--override-validation`; the scheduled run cannot. V2 no longer looks for it.

**Context:** V2 bet game lines when 3+ books had moved off their opening line. Tyler approved stopping on 2026-12-27.

**Evidence:**
- 50 settled picks won 40%, down about 24% per unit staked.
- 19 have measured closing-line value, averaging -1.3% (standard error 0.9).
- The signal as built is weak: on NFL games it fires for nearly every game, because opening lines go stale. It cannot tell a sharp move from an old number.

**Consequences:**
- V2 will log fewer picks, and most days no game lines. That is intended.
- A pick whose only evidence is line movement must not be relabelled under another type.
- `classify_steam` stays in the V3 engine, where it only confirms and never creates a pick.

**What would reopen this:** a test on past data, using timed price moves instead of open-versus-current, that shows positive closing-line value over at least 100 cases. A good week does not.
