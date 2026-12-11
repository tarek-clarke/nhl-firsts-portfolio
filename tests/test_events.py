import unittest
from datetime import date
from unittest.mock import patch

import events
import history


class EventRecordTests(unittest.TestCase):
    def setUp(self):
        self.db = history.connect(":memory:")
        self.addCleanup(self.db.close)
        events.prepare(self.db)
        self.start, self.end = date(2005, 10, 5), date(2005, 10, 6)
        self.db.executemany("INSERT INTO event_coverage VALUES (?,1)", [(str(self.start),), (str(self.end),)])
        self.db.executemany("INSERT INTO event_games VALUES (?,?, 'TBL','BOS',1)",
                            [(1, str(self.start)), (2, str(self.end))])
        self.db.executemany("INSERT INTO players VALUES (?, ?, 'L', NULL, 'CAN')",
                            [(1, "Earlier Player"), (2, "Featured Player")])

    def add_line(self, game, player, role, **values):
        self.db.execute(
            "INSERT INTO event_lines VALUES (" + ",".join("?" for _ in range(5 + len(events.METRICS))) + ")",
            (game, "BOS", "TBL", player, role, *(values.get(key) for key in events.METRICS)),
        )

    def test_goaltender_sets_record_then_tie_and_unknown(self):
        self.add_line(1, 1, "goalie", saves=41)
        self.add_line(2, 2, "goalie", saves=45)
        stat, = events.find_event_stats(self.db, self.start, self.end)
        self.assertIn("set the single-game regular-season record for saves with 45", stat.fact)
        self.assertEqual(stat.scope, {})
        self.db.execute("UPDATE event_lines SET saves=45 WHERE game_id=1")
        stat, = events.find_event_stats(self.db, self.start, self.end)
        self.assertIn("tied", stat.fact)
        self.assertEqual(stat.ties, 2)
        self.db.execute("UPDATE event_lines SET saves=NULL WHERE game_id=1")
        self.assertEqual(events.find_event_stats(self.db, self.start, self.end), [])

    def test_assist_combination_needs_complete_history(self):
        self.add_line(1, 1, "skater", assists=2, hits=5)
        self.add_line(2, 2, "skater", assists=3, hits=6)
        with patch.object(events, "RECORD_MINIMUMS", {}):
            stat, = events.find_event_stats(self.db, self.start, self.end)
            self.assertIn("first skater for Boston with 3+ assists and 5+ hits", stat.fact)
            self.assertEqual(stat.scope, {"team": "BOS", "opponent": "TBL"})
            self.db.execute("UPDATE event_lines SET assists=NULL WHERE game_id=1")
            self.assertEqual(events.find_event_stats(self.db, self.start, self.end), [])
            self.db.execute("UPDATE event_lines SET assists=2 WHERE game_id=1")
            self.db.execute("DELETE FROM event_coverage WHERE game_date=?", (str(self.start),))
            self.assertEqual(events.find_event_stats(self.db, self.start, self.end), [])

    def test_two_three_assist_players_is_a_verified_team_game_first(self):
        self.db.execute("INSERT INTO players VALUES (3, 'Other Player', 'L', NULL, 'CAN')")
        self.add_line(1, 1, "skater", assists=3)
        self.add_line(1, 3, "skater", assists=1)
        self.add_line(2, 2, "skater", assists=3)
        self.add_line(2, 3, "skater", assists=3)
        with patch.object(events, "RECORD_MINIMUMS", {}):
            stat, = events.find_event_stats(self.db, self.start, self.end)
            self.assertIn("Featured Player and Other Player each had at least three assists", stat.fact)
            self.assertEqual(stat.other_player_ids, (3,))
            self.db.execute("UPDATE event_lines SET assists=NULL WHERE game_id=1 AND player_id=3")
            self.assertEqual(events.find_event_stats(self.db, self.start, self.end), [])

    def test_penalty_totals_keep_fighting_and_minutes_distinct(self):
        plays = [
            {"typeDescKey": "penalty", "details": {"committedByPlayerId": 7, "duration": 5, "descKey": "fighting"}},
            {"typeDescKey": "penalty", "details": {"committedByPlayerId": 7, "duration": 4, "descKey": "high-sticking"}},
            {"typeDescKey": "penalty", "details": {"servedByPlayerId": 7, "duration": 2, "descKey": "too-many-men"}},
        ]
        minutes, penalties, fights, uncertain = events.penalty_totals(plays)
        self.assertEqual((minutes[7], penalties[7], fights[7]), (9, 2, 1))
        self.assertFalse(uncertain)
        self.assertEqual(events.goalie_saves({"saveShotsAgainst": "33/38"}), 33)
        self.assertIsNone(events.goalie_saves({"saveShotsAgainst": "33/38", "saves": 31}))


if __name__ == "__main__":
    unittest.main()
