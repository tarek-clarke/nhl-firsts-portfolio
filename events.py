"""Ingest verified player game totals and compare cap-era event records."""

import logging
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date

from history import CAP_ERA_START, NHL, FINAL_STATES, DataError, days, final_games, nhl, read_player

LOG = logging.getLogger(__name__)
METRICS = (
    "assists", "penalty_minutes", "penalties", "fighting_majors", "hits",
    "blocked_shots", "saves", "shots", "giveaways", "takeaways",
)
BOX_FIELDS = {
    "assists": "assists", "penalty_minutes": "pim", "hits": "hits",
    "blocked_shots": "blockedShots", "shots": "sog", "giveaways": "giveaways",
    "takeaways": "takeaways",
}
LABELS = {
    "assists": "assists", "penalty_minutes": "penalty minutes", "penalties": "penalties taken",
    "fighting_majors": "fighting majors", "hits": "hits", "blocked_shots": "blocked shots",
    "saves": "saves", "shots": "shots on goal", "giveaways": "giveaways", "takeaways": "takeaways",
}
RECORD_MINIMUMS = {
    "assists": 3, "penalty_minutes": 12, "penalties": 4, "fighting_majors": 2,
    "hits": 8, "blocked_shots": 6, "saves": 40, "shots": 8, "takeaways": 5,
}
COMBINATIONS = (
    {"fighting_majors": 2, "penalty_minutes": 20},
    {"assists": 2, "fighting_majors": 1},
    {"assists": 3, "blocked_shots": 4},
    {"assists": 3, "hits": 5},
    {"assists": 3, "penalty_minutes": 10},
    {"hits": 8, "blocked_shots": 4},
)
TEAM_NAMES = dict(zip(
    "ANA BOS BUF CAR CBJ CGY CHI COL DAL DET EDM FLA LAK MIN MTL NJD NSH NYI NYR OTT PHI PIT SEA SJS STL TBL TOR UTA VAN VGK WPG WSH".split(),
    ("Anaheim", "Boston", "Buffalo", "Carolina", "Columbus", "Calgary", "Chicago", "Colorado",
     "Dallas", "Detroit", "Edmonton", "Florida", "Los Angeles", "Minnesota", "Montreal", "New Jersey",
     "Nashville", "the Islanders", "the Rangers", "Ottawa", "Philadelphia", "Pittsburgh", "Seattle",
     "San Jose", "St. Louis", "Tampa Bay", "Toronto", "Utah", "Vancouver", "Vegas", "Winnipeg", "Washington"),
    strict=True,
))
SCHEMA = """
CREATE TABLE IF NOT EXISTS event_coverage (game_date TEXT PRIMARY KEY, game_count INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS event_games (
    game_id INTEGER PRIMARY KEY, game_date TEXT NOT NULL,
    away_team TEXT NOT NULL, home_team TEXT NOT NULL, box_available INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS event_lines (
    game_id INTEGER NOT NULL REFERENCES event_games, team TEXT NOT NULL, opponent TEXT NOT NULL,
    player_id INTEGER NOT NULL, role TEXT NOT NULL,
    assists INTEGER, penalty_minutes INTEGER, penalties INTEGER, fighting_majors INTEGER,
    hits INTEGER, blocked_shots INTEGER, saves INTEGER, shots INTEGER, giveaways INTEGER, takeaways INTEGER,
    PRIMARY KEY (game_id, player_id)
);
CREATE INDEX IF NOT EXISTS event_games_date ON event_games(game_date);
"""


def prepare(db):
    db.executescript(SCHEMA)


def missing_event_dates(db, start, end):
    covered = {row[0] for row in db.execute(
        "SELECT game_date FROM event_coverage WHERE game_date BETWEEN ? AND ?", (str(start), str(end))
    )}
    return [day for day in days(start, end) if str(day) not in covered]


def count_value(value):
    return value if type(value) is int and value >= 0 else None


def final_payload(data, game):
    if (data["id"], data["gameDate"], data["gameType"]) != (game["id"], game["gameDate"], 2):
        raise DataError(f"NHL returned the wrong payload for game {game['id']}")
    if data["gameState"] not in FINAL_STATES:
        raise DataError(f"NHL data for game {game['id']} is not final")


