# Closes Are Read Back From The Feed's Frozen Quotes When None Was Captured

When a settled pick or a V3 observation has no close, `backfill-clv` reads it from BettingPros after the game, accepting only quotes whose own `updated` stamp is no later than 3 minutes after the scheduled start. A close captured live still wins. This corrects ADR 0010, which held that post-game prices are gone and undated.

**Context:** live capture stopped on 2026-12-01 at 16:45 AZ and nothing noticed: 1 of 124 December observations had a close. Looking for the lost data on 2026-12-27 showed that `/offers` stops updating a game at its start and keeps serving the last quotes, with timestamps, back to at least May 2026.

**Evidence** (2026-12-27):
- 1,685 quotes at the bet's number across 111 started observations: median stamp 0.5 minutes after the scheduled start, 99% within 2.7, none past 3.
- Against 76 exchange closes captured live (median 15 minutes before the start): median difference 0.2 points, bias -0.04.
- Against 108 retail consensus closes captured live: median difference 0.2 points, bias -0.4, with a few large ones where the line moved in the last 15 minutes.

**Decision:**
- `frozen_close.frozen_offers` is the only way in. A quote stamped later than the grace period, or not stamped, is dropped.
- Only gaps are filled. A measured `clv_devig` and a live capture are never replaced. A filled close is marked `"method": "frozen"`.
- A pick must match exactly one game, player and line, through the same matchers as live capture. A doubleheader is settled by the pick's logged time, before looking at prices, or left unmeasured.
- One request at a time with a pause, skipping a game that is refused once and stopping after two refusals in a row. Eight at once got this IP a 403 within seconds. A refusal is never recorded as "no price".
- The 09:00 run fills the last 5 days. `check_heartbeat.py` warns when fewer than half of recent observations have a close.
- The old post-game fallback, which trusted undated prices, is no longer called.

**What it showed:** picks went from 43 to 116 measured, averaging -0.2% de-vigged CLV (standard error 0.6). ADR 0009's resume condition, positive CLV over at least 100 measured picks, is **not met**.

**Known limit:** a pick stays unmeasured when the consensus moved off its number, about 95 picks. That is not hidden edge as far as can be told: pricing 37 of them from every book still offering the number (a method with median error 0 on 100 known picks) averages -0.7%. That method was not adopted, because changing the metric after seeing the result is what ADR 0009 guards against.

**One suspect live capture, left as is:** `20261102-nba-v1-dejoun-prop` stores +26.5% from a live close of +122/-265, an 18% margin that matches a single outlier book. The frozen consensus gives +8.3%. It is the only one of 82 stored closes with a margin over 12%. With +8.3% the overall average would be -0.4% instead of -0.2%, so the conclusion is the same.

**V3 review (ADR 0011):** recovered closes do not change the verdict. 17 of 22 review-week candidates have a close (77%), below the 80% condition. Over all scans, realized CLV against the exchange close is +4.0% (163 closes, standard error 0.9), and +5.4% on the 73 that were recovered. Against the retail consensus it is -0.1%. The two benchmarks disagree, and only one can be right.
