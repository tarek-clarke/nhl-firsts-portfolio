# NHL Firsts

NHL Firsts finds unusual, verifiable records in NHL games. It checks each stat against regular-season play since the league introduced the salary cap in 2005–06, then publishes the strongest results to [@nhlfirsts.bsky.social](https://bsky.app/profile/nhlfirsts.bsky.social).

The first full backfill covered **25,811 games, 148,686 goals, and 984,490 player-game stat lines** from October 5, 2005 through December 10, 2026. The game count for every season in that window matched the sum of games played in the official NHL standings. [NHL standings feed](https://api-web.nhle.com/v1/standings/2026-12-10)

## Examples

- Shane Pinto scored the first Thursday empty-net goal against Vegas recorded as a poke shot in regular-season play. [Published post](https://bsky.app/profile/nhlfirsts.bsky.social/post/3n4fquzpu2v2p) · [NHL play-by-play](https://www.nhl.com/gamecenter/vgk-vs-ott/2026/12/10/2026020501/playbyplay)
- Mark Kastelic’s 24 penalty minutes and two fighting majors were both cap-era single-game highs for a Bruins skater against Tampa Bay in the regular season. [Published post](https://bsky.app/profile/nhlfirsts.bsky.social/post/3n4fsu6jcuo2e) · [NHL play-by-play](https://api-web.nhle.com/v1/gamecenter/2026020502/play-by-play)

## Methodology

1. **Build the game history.** Ingest NHL scoreboards, play-by-play, and box scores into SQLite. Reconcile goal events to the final score, exclude shootout attempts, and record coverage for each completed regular-season date, including days with zero games.
2. **Start from what happened.** Look for unusual clock, venue, shot, birthplace, and player-game combinations in real events. In the live feed, Gemini can suggest comparisons and rank candidates once per completed slate. Each proposal is expressed as a fixed set of supported fields that the bot can query.
3. **Test the claim against history.** Compare the event with the relevant NHL regular-season history through its game date. For a first, an earlier match or an unknown value that could conceal one blocks the claim. Timing records require a unique best mark. For single-game totals, the bot labels ties and identifies the league, team, or matchup being compared.
4. **Rank for the feed.** Give more weight to clear records and surprising hockey events. A small birthplace sample can add interest to a memorable goal. Extra qualifiers, ties, and repeated subjects can lower a score. The live feed uses a cutoff of 76 for completed slates and 84 for early or live checks.
5. **Verify and publish.** Recheck the selected stat against the relevant NHL source. The workflow records the evidence and reserves the delivery before it posts the verified sentence to Bluesky. The live feed allows up to four posts per slate, with at least 20 minutes between posting attempts.

### Example review

A local scan of **220 games from November 19 through December 18, 2026** tested goal combinations and existing timing and player-game rules. Five candidates were rechecked against NHL feeds. On December 1, Stian Solberg tied the game with four seconds left. His snap shot was the first by a Norwegian-born player in the final 15 seconds of the third period in salary-cap-era regular-season play. It scored 74 in the review. The scan used no Gemini calls and published no posts. [NHL play-by-play](https://api-web.nhle.com/v1/gamecenter/2026020443/play-by-play)

The code in this repository demonstrates the ingestion, historical comparison, source verification, and delivery logic. The separately operated feed also uses the Gemini discovery and editorial scoring described above.

## Run locally

Use Python 3.12 or newer. The tests, NHL importer, and plain-text previews use the standard library.

```sh
python3 -m unittest discover -s tests
```

For a small, date-qualified preview, collect a week of NHL results and check its last slate:

```sh
python3 bot.py sync --start 2026-12-04 --end 2026-12-10 --max-days 7
python3 bot.py draft --start 2026-12-04 --end 2026-12-10 --all --check-boxscore
```

To inspect assists, penalties, and other player-game totals in the same comparison window, collect event data for each completed date:

```sh
for day in 04 05 06 07 08 09 10; do
  python3 bot.py sync-events --end "2026-12-$day"
done
python3 bot.py draft --start 2026-12-04 --end 2026-12-10 --all --check-boxscore
```

The deployment [workflow and state-save script](examples/github-actions/) are included as examples. The live feed runs separately.

## Project layout

| File | Responsibility |
| --- | --- |
| [history.py](history.py) | NHL goal ingestion, historical coverage, and goal-first queries |
| [events.py](events.py) | Box-score and penalty ingestion, event firsts, and single-game record comparisons |
| [bot.py](bot.py) | Command-line entry point, publication pacing, and delivery |
| [tests/](tests/) | Regression tests for historical gaps, ties, scheduling, and duplicate prevention |

The comparison window is NHL regular-season play. Some older events have missing fields. The bot keeps those values unknown and suppresses claims they could affect. Promotional-night claims use a separately sourced catalog and state the narrower scope in the post.
