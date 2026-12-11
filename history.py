"""Ingest NHL results and verify how often a goal with matching attributes occurred."""

import csv
import json
import logging
import re
import sqlite3
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

NHL = "https://api-web.nhle.com/v1"
CAP_ERA_START = date(2005, 10, 5)
FINAL_STATES = {"OFF", "FINAL"}
SKIPPED_SCHEDULE_STATES = {"PPD", "CNCL"}
DAY = timedelta(days=1)
LOG = logging.getLogger(__name__)

DELIVERIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries (
    game_date TEXT NOT NULL,
    target TEXT NOT NULL,
    game_id INTEGER NOT NULL DEFAULT 0,
    run_token TEXT NOT NULL,
    text TEXT NOT NULL,
    evidence TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'reserved'
        CHECK (status IN ('reserved', 'sending', 'published', 'uncertain')),
    remote_id TEXT,
    reserved_at TEXT,
    PRIMARY KEY (game_date, target, game_id)
);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS coverage (
    game_date TEXT PRIMARY KEY,
    game_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS players (
    player_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    shoots TEXT,
    draft_round INTEGER,
    birth_country TEXT
);
CREATE TABLE IF NOT EXISTS goals (
    game_id INTEGER NOT NULL,
    event_id INTEGER NOT NULL,
    game_date TEXT NOT NULL,
    player_id INTEGER NOT NULL REFERENCES players,
    weekday INTEGER NOT NULL,
    home_team TEXT NOT NULL,
    opponent TEXT NOT NULL,
    period INTEGER NOT NULL,
    goal_type TEXT,
    shot_type TEXT,
    seconds_left INTEGER,
    PRIMARY KEY (game_id, event_id)
);
CREATE INDEX IF NOT EXISTS goals_date ON goals(game_date);
CREATE TABLE IF NOT EXISTS promotions (
    game_date TEXT NOT NULL,
    home_team TEXT NOT NULL,
    player_id INTEGER NOT NULL,
    source_url TEXT NOT NULL,
    PRIMARY KEY (game_date, home_team, player_id)
);
""" + DELIVERIES_SCHEMA


class DataError(ValueError):
    """An upstream response cannot establish the requested facts."""


def request_json(url, *, payload=None, headers=None, attempts=1):
    request = Request(
        url,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "NHLStatBot/1.0",
            **(headers or {}),
        },
    )
    for attempt in range(attempts):
        try:
            with urlopen(request, timeout=25) as response:
                return json.load(response)
        except (HTTPError, URLError, TimeoutError, ConnectionError) as error:
            code = getattr(error, "code", None)
            if attempt + 1 == attempts or (code and code not in {429, 500, 502, 503, 504}):
                service = urlsplit(url).hostname
                raise DataError(f"{service}: HTTP {code}" if code else
                                f"{service}: {type(error).__name__}") from None
            time.sleep(2 ** attempt)
        except (UnicodeError, json.JSONDecodeError):
            raise DataError(f"{urlsplit(url).hostname} returned invalid JSON") from None


def nhl(path):
    return request_json(NHL + path, attempts=3)


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)
    if "game_id" not in {row["name"] for row in db.execute("PRAGMA table_info(deliveries)")}:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if "game_id" in {row["name"] for row in db.execute("PRAGMA table_info(deliveries)")}:
                return db
            db.execute("ALTER TABLE deliveries RENAME TO legacy_deliveries")
            db.execute(DELIVERIES_SCHEMA)
            db.execute("""
                INSERT INTO deliveries (game_date, target, game_id, run_token, text, evidence, status, remote_id)
                SELECT game_date, target,
                       CASE WHEN json_valid(evidence) THEN
                           COALESCE(json_extract(evidence, '$.game_id'), json_extract(evidence, '$.stats[0].game_id'), 0)
                       ELSE 0 END,
                       run_token, text, evidence, status, remote_id
                FROM legacy_deliveries
            """)
            db.execute("DROP TABLE legacy_deliveries")
    return db


def days(start, end):
    return (start + timedelta(days=offset) for offset in range((end - start).days + 1))


def missing_dates(db, start, end):
    covered = {row[0] for row in db.execute(
        "SELECT game_date FROM coverage WHERE game_date BETWEEN ? AND ?", (str(start), str(end))
    )}
    return [day for day in days(start, end) if str(day) not in covered]


def goal_key(player_id, team, period, clock, scores):
    return player_id, team, period["number"], period["periodType"], clock, *scores


def read_goals(game, day):
    game_id = game["id"]
    play_by_play = nhl(f"/gamecenter/{game_id}/play-by-play")
    if (play_by_play["id"], play_by_play["gameDate"], play_by_play["gameType"]) != (
        game_id, str(day), 2
    ) or play_by_play["gameState"] not in FINAL_STATES or play_by_play.get("limitedScoring"):
        raise DataError(f"Game {game_id} lacks a complete final play-by-play")

    away, home = game["awayTeam"], game["homeTeam"]
    expected = {team["id"]: team["score"] for team in (away, home)}
    outcome = game.get("gameOutcome") or play_by_play.get("gameOutcome") or {}
    last_period = outcome.get("lastPeriodType", game.get("periodDescriptor", {}).get("periodType"))
    if last_period == "SO":
        winner = max(expected, key=expected.get)
        expected[winner] -= 1  # The winning shootout adds one to the final score.

    if not play_by_play["plays"]:
        raise DataError(f"Game {game_id} has an empty play-by-play")
    # The dated scoreboard carries explicit goal modifiers even for early games
    # whose play-by-play does not have situation codes.
    summaries = {}
    for goal in game.get("goals") or []:
        period = goal.get("periodDescriptor") or {}
        if "number" not in period or "periodType" not in period:
            continue
        if not all(goal.get(field) is not None for field in (
            "playerId", "teamAbbrev", "timeInPeriod", "awayScore", "homeScore"
        )):
            continue
        key = goal_key(goal["playerId"], goal["teamAbbrev"], period,
                       goal["timeInPeriod"], (goal.get("awayScore"), goal.get("homeScore")))
        summaries[key] = None if key in summaries else goal.get("goalModifier")

    goals, counts, seen = [], Counter(), set()
    for play in play_by_play["plays"]:
        if play["typeDescKey"] != "goal":
            continue
        period = play["periodDescriptor"]
        if period["periodType"] == "SO":
            continue
        event_id, detail = play["eventId"], play["details"]
        team_id, player_id = detail["eventOwnerTeamId"], detail["scoringPlayerId"]
        if event_id in seen or team_id not in expected or not player_id:
            raise DataError(f"Game {game_id} has an invalid goal event")
        seen.add(event_id)
        counts[team_id] += 1
        is_home = team_id == home["id"]
        code = play.get("situationCode")
        goal_type = "overtime" if period["periodType"] == "OT" else None
        if period["periodType"] == "REG":
            key = goal_key(player_id, (home if is_home else away)["abbrev"], period,
                           play.get("timeInPeriod"), (detail.get("awayScore"), detail.get("homeScore")))
            modifier = summaries.get(key)
            if isinstance(code, str) and re.fullmatch(r"[01]\d\d[01]", code):
                goal_type = "empty-net" if code[0 if is_home else 3] == "0" else "regulation"
            elif modifier == "empty-net" and not detail.get("goalieInNetId"):
                goal_type = "empty-net"
            elif modifier == "none" and detail.get("goalieInNetId"):
                goal_type = "regulation"
        clock = play.get("timeRemaining", "")
        seconds_left = None
        if re.fullmatch(r"\d{2}:[0-5]\d", clock or ""):
            minutes, seconds = map(int, clock.split(":"))
            seconds_left = minutes * 60 + seconds
        goals.append((game_id, event_id, str(day), player_id, day.weekday(),
                      home["abbrev"], (away if is_home else home)["abbrev"],
                      period["number"], goal_type, detail.get("shotType"), seconds_left))

    if any(counts[team_id] != score for team_id, score in expected.items()):
        raise DataError(f"Game {game_id} goal events do not reconcile with the final score")
    return goals


def read_player(player_id):
    profile = nhl(f"/player/{player_id}/landing")
    if profile["playerId"] != player_id:
        raise DataError(f"Expected NHL player {player_id}")
    name = f'{profile["firstName"]["default"]} {profile["lastName"]["default"]}'.strip()
    if not name or any(not char.isprintable() for char in name):
        raise DataError(f"NHL player {player_id} has an invalid name")
    shoots = profile.get("shootsCatches")
    draft_round = (profile.get("draftDetails") or {}).get("round")
    return (player_id, name, shoots if shoots in {"L", "R"} else None,
            draft_round if isinstance(draft_round, int) and draft_round > 0 else None,
            profile.get("birthCountry") or None)


def final_games(day):
    """Return the completed regular-season slate, or None while a game is pending."""
    scoreboard = nhl(f"/score/{day}")
    if scoreboard["currentDate"] != str(day) or not isinstance(scoreboard["games"], list):
        raise DataError(f"NHL scoreboard did not confirm coverage for {day}")
    games = [game for game in scoreboard["games"] if game["gameType"] == 2
             and game.get("gameScheduleState") not in SKIPPED_SCHEDULE_STATES]
    if any(game["gameDate"] != str(day) for game in games):
        raise DataError(f"NHL scoreboard listed games from another date for {day}")
    if len({game["id"] for game in games}) != len(games):
        raise DataError(f"Duplicate games on the NHL scoreboard for {day}")
    if any(game["gameState"] not in FINAL_STATES for game in games):
        return None
    return games


def sync_date(db, day, workers, *, require_games=False):
    games = final_games(day)
    if games is None or (require_games and not games):
        raise DataError(f"The NHL has not confirmed a completed regular-season slate for {day}")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        goals = [goal for game_goals in pool.map(lambda game: read_goals(game, day), games)
                 for goal in game_goals]
        known = {row[0] for row in db.execute("SELECT player_id FROM players")}
        players = list(pool.map(read_player, sorted({goal[3] for goal in goals} - known)))
    with db:
        db.executemany("INSERT INTO players VALUES (?, ?, ?, ?, ?)", players)
        db.execute("DELETE FROM goals WHERE game_date = ?", (str(day),))
        db.executemany("INSERT INTO goals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", goals)
        db.execute("INSERT OR REPLACE INTO coverage VALUES (?, ?)", (str(day), len(games)))
    return len(games)


def sync(db, start, end, max_days, workers, *, require_end_games=False):
    pending = missing_dates(db, start, end)
    games = 0
    try:
        for day in pending[:max_days]:
            try:
                games += sync_date(db, day, workers, require_games=require_end_games and day == end)
            except DataError as error:
                raise DataError(f"Backfill stopped at {day}: {error}") from None
    finally:
        remaining = len(missing_dates(db, start, end))
        LOG.info("Coverage %s through %s: %s dates still missing, %s games added this run.",
                 start, end, remaining, games)


def load_promotions(db, path):
    """Replace the promotion catalog with source-backed entries for player bobblehead nights."""
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = ["game_date", "home_team", "player_id", "source_url"]
        if reader.fieldnames != fields:
            raise DataError(f"{path} requires columns {', '.join(fields)}")
        rows = []
        for row in reader:
            day, team, player_id, source = (row[key] for key in fields)
            if (None in row or not all((day, team, player_id, source)) or
                    date.fromisoformat(day).isoformat() != day or
                    not re.fullmatch(r"[A-Z]{3}", team) or int(player_id) <= 0 or
                    urlsplit(source).scheme != "https" or not urlsplit(source).hostname):
                raise DataError(f"{path}, line {reader.line_num}: invalid promotion entry")
            rows.append((day, team, int(player_id), source))
    with db:
        db.execute("DELETE FROM promotions")
        db.executemany("INSERT INTO promotions VALUES (?, ?, ?, ?)", rows)


WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
COUNTRIES = {
    "CAN": "Canada", "USA": "the US", "SWE": "Sweden", "FIN": "Finland", "CZE": "Czechia",
    "SVK": "Slovakia", "RUS": "Russia", "DEU": "Germany", "CHE": "Switzerland",
    "LVA": "Latvia", "DNK": "Denmark", "NOR": "Norway", "AUT": "Austria",
    "FRA": "France", "SVN": "Slovenia", "BLR": "Belarus", "AUS": "Australia",
}
SHOTS = {
    "backhand": "backhand", "slap": "slap-shot", "snap": "snap-shot",
    "wrist": "wrist-shot", "tip-in": "tip-in", "deflected": "deflected", "poke": "poke-shot",
}
# Both queries use the same join so the selected goal and comparison pool share a definition.
GOAL_FACTS = """
    FROM goals AS g JOIN players AS p USING(player_id)
    LEFT JOIN promotions AS promo ON promo.game_date = g.game_date
        AND promo.home_team = g.home_team AND promo.player_id = g.player_id
"""
FILTERS = {
    "weekday": "g.weekday = ?",
    "goal_type": "(g.goal_type = ? OR g.goal_type IS NULL)",
    "opponent": "g.opponent = ?",
    "period": "g.period = ?",
    "shot_type": "(g.shot_type = ? OR g.shot_type IS NULL OR g.shot_type IN ('', 'unknown'))",
    "last_30": "(g.seconds_left <= ? OR g.seconds_left IS NULL)",
    "shoots": "(p.shoots = ? OR p.shoots IS NULL)",
    "draft_round": "(p.draft_round = ? OR p.draft_round IS NULL)",
    "birth_country": "(p.birth_country = ? OR p.birth_country IS NULL)",
    "promo": "(promo.source_url IS NOT NULL) = ?",
}
# Templates prioritize hockey-specific combinations and keep the name out of the filters.
STACKS = [
    ("promo", "goal_type", "weekday"),
    ("goal_type", "shot_type", "weekday", "opponent"),
    ("goal_type", "shot_type", "weekday", "draft_round"),
    ("goal_type", "shot_type", "weekday", "birth_country"),
    ("goal_type", "weekday", "opponent", "shoots"),
    ("period", "last_30", "shot_type", "weekday", "draft_round"),
    ("period", "last_30", "shot_type", "weekday", "birth_country"),
    ("period", "last_30", "shot_type", "weekday", "opponent"),
    ("goal_type", "shot_type", "weekday", "opponent", "draft_round"),
    ("goal_type", "shot_type", "weekday", "opponent", "birth_country"),
    ("period", "weekday", "opponent", "birth_country"),
]


@dataclass(frozen=True)
class Stat:
    fact: str
    game_id: int
    event_id: int
    start: date
    end: date
    filters: dict
    promo_source: str | None

    def evidence(self, boxscore_source=None):
        return {
            "start": str(self.start), "end": str(self.end), "game_id": self.game_id,
            "event_id": self.event_id, "filters": self.filters, "goal_count": 1,
            "scope": ("tracked_promotions" if self.promo_source else
                      "cap_era" if self.start == CAP_ERA_START else "custom_date_range"),
            "nhl_source": f"{NHL}/gamecenter/{self.game_id}/play-by-play",
            "scoreboard_source": f"{NHL}/score/{self.end}",
            "boxscore_source": boxscore_source,
            "promotion_source": self.promo_source,
        }


def verify_boxscore(db, stat):
    path = f"/gamecenter/{stat.game_id}/boxscore"
    boxscore = nhl(path)
    if (boxscore["id"], boxscore["gameDate"], boxscore["gameType"]) != (
        stat.game_id, str(stat.end), 2
    ) or boxscore["gameState"] not in FINAL_STATES:
        raise DataError(f"Box score for game {stat.game_id} is unavailable or not final")
    scorer_id = db.execute("SELECT player_id FROM goals WHERE game_id = ? AND event_id = ?",
                           (stat.game_id, stat.event_id)).fetchone()[0]
    expected = db.execute("SELECT COUNT(*) FROM goals WHERE game_id = ? AND player_id = ?",
                          (stat.game_id, scorer_id)).fetchone()[0]
    for team in boxscore["playerByGameStats"].values():
        for group in ("forwards", "defense", "goalies"):
            for player in team[group]:
                if player["playerId"] != scorer_id:
                    continue
                # The NHL goalie box score shows goaltending stats and omits scoring totals.
                if group == "goalies" or player["goals"] == expected:
                    return NHL + path
                raise DataError(f"Box score disagrees with play-by-play for player {scorer_id}")
    raise DataError(f"Box score does not list scorer {scorer_id}")


def describe(goal, filters, start):
    threshold = f"{start:%b} {start.day}, {start.year}"
    shot = SHOTS.get(filters.get("shot_type"))
    kind = filters.get("goal_type")
    if kind == "empty-net":
        kind = "regulation empty-net"
    description = " ".join(item for item in (kind, shot, "goal") if item)
    qualifiers = []
    if "period" in filters:
        period = {1: "first", 2: "second", 3: "third"}[filters["period"]]
        if "last_30" in filters:
            qualifiers.append(f"in the last 30 seconds of the {period} period")
        else:
            qualifiers.append(f"in the {period} period")
    qualifiers.append(f"on a {WEEKDAYS[goal['weekday']]}")
    if "opponent" in filters:
        qualifiers.append(f"against {goal['opponent']}")
    if "draft_round" in filters:
        qualifiers.append(f"by a Round {filters['draft_round']} pick")
    if "birth_country" in filters:
        qualifiers.append(f"by a player born in {COUNTRIES[filters['birth_country']]}")
    if "shoots" in filters:
        qualifiers.append(f"by a player NHL lists as {filters['shoots']} for shoots/catches")
    if "promo" in filters:
        qualifiers.append("by the player on his own bobblehead night")
        scope = f"among tracked NHL regular-season promotions since {threshold}"
    elif start == CAP_ERA_START:
        scope = "in NHL regular-season play in the salary-cap era"
    else:
        scope = f"in NHL regular-season play since {threshold}"
    return f"{goal['name']} scored the first {description} {' '.join(qualifiers)} {scope}."


def find_stats(db, start, end):
    """Return each game's highest-priority verified first in publishing order."""
    if missing_dates(db, start, end):
        LOG.info("Historical coverage is incomplete. Skipping stat selection.")
        return []
    goals = db.execute(
        "SELECT g.*, p.name, p.shoots, p.draft_round, p.birth_country, promo.source_url "
        + GOAL_FACTS + " WHERE g.game_date = ? ORDER BY g.game_id, g.event_id", (str(end),)
    ).fetchall()
    results = {}
    for stack in STACKS:
        for goal in goals:
            if goal["game_id"] in results:
                continue
            if "goal_type" in stack and goal["goal_type"] not in {"empty-net", "overtime"}:
                continue
            if "shot_type" in stack and goal["shot_type"] not in SHOTS:
                continue
            if "birth_country" in stack and goal["birth_country"] not in COUNTRIES:
                continue
            if "period" in stack and goal["period"] not in {1, 2, 3}:
                continue
            if "last_30" in stack and (goal["seconds_left"] is None or goal["seconds_left"] > 30):
                continue
            features = dict(goal) | {"last_30": 30, "promo": 1 if goal["source_url"] else None}
            filters = {field: features[field] for field in stack}
            if None in filters.values():
                continue
            where = " AND ".join(FILTERS[field] for field in filters)
            other_match = db.execute(
                "SELECT 1 " + GOAL_FACTS + " WHERE g.game_date BETWEEN ? AND ? "
                "AND NOT (g.game_id = ? AND g.event_id = ?) AND " + where + " LIMIT 1",
                (str(start), str(end), goal["game_id"], goal["event_id"], *filters.values()),
            ).fetchone()
            # Another possible match on the same date also blocks a first: game clocks
            # cannot establish the order of goals scored in separate simultaneous games.
            if other_match is None:
                fact = describe(goal, filters, start)
                if len(fact.encode("utf-8")) <= 280:
                    results[goal["game_id"]] = Stat(
                        fact, goal["game_id"], goal["event_id"], start, end, filters,
                        goal["source_url"] if "promo" in filters else None,
                    )
    game_count = db.execute("SELECT game_count FROM coverage WHERE game_date = ?", (str(end),)).fetchone()[0]
    LOG.info("Reviewed %s goals across %s games for %s. Verified firsts in %s games.",
             len(goals), game_count, end, len(results))
    return list(results.values())


def find_stat(db, start, end):
    return next(iter(find_stats(db, start, end)), None)