def penalty_totals(plays):
    minutes, penalties, fighting = Counter(), Counter(), Counter()
    uncertain = set()
    for play in plays:
        if play.get("typeDescKey") != "penalty":
            continue
        detail = play.get("details") or {}
        player = detail.get("committedByPlayerId")
        if not player:
            continue  # A bench penalty is not a player penalty.
        duration = count_value(detail.get("duration"))
        if duration is None:
            uncertain.add(player)
            continue
        minutes[player] += duration
        penalties[player] += 1
        if duration == 5 and detail.get("descKey") == "fighting":
            fighting[player] += 1
        elif duration == 5 and not detail.get("descKey"):
            uncertain.add(player)
    return minutes, penalties, fighting, uncertain


def goalie_saves(player):
    saves = count_value(player.get("saves"))
    split = str(player.get("saveShotsAgainst", "")).split("/")
    if len(split) == 2 and all(value.isdecimal() for value in split):
        saved, faced = map(int, split)
        return saved if saved <= faced and saves in (None, saved) else None
    return saves


def read_event_game(game):
    game_id = game["id"]
    box = nhl(f"/gamecenter/{game_id}/boxscore")
    final_payload(box, game)
    away, home = (game[side]["abbrev"] for side in ("awayTeam", "homeTeam"))
    for side in ("awayTeam", "homeTeam"):
        if box[side].get("score") != game[side].get("score"):
            raise DataError(f"Final score disagreement in event game {game_id}")

    roster = box.get("playerByGameStats")
    game_row = (game_id, game["gameDate"], away, home, 0)
    if not roster or any(not roster.get(side, {}).get("forwards") or not roster.get(side, {}).get("goalies")
                         for side in ("awayTeam", "homeTeam")):
        return game_row, []

    play_by_play = nhl(f"/gamecenter/{game_id}/play-by-play")
    final_payload(play_by_play, game)
    plays = play_by_play.get("plays") or []
    minutes, penalties, fights, uncertain = penalty_totals(plays)
    rows = []
    for side, team, opponent in (("awayTeam", away, home), ("homeTeam", home, away)):
        for group in ("forwards", "defense", "goalies"):
            for player in roster[side].get(group, []):
                goalie = group == "goalies"
                if goalie and not (player.get("starter") or player.get("toi") not in (None, "00:00", "0:00")
                                   or goalie_saves(player)):
                    continue
                player_id = player["playerId"]
                values = {key: count_value(player.get(field)) for key, field in BOX_FIELDS.items()}
                values["saves"] = goalie_saves(player) if goalie else None
                known = (bool(plays) and not play_by_play.get("limitedScoring")
                         and player_id not in uncertain and values["penalty_minutes"] == minutes[player_id])
                values["penalties"] = penalties[player_id] if known else None
                values["fighting_majors"] = fights[player_id] if known else None
                rows.append((game_id, team, opponent, player_id, "goalie" if goalie else "skater",
                             *(values.get(key) for key in METRICS)))
    return (*game_row[:-1], 1), rows


def sync_event_date(db, day, workers=4):
    if db.execute("SELECT 1 FROM event_coverage WHERE game_date = ?", (str(day),)).fetchone():
        return
    coverage = db.execute("SELECT game_count FROM coverage WHERE game_date = ?", (str(day),)).fetchone()
    if coverage is None:
        raise DataError(f"No verified game coverage for {day}")
    games = final_games(day) if coverage[0] else []
    if games is None or len(games) != coverage[0]:
        raise DataError(f"Event schedule does not match verified game coverage for {day}")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(read_event_game, games))
    with db:
        db.executemany("INSERT INTO event_games VALUES (?,?,?,?,?)", (game for game, _ in results))
        db.executemany(
            "INSERT INTO event_lines VALUES (" + ",".join("?" for _ in range(5 + len(METRICS))) + ")",
            (row for _, lines in results for row in lines),
        )
        db.execute("INSERT INTO event_coverage VALUES (?,?)", (str(day), len(games)))


