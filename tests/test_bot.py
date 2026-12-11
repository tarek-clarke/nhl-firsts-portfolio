import json
import os
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import Mock, patch

import bot
import history


class VerificationTests(unittest.TestCase):
    def setUp(self):
        self.db = history.connect(":memory:")
        self.addCleanup(self.db.close)
        self.start = date(2026, 12, 3)
        self.end = date(2026, 12, 10)
        self.db.executemany("INSERT INTO coverage VALUES (?, 1)",
                            ((str(day),) for day in history.days(self.start, self.end)))
        self.db.executemany("INSERT INTO players VALUES (?, ?, 'L', ?, 'CAN')",
                            [(1, "Featured Player", 1), (2, "Previous Player", None)])
        self.stack = patch.object(history, "STACKS", [("goal_type", "shot_type", "weekday", "draft_round")])
        self.stack.start()
        self.addCleanup(self.stack.stop)
        self.add_goal(10, self.end, 1)
        self.db.commit()

    def add_goal(self, game_id, day, player_id, event_id=1):
        self.db.execute("INSERT INTO goals VALUES (?, ?, ?, ?, ?, 'TOR', 'BUF', 3, 'empty-net', 'backhand', 15)",
                        (game_id, event_id, str(day), player_id, day.weekday()))

    def test_unique_goal_and_missing_day(self):
        stat = history.find_stat(self.db, self.start, self.end)
        self.assertIsNotNone(stat)
        self.assertEqual(stat.evidence()["goal_count"], 1)
        self.assertIn("scored the first", stat.fact)
        self.assertIn("since Dec 3, 2026", stat.fact)
        self.db.execute("DELETE FROM coverage WHERE game_date = '2026-12-04'")
        self.assertIsNone(history.find_stat(self.db, self.start, self.end))

    def test_other_player_and_unknown_attributes_can_block_a_claim(self):
        self.add_goal(9, self.start, 2)
        self.assertIsNone(history.find_stat(self.db, self.start, self.end))
        self.db.execute("UPDATE players SET draft_round = 2 WHERE player_id = 2")
        self.assertIsNotNone(history.find_stat(self.db, self.start, self.end))
        self.db.execute("UPDATE players SET draft_round = 1 WHERE player_id = 2")
        self.assertIsNone(history.find_stat(self.db, self.start, self.end))

    def test_same_date_candidate_blocks_first(self):
        self.db.execute("UPDATE players SET draft_round = 1 WHERE player_id = 2")
        self.add_goal(11, self.end, 2)
        self.assertIsNone(history.find_stat(self.db, self.start, self.end))

    def test_slate_review_returns_one_first_per_qualifying_game(self):
        self.db.execute("UPDATE players SET draft_round = 2 WHERE player_id = 2")
        self.db.execute("INSERT INTO players VALUES (3, 'Third Player', 'L', 3, 'CAN')")
        self.add_goal(10, self.end, 3, event_id=2)
        self.add_goal(11, self.end, 2)
        self.assertEqual([(stat.game_id, stat.event_id) for stat in history.find_stats(self.db, self.start, self.end)],
                         [(10, 1), (11, 1)])

    def test_reservations_allow_a_different_game_after_the_pacing_window(self):
        stat = history.find_stat(self.db, self.start, self.end)
        other_game = replace(stat, game_id=11)
        bot.reserve(self.db, stat, stat.fact, ["bluesky"], "first")
        bot.reserve(self.db, other_game, other_game.fact, ["bluesky"], "too-soon")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0], 1)
        past = datetime.now(timezone.utc) - timedelta(minutes=21)
        self.db.execute("UPDATE deliveries SET reserved_at = ?", (past.isoformat(),))
        self.db.commit()
        bot.reserve(self.db, stat, stat.fact, ["bluesky"], "duplicate-game")
        bot.reserve(self.db, other_game, other_game.fact, ["bluesky"], "second")
        self.assertEqual([tuple(row) for row in self.db.execute("SELECT game_id,run_token FROM deliveries ORDER BY game_id")],
                         [(10, "first"), (11, "second")])

    def test_cap_era_wording_requires_the_cap_era_start(self):
        stat = history.find_stat(self.db, self.start, self.end)
        self.assertEqual(stat.evidence()["scope"], "custom_date_range")
        self.assertIsNone(history.find_stat(self.db, history.CAP_ERA_START, self.end))
        self.assertNotIn("salary-cap era", stat.fact)

    def test_promotional_claim_requires_a_matching_player_and_source(self):
        self.add_goal(9, self.start, 2)
        self.db.execute("INSERT INTO promotions VALUES (?, 'TOR', 1, ?)",
                        (str(self.end), "https://example.com/team-promotion"))
        with patch.object(history, "STACKS", [("promo", "goal_type", "weekday")]):
            stat = history.find_stat(self.db, self.start, self.end)
            self.assertIn("tracked NHL regular-season promotions", stat.fact)
            self.assertEqual(stat.promo_source, "https://example.com/team-promotion")
            self.db.execute("INSERT INTO promotions VALUES (?, 'TOR', 2, ?)",
                            (str(self.start), "https://example.com/other-promotion"))
            self.assertIsNone(history.find_stat(self.db, self.start, self.end))

    def test_gemini_cannot_add_a_hook_or_change_the_fact(self):
        stat = history.find_stat(self.db, self.start, self.end)
        part = {"text": json.dumps({"text": stat.fact})}
        response = {"candidates": [{"content": {"parts": [part]}}]}
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), patch.object(
            bot, "request_json", return_value=response
        ) as request:
            self.assertEqual(bot.write_post(stat), stat.fact)
            self.assertEqual(request.call_args.kwargs["headers"], {"x-goog-api-key": "test-key"})
            for rejected in (f"May I interest you in an absurdly specific stat?\n\n{stat.fact}",
                             "First in NHL history!"):
                with self.subTest(rejected=rejected), self.assertLogs(bot.LOG, level="WARNING"):
                    part["text"] = json.dumps({"text": rejected})
                    self.assertEqual(bot.write_post(stat), stat.fact)

    def test_boxscore_must_agree_with_scorers_play_by_play_total(self):
        stat = history.find_stat(self.db, self.start, self.end)
        player = {"playerId": 1, "goals": 1}
        boxscore = {
            "id": stat.game_id, "gameDate": str(self.end), "gameType": 2, "gameState": "OFF",
            "playerByGameStats": {"homeTeam": {"forwards": [player], "defense": [], "goalies": []}},
        }
        with patch.object(history, "nhl", return_value=boxscore):
            self.assertTrue(history.verify_boxscore(self.db, stat).endswith("/boxscore"))
            player["goals"] = 2
            with self.assertRaisesRegex(history.DataError, "disagrees with play-by-play"):
                history.verify_boxscore(self.db, stat)

    def test_reservations_survive_failure_and_prevent_duplicate_posts(self):
        stat = history.find_stat(self.db, self.start, self.end)
        bot.reserve(self.db, stat, stat.fact, ["x", "bluesky"], "original")
        with patch.object(bot, "post_x", side_effect=TimeoutError) as x, patch.object(
            bot, "post_bluesky", return_value="at://test"
        ) as bluesky:
            with self.assertLogs(bot.LOG, level="ERROR"):
                with self.assertRaises(history.DataError):
                    bot.publish(self.db, "original")
            bot.reserve(self.db, stat, stat.fact, ["x", "bluesky"], "retry")
            bot.publish(self.db, "retry")
            bot.publish(self.db, "original")
            self.assertEqual(x.call_count, 1)
            self.assertEqual(bluesky.call_count, 1)
        statuses = dict(self.db.execute("SELECT target, status FROM deliveries"))
        self.assertEqual(statuses, {"bluesky": "published", "x": "uncertain"})


