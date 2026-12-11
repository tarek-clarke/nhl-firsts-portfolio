# NHL Firsts

NHL Firsts finds unusual, verifiable records in NHL games. It checks each stat against regular-season play since the league introduced the salary cap in 2005–06, then publishes the strongest results to [@nhlfirsts.bsky.social](https://bsky.app/profile/nhlfirsts.bsky.social).

The first full backfill covered **25,811 games, 148,686 goals, and 984,490 player-game stat lines** from October 5, 2005 through December 10, 2026. The game count for every season in that window matched the sum of games played in the official NHL standings. [NHL standings feed](https://api-web.nhle.com/v1/standings/2026-12-10)

## Examples

- Shane Pinto scored the first Thursday empty-net goal against Vegas recorded as a poke shot in regular-season play. [Published post](https://bsky.app/profile/nhlfirsts.bsky.social/post/3n4fquzpu2v2p) · [NHL play-by-play](https://www.nhl.com/gamecenter/vgk-vs-ott/2026/12/10/2026020501/playbyplay)
- Mark Kastelic’s 24 penalty minutes and two fighting majors were both cap-era single-game highs for a Bruins skater against Tampa Bay in the regular season. [Published post](https://bsky.app/profile/nhlfirsts.bsky.social/post/3n4fsu6jcuo2e) · [NHL play-by-play](https://api-web.nhle.com/v1/gamecenter/2026020502/play-by-play)

## How it works

```mermaid
flowchart LR
    A["NHL scoreboard, play-by-play, box scores"] --> B["Reconcile goals and record slate coverage"]
    B --> C["SQLite cap-era history"]
    C --> D["Compare tonight’s events with earlier games"]
    D --> E["Verify the selected stat against NHL data"]
    E --> F["Reserve the delivery and publish to Bluesky"]
```

- **Coverage.** Each completed regular-season slate gets a coverage entry, including days with zero games. The importer reconciles play-by-play goals against the final score and excludes shootout attempts.
- **Firsts.** SQLite checks the proposed event against the full comparison window. A missing value that could conceal an earlier match blocks the claim.
- **Records.** The bot checks single-game totals for assists, penalties, hits, blocked shots, saves, and other tracked events. It distinguishes new records from ties and names the relevant league, team, or matchup scope.
- **Delivery.** GitHub Actions waits for the slate to finish. SQLite reservations record what was attempted and prevent duplicate posts, including after an ambiguous network failure. The live bot uses at least 20 minutes between posting attempts and at most one post per game per account.
- **Copy.** The verified sentence is the only text eligible for publication. Gemini can return that sentence, and the bot validates it before publishing.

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
