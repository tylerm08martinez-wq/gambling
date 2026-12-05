---
name: bet-tracker
description: Track and compare sports betting pick performance between V1-Trends and V2-Sharp models. Log results, view stats, and see which model is winning long-term. Use when logging a bet result, checking ROI, or comparing model performance.
argument-hint: [log | result | stats]
allowed-tools: Read, Write, WebSearch, Bash
---

# Bet Tracker

All data logic (stats, math, formatting) is handled by `tracker.py`. This skill orchestrates:
1. Auto-resolving open picks via web search
2. Calling `tracker.py` for all data operations
3. Writing the Daily Recap and intel log (the creative/analytical parts Codex does better)

**Script location:** `.agents/skills/bet-tracker/tracker.py`
**Data files:** `picks.json`, `actual_bets.json`, `betting-intel.md` — all in the same directory.

Use `python3` when running tracker commands on macOS; `python` may not be installed.

`actual_bets.json` is the only source of truth for the dashboard's My Bets tab. If a stale `.claude/skills/bet-tracker/actual_bets.json` file appears, run:
```bash
python3 ".agents/skills/bet-tracker/tracker.py" migrate-actual-bets
```
This merges legacy entries into `.agents/skills/bet-tracker/actual_bets.json` and removes the stale file. Do not point dashboard code at `.claude`.

---

## Action: `log`

Ask the user for:
1. Model (`v1-trends` or `v2-sharp`)
2. Sport
3. Bet description — always include the opponent (e.g. "D-Backs -1.5 RL vs TOR", "Braves ML vs PHI", "Curry 4+ 3PM vs LAL", "Under 5.5 — Stars vs Wild")
4. Odds/line (e.g. -110, +146)
5. Units (1, 2, or 3)
6. Pick score from skill output (if available)
7. Primary edge
8. For spread/RL bets: the spread number (e.g. 1.5 for a -1.5 RL). For ML: 0. For totals: the total number.
9. If the primary edge is Hard RLM: structured source evidence for public ticket data and line movement data.

Then run:
```bash
python3 ".agents/skills/bet-tracker/tracker.py" log \
  --model <model> \
  --sport "<sport>" \
  --bet "<full bet with opponent>" \
  --line <odds> \
  --units <units> \
  --score <score_or_omit> \
  --edge "<primary edge>" \
  --run-type manual \
  --line-num <signed spread/RL handicap, 0 for ML; for a prop or total, the threshold in the bet text, never odds> \
  --game-time "<start time in AZ time, e.g. '5:10 PM'>"
```

### Hard RLM validation

When logging a pick whose primary edge is Hard RLM, include structured validation fields:
```bash
  --primary-edge-type hard_rlm \
  --source-evidence-json '[{"category":"public_ticket_data","status":"usable","source":"<source>","freshness":"<today/current slate>"},{"category":"line_movement_data","status":"usable","source":"<source>","freshness":"<today/current slate>"}]'
```

Hard RLM requires both usable `public_ticket_data` and usable `line_movement_data`. If either is missing or degraded, the pick is rejected and written to `rejected-candidates.json` instead of `picks.json`.

Manual runs may override validation only with a written reason:
```bash
  --override-validation "Public ticket source was blocked, but source details were manually verified from screenshots"
```

Scheduled/cloud runs must pass `--run-type scheduled` and cannot override validation.

Confirm the logged pick to the user.

---

## Action: `result <id> <win|loss|push|void>`

Look up the pick by ID and check its `bet_type`. **The flags depend on the bet type. Never pass the game-line flags on a prop or total.**

**Player prop or game total** (`bet_type` `prop` or `total`):
```bash
python3 ".agents/skills/bet-tracker/tracker.py" resolve <id> <outcome> \
  --closing-line "<american_odds>" \
  --final-score "<score>" \
  --prop-result "<stat line>" \
  --prop-margin <float>
```

**Moneyline, spread or run line** (`bet_type` `ml`, `spread` or `rl`):
```bash
python3 ".agents/skills/bet-tracker/tracker.py" resolve <id> <outcome> \
  --closing-line "<american_odds>" \
  --final-score "<score>" \
  --game-margin <int> \
  --line-num <float>
```

- `--closing-line`: American odds for this exact bet at game start, from a sharp book (Pinnacle preferred, then DK/FanDuel consensus). E.g. `-110`, `+105`. Used to compute CLV automatically. This is the only place odds go.
- `--prop-result`: the stat line, e.g. `"3/9 from three"`, `"6 points"`, `"7 total runs"`.
- `--prop-margin`: actual stat minus the threshold, as a decimal. For example, needed Over 11.5 and got 6, so `-5.5`. For a total, it is total runs minus the line.
- `--game-margin`: **moneyline, spread and run line only.** The whole-number game margin, positive when our team won by X (won 6-3 → `3`, lost 90-121 → `-31`). `resolve` refuses it on a prop or total.
- `--line-num`: **moneyline, spread and run line:** the handicap, signed as the bet reads (`-1.5` for a -1.5 favourite, `+6.5` for a +6.5 underdog, `0` for a moneyline). **Prop or total:** leave it out, because it was set when the pick was logged. If you pass it, it must be the threshold written in the bet text (`11.5` for "Over 11.5 Points"). It is never the odds and never a margin. `resolve` refuses a value that disagrees with the bet text.
- Use `void` when a wager did not stand (for example, pitcher/player DNP). Voids are recorded with `0` units and excluded from win-rate/ROI calculations.