@dataclass(frozen=True)
class EventStat:
    fact: str
    game_id: int
    player_id: int
    start: date
    end: date
    metrics: dict
    scope: dict
    ties: int
    priority: int
    other_player_ids: tuple[int, ...] = ()

    @property
    def source(self):
        return f"{NHL}/gamecenter/{self.game_id}/boxscore"

    def evidence(self, boxscore_source=None):
        return {
            "start": str(self.start), "end": str(self.end), "game_id": self.game_id,
            "player_id": self.player_id, "other_player_ids": self.other_player_ids,
            "metrics": self.metrics, "scope": self.scope,
            "matching_player_games": self.ties or 1, "kind": "record" if self.ties else "first",
            "boxscore_source": boxscore_source or self.source,
            "nhl_source": f"{NHL}/gamecenter/{self.game_id}/play-by-play",
        }


def find_event_stats(db, start, end):
    if missing_event_dates(db, start, end):
        LOG.info("Event history is incomplete for %s through %s.", start, end)
        return []
    bounds = (str(start), str(end))
    candidates = db.execute("""
        SELECT l.*, p.name
        FROM event_lines l JOIN event_games g USING(game_id) LEFT JOIN players p USING(player_id)
        WHERE g.game_date = ? ORDER BY l.game_id, l.player_id
    """, (str(end),)).fetchall()
    records, firsts, missing = {}, {}, {}
    stats = {}
    era = "in the NHL salary-cap era" if start == CAP_ERA_START else f"since {start:%b} {start.day}, {start.year}"

    def unavailable(scope):
        if scope not in missing:
            clauses = ["game_date BETWEEN ? AND ?", "box_available = 0"]
            params = list(bounds)
            if scope:
                clauses.append("(home_team = ? OR away_team = ?)")
                params.extend([scope[0]] * 2)
            if len(scope) == 2:
                clauses.append("(home_team = ? OR away_team = ?)")
                params.extend([scope[1]] * 2)
            missing[scope] = db.execute("SELECT 1 FROM event_games WHERE "
                                        + " AND ".join(clauses) + " LIMIT 1", params).fetchone() is not None
        return missing[scope]

    def remember(line, metrics, scope, ties, priority, phrase):
        game_id = line["game_id"]
        if game_id in stats and stats[game_id].priority <= priority:
            return
        name = line["name"] or read_player(line["player_id"])[1]
        fact = f"{name} {phrase} {era}."
        if len(fact.encode("utf-8")) <= 280:
            stats[game_id] = EventStat(fact, game_id, line["player_id"], start, end, metrics,
                                       dict(zip(("team", "opponent"), scope)), ties, priority)

    for line in candidates:
        role = line["role"]
        team, opponent = line["team"], line["opponent"]
        for metric, minimum in RECORD_MINIMUMS.items():
            if (metric == "saves") != (role == "goalie") or (line[metric] or 0) < minimum:
                continue
            for scope in ((), (team,), (team, opponent)):
                if unavailable(scope):
                    continue
                key = role, metric, scope
                if key not in records:
                    clauses = ["g.game_date BETWEEN ? AND ?", "l.role = ?"]
                    for column in ("team", "opponent")[:len(scope)]:
                        clauses.append(f"l.{column} = ?")
                    for _ in scope:
                        clauses.append("(g.home_team = ? OR g.away_team = ?)")
                    where = " AND ".join(clauses)
                    domain = (" FROM event_lines l JOIN event_games g USING(game_id) WHERE " + where)
                    params = (*bounds, role, *scope, *(club for value in scope for club in (value, value)))
                    counts = db.execute(
                        f"SELECT l.{metric}, COUNT(*)" + domain
                        + f" GROUP BY l.{metric} ORDER BY l.{metric} DESC", params
                    ).fetchall()
                    maximum, ties = counts[0]
                    unknown = counts[-1][0] is None
                    records[key] = (maximum, unknown, ties)
                maximum, unknown, ties = records[key]
                if unknown or line[metric] != maximum:
                    continue
                qualifier = f" by a {role} for {TEAM_NAMES.get(team, team)}" if scope else ""
                if len(scope) == 2:
                    qualifier += f" against {TEAM_NAMES.get(opponent, opponent)}"
                verb = "tied" if ties > 1 else "set"
                phrase = f"{verb} the single-game regular-season record for {LABELS[metric]}{qualifier} with {maximum}"
                remember(line, {metric: maximum}, scope, ties, len(scope) * 2 + (ties > 1), phrase)
                break

        if role != "skater":
            continue
        for requirements in COMBINATIONS:
            if any((line[key] or 0) < value for key, value in requirements.items()):
                continue
            scope = (team, opponent)
            if unavailable(scope):
                continue
            key = scope, tuple(requirements.items())
            if key not in firsts:
                clauses = [f"(l.{metric} >= ? OR l.{metric} IS NULL)" for metric in requirements]
                firsts[key] = db.execute("""
                    SELECT l.game_id, l.player_id FROM event_lines l JOIN event_games g USING(game_id)
                    WHERE g.game_date BETWEEN ? AND ? AND l.role = 'skater' AND l.team = ? AND l.opponent = ?
                    AND ((g.home_team = ? AND g.away_team = ?) OR (g.away_team = ? AND g.home_team = ?))
                    AND """ + " AND ".join(clauses) + " LIMIT 2", (*bounds, *scope, *scope, *scope, *requirements.values())
                ).fetchall()
            rows = firsts[key]
            if len(rows) != 1 or tuple(rows[0]) != (line["game_id"], line["player_id"]):
                continue
            totals = " and ".join(f"{value}+ {LABELS[metric]}" for metric, value in requirements.items())
            phrase = (f"became the first skater for {TEAM_NAMES.get(team, team)} with {totals} "
                      f"in a regular-season game against {TEAM_NAMES.get(opponent, opponent)}")
            remember(line, requirements, scope, 0, 3, phrase)

    assist_pairs = {}
    for line in candidates:
        if line["role"] == "skater" and (line["assists"] or 0) >= 3:
            assist_pairs.setdefault((line["game_id"], line["team"], line["opponent"]), []).append(line)
    for (game_id, team, opponent), lines in assist_pairs.items():
        if len(lines) < 2 or (game_id in stats and stats[game_id].priority <= 3) or unavailable((team, opponent)):
            continue
        possible_games = db.execute("""
            SELECT l.game_id FROM event_lines l JOIN event_games g USING(game_id)
            WHERE g.game_date BETWEEN ? AND ? AND l.role = 'skater' AND l.team = ? AND l.opponent = ?
            AND ((g.home_team = ? AND g.away_team = ?) OR (g.away_team = ? AND g.home_team = ?))
            AND (l.assists >= 3 OR l.assists IS NULL)
            GROUP BY l.game_id HAVING COUNT(*) >= 2 LIMIT 2
        """, (*bounds, team, opponent, team, opponent, team, opponent)).fetchall()
        if [row[0] for row in possible_games] != [game_id]:
            continue
        first, second = lines[:2]
        names = [line["name"] or read_player(line["player_id"])[1] for line in (first, second)]
        fact = (f"{names[0]} and {names[1]} each had at least three assists, "
                f"the first time {TEAM_NAMES.get(team, team)} had two players with 3+ assists in a regular-season game "
                f"against {TEAM_NAMES.get(opponent, opponent)} {era}.")
        if len(fact.encode("utf-8")) <= 280:
            stats[game_id] = EventStat(fact, game_id, first["player_id"], start, end,
                                       {"assists": 3}, {"team": team, "opponent": opponent}, 0, 3, (second["player_id"],))

    LOG.info("Reviewed %s player event lines for %s. Found records or firsts in %s games.",
             len(candidates), end, len(stats))
    return sorted(stats.values(), key=lambda stat: (stat.priority, stat.game_id))


def verify_event_stat(stat):
    game = next((game for game in final_games(stat.end) or [] if game["id"] == stat.game_id), None)
    if game is None:
        raise DataError(f"Final scoreboard no longer contains game {stat.game_id}")
    _, lines = read_event_game(game)
    players = {row[3]: row[5:] for row in lines}
    for player_id in (stat.player_id, *stat.other_player_ids):
        if player_id not in players:
            raise DataError(f"NHL event refresh does not list player {player_id}")
        actual = dict(zip(METRICS, players[player_id], strict=True))
        for key, expected in stat.metrics.items():
            value = actual[key]
            if value is None or (value != expected if stat.ties else value < expected):
                raise DataError(f"NHL event refresh disagrees with {key} for player {player_id}")
    return stat.source
