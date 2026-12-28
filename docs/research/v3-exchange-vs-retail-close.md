# Which closing price is right when exchanges and sportsbooks disagree?

2026-12-27. V3 looks good against the exchange close (+4.0% CLV) and flat against the retail consensus close (-0.1%). Actual results decide which one to believe.

**Test, fixed before looking at results:** for each player line with both closes at the same number, regress (outcome - retail fair) on (exchange fair - retail fair). A slope of 1 means the exchange price was right, 0 means the retail price was. One line per player per market, standard errors clustered by game. Definitions are V3's own: `exchange_benchmark` and consensus book 0, from pre-game frozen quotes (ADR 0012), with ESPN box scores.

| Sample | Lines | Games | Slope | SE |
|---|---|---|---|---|
| First look, partly chosen by V3 | 624 | 96 | +3.12 | 1.37 |
| **New games, independent of the first look** | 6,319 | 464 | **+1.15** | 0.39 |
| New NBA lines | 6,047 | 429 | +1.39 | 0.39 |
| New NFL lines (receptions only) | 972 | 117 | +0.57 | 1.09 |

**Reading:** in the NBA the exchange close is the better price. NFL is undecided. So V3's CLV against the exchange close is the measure to believe for NBA props.

**What it does not show:** that V3 makes money. Its own candidates are +0.8% flat ROI over 142 distinct bets (SE 8.4%). NBA +4.3% over 125, NFL -25% over 17. That is too few either way.

**Limits:** NBA points, rebounds, assists and a few combined lines, one season to Dec 26. Only lines with at least two exchange venues, about a third of the board. Players missing from the box score are dropped.

V3 stays off. ADR 0011's review was not passed, and this does not change its conditions after the fact.