Then run `tracker.py stats` and show the output.

---

## Action: `stats` (default — no argument)

### Step 1: Auto-resolve open picks

**MLB first — always run the structured resolver before any web search:**
```bash
python3 ".agents/skills/bet-tracker/tracker.py" auto-resolve
```
This classifies each open MLB pick (moneyline, run line, game total, or player prop) and resolves it directly from the MLB Stats API — including **player props** (pitcher strikeouts, hits, total bases, RBI) from the boxscore. It sends a browser User-Agent and retries, so transient 403s self-heal. Anything it can't resolve confidently (player/stat/side unparseable, missing boxscore stat, game not final, API blocked) is **left open with a reason — never guessed**. Do NOT web-scrape box-score sites (ESPN, MLB.com, Baseball-Reference); they 403 from cloud IPs and the API is authoritative. See [docs/adr/0004-auto-resolve-bet-classification.md](../../../docs/adr/0004-auto-resolve-bet-classification.md).

**Then** run `tracker.py open` to get any still-open picks. For non-MLB picks (e.g. NBA props) or MLB picks `auto-resolve` left open where a verifiable result exists, web search:
- Team bets: `"[teams] final score [date]"`
- Player props: `"[player name] [stat] [date] [opponent]"`

Determine win/loss/push from the result. For each resolved pick, ALSO web-search for the closing line of the exact bet (e.g. "MLB closing line Cardinals -1.5 [date]" or "[player] [prop] closing line [date]"). Prefer Pinnacle; fall back to DK/FanDuel consensus. Then run the `resolve` command for the pick's bet type, exactly as in **Action: `result`** above:

- **Prop or total:** pass `--closing-line`, `--final-score`, `--prop-result` and `--prop-margin`. Do **not** pass `--game-margin`. Do **not** pass `--line-num`; the threshold is already on the pick.
- **Moneyline, spread or run line:** pass `--closing-line`, `--final-score`, `--game-margin` and `--line-num` (the signed handicap, `0` for a moneyline).

`resolve` exits with an error and writes nothing if a prop or total gets `--game-margin`, or gets a `--line-num` that disagrees with its bet text. Fix the command and run it again. Do not try to get around the check.

If the closing line cannot be found, omit `--closing-line` — the pick will resolve without CLV (better than blocking the whole resolve).

If a result can't be found (game postponed, future game), skip and leave open.

### Step 2: Run the dashboard

```bash
python3 ".agents/skills/bet-tracker/tracker.py" stats
```

Print the full output verbatim.

### Step 3: Daily Recap

Write a punchy 3-5 sentence summary of **newly resolved picks only** (skip this if nothing was resolved today). Tone: sharp bettor talking to a friend — confident, a little sarcastic on losses, genuinely excited on wins. Cover:
- Biggest winner and how dominant
- Worst beat (blowout or near-miss)
- Any pattern that showed up (e.g. "RLM 2-for-2 in MLB again")
- One concrete takeaway

Example:
> "Braves didn't just win — they made 9-0 look like a formality. D-Backs did exactly what a +146 dog should: won clean, covered by a run. The Hornets? Lost by 31 in a play-in. That wasn't a game, it was a crime scene. RLM is 2-for-2 in baseball and 0-for-1 in NBA play-ins — trust it on the diamond, be skeptical when elimination pressure enters the picture."

### Step 4: Auto-write to betting-intel.md

After every stats run where picks were resolved, append a session entry to `betting-intel.md` under **Session Log**. Do this automatically.

Format:
```
### [YYYY-MM-DD] — Bet Tracker Results

**Resolved**: X picks ([W]-[L]-[P])

**Observations**:
- [Specific pick] ([edge], [model]) — [outcome], margin [X]. [What this confirms or challenges]
- [Flag near-misses and blowouts]

**Pattern updates**:
- [Edge type trending up/down — note it. Promote to Active Intelligence at 3+ consistent results]
- [Score calibration flags]
```

Only write specific, actionable observations. If nothing notable: `[Date] — X picks resolved [W-L]. No notable updates.`

Also update the **Active Intelligence** section at the top of `betting-intel.md` when warranted (keep it under ~40 lines — promote durable rules, prune stale ones):
- Promote an edge-type rule at **3+ consistent results** (working template) or **3+ consistent failures** (pattern to avoid)
- Update the data-source notes when a feed starts/stops working
- Flag a score-calibration rule when scores and outcomes repeatedly mismatch

---

## Notes
- `tracker.py` handles all math and formatting — never compute ROI or units manually
- Minimum 20 settled picks per model for statistically meaningful comparisons
- The model with higher ROI after 50+ picks is the stronger methodology
