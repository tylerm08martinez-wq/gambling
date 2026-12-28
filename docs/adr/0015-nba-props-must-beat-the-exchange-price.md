# Scheduled NBA Props Must Beat The Exchange Price

`tracker.py log --run-type scheduled` looks up the Exchange Benchmark (ADR 0011) for every NBA player prop and rejects the pick unless its price beats it. No usable exchange price, an unreadable bet, or a feed problem is also a rejection. Tyler approved this on 2026-12-28.

**Context:** V2's instructions compared picks with Pinnacle, which has never been in the feed, so nothing was being checked. On 6,319 independent NBA and NFL player lines, results followed the exchange close and not the retail close, clearly so for the NBA (`docs/research/v3-exchange-vs-retail-close.md`).

**Decision:**
- The tracker fetches the price itself and stores what it found on the pick as `exchange_check`. It does not trust a number supplied by the agent.
- Any positive edge passes. V3's 3% gate is not applied, because this is a floor under V1 and V2, not a second V3.
- NBA props only. The NFL evidence is undecided, and MLB was not tested.
- Manual runs are not checked. `tracker.py exchange-check` tests a bet without logging it.

**Consequences:**
- Fewer NBA picks. About a quarter of December's lines had a usable exchange price.
- Points + assists, points + rebounds and rebounds + assists are rejected, because the tracker cannot read them reliably.
- The V3 trial (ADR 0014) is unaffected: it reads the scan, not the picks.