class IngestionTests(unittest.TestCase):
    def test_nhl_request_retries_after_connection_reset(self):
        with patch.object(history, "urlopen", side_effect=[
            ConnectionResetError("connection reset"), BytesIO(b'{"ok": true}')
        ]) as fetch, patch.object(history.time, "sleep"):
            self.assertEqual(history.request_json("https://api-web.nhle.com/v1/score", attempts=2), {"ok": True})
            self.assertEqual(fetch.call_count, 2)

    def test_older_goals_use_matching_scoreboard_modifiers(self):
        day = history.CAP_ERA_START
        period = {"number": 3, "periodType": "REG"}
        game = {"id": 1, "gameDate": str(day), "gameType": 2, "gameState": "OFF",
                "awayTeam": {"id": 2, "abbrev": "TOR", "score": 2},
                "homeTeam": {"id": 3, "abbrev": "BUF", "score": 0}}
        summary = {"playerId": 1, "teamAbbrev": "TOR", "periodDescriptor": period,
                   "timeInPeriod": "19:00", "awayScore": 1, "homeScore": 0, "goalModifier": "empty-net"}
        game["goals"] = [summary, summary | {"awayScore": 2, "timeInPeriod": "19:55", "goalModifier": "none"}]
        play = {"typeDescKey": "goal", "eventId": 1, "timeInPeriod": "19:00", "periodDescriptor": period,
                "details": {"eventOwnerTeamId": 2, "scoringPlayerId": 1, "awayScore": 1, "homeScore": 0}}
        plays = [play, play | {"eventId": 2, "timeInPeriod": "19:55",
                               "details": play["details"] | {"awayScore": 2}}]
        with patch.object(history, "nhl", return_value=game | {"plays": plays}):
            goals = history.read_goals(game, day)
        self.assertEqual([goal[8] for goal in goals], ["empty-net", None])

    def test_nightly_slate_waits_for_west_coast_game_after_midnight(self):
        day = date(2026, 12, 10)
        early = {"id": 1, "gameDate": str(day), "gameType": 2, "gameState": "OFF"}
        late = early | {"id": 2, "gameState": "LIVE"}
        postponed = early | {"id": 3, "gameState": "FUT", "gameScheduleState": "PPD"}
        scoreboard = {"currentDate": str(day), "games": [early, late, postponed]}
        late_evening = datetime(2026, 12, 10, 23, 47, tzinfo=bot.EASTERN)
        after_midnight = datetime(2026, 12, 11, 0, 7, tzinfo=bot.EASTERN)
        with patch.object(history, "nhl", return_value=scoreboard) as nhl:
            self.assertIsNone(bot.ready_slate(late_evening))
            self.assertIsNone(bot.ready_slate(after_midnight))
            late["gameState"] = "FINAL"
            self.assertEqual(bot.ready_slate(after_midnight), day)
            self.assertEqual([call.args for call in nhl.call_args_list], [(f"/score/{day}",)] * 3)

    def test_empty_current_slate_is_never_recorded_as_completed(self):
        day = date(2026, 12, 10)
        now = datetime(2026, 12, 10, 15, 7, tzinfo=bot.EASTERN)
        scoreboard = {"currentDate": str(day), "games": []}
        with closing(history.connect(":memory:")) as db, patch.object(history, "nhl", return_value=scoreboard):
            self.assertIsNone(bot.ready_slate(now))
            with self.assertRaisesRegex(history.DataError, "has not confirmed"):
                history.sync(db, day, day, 1, 1, require_end_games=True)
            self.assertEqual(history.missing_dates(db, day, day), [day])
            history.sync(db, day, day, 1, 1)
            self.assertEqual(history.missing_dates(db, day, day), [])

    def test_empty_net_uses_the_opposing_goalie_and_shootout_is_excluded(self):
        day = date(2026, 12, 10)
        game = {"id": 1, "gameDate": str(day), "gameType": 2, "gameState": "OFF",
                "gameOutcome": {"lastPeriodType": "SO"},
                "awayTeam": {"id": 2, "abbrev": "TOR", "score": 2},
                "homeTeam": {"id": 3, "abbrev": "BUF", "score": 1}}
        plays = []
        for event, team, period, period_type, code in [
            (1, 2, 2, "REG", "0651"), (2, 3, 3, "REG", "0651"), (3, 2, 5, "SO", "1010")
        ]:
            plays.append({"typeDescKey": "goal", "eventId": event,
                          "periodDescriptor": {"number": period, "periodType": period_type},
                          "details": {"eventOwnerTeamId": team, "scoringPlayerId": event},
                          "situationCode": code, "timeRemaining": "00:11"})
        with patch.object(history, "nhl", return_value=game | {"plays": plays}):
            goals = history.read_goals(game, day)
        self.assertEqual([goal[8] for goal in goals], ["regulation", "empty-net"])

    def test_unreconciled_play_by_play_does_not_mark_a_date_covered(self):
        day = date(2026, 12, 10)
        game = {"id": 1, "gameDate": str(day), "gameType": 2, "gameState": "OFF",
                "awayTeam": {"id": 2, "abbrev": "TOR", "score": 2},
                "homeTeam": {"id": 3, "abbrev": "BUF", "score": 1}}
        scoreboard = {"currentDate": str(day), "games": [game]}
        play_by_play = game | {"plays": [{"typeDescKey": "game-end"}]}
        feeds = Mock(side_effect=[scoreboard, play_by_play])
        with closing(history.connect(":memory:")) as db, patch.object(history, "nhl", feeds):
            with self.assertRaisesRegex(history.DataError, "do not reconcile"):
                history.sync_date(db, day, 1)
            self.assertEqual(history.missing_dates(db, day, day), [day])


if __name__ == "__main__":
    unittest.main()
