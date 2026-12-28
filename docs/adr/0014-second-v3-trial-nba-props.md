# V3 Gets A Second Trial On NBA Props, Watched And Not Bet

V3's candidates are followed from 2026-12-29 under rules fixed here first. No V3 pick is logged and no money is staked. Tyler approved this on 2026-12-28.

**Context:** the ADR 0011 review **failed**. Only 13 of 22 candidates had a close at the time, and 17 of 22 (77%) after recovery (ADR 0012), against a required 80%. Since then, actual results on 6,319 independent player lines matched the exchange close rather than the retail close for NBA props, and were undecided for NFL (`docs/research/v3-exchange-vs-retail-close.md`). So the exchange close is a fair judge for NBA props, and only for those.

**What counts:** NBA player props found by the daily scan. One bet per game, stat, player and side, taken from the first scan that found it at its best price then. The same bet at several books counts once.

**When it ends:** the day the 100th bet appears, or 2027-02-28. At the recent rate, about 17 a week, that is early to mid February. The result is hidden until then.

**The verdict** uses realized CLV against the exchange close. A bet with no exchange close counts as zero.

| Verdict | When | Then |
|---|---|---|
| PASS | Average more than 2 standard errors above zero | V3 may start logging NBA props at 1 unit ($1-2), if Tyler says so |
| DROP | Average on measured bets is zero or below | V3 is retired |
| INCONCLUSIVE | Anything else, or thin data | No bets, and no extending this trial |

Thin data means fewer than 60 bets, a finished scan on under 80% of days, or an exchange close on under 50% of bets.

**Why these numbers:** over the 146 earlier NBA bets, 64% had an exchange close, averaging +3.9%. The old 80% mark could not have been met. Counting gaps as zero is stricter in its place: at the earlier rate the average would be about +2.5%, roughly four standard errors over 100 bets.

**Consequences:**
- Passing does not raise stakes. ADR 0009's condition still governs that.
- Profit and retail CLV are reported at the end but do not change the verdict.
- Earlier bets do not count, since they are why the trial exists.
- The paid-feed option in ADR 0011 stays deferred.
- `scripts/v3_trial.py` holds the rules. The nightly alarm announces the result.
