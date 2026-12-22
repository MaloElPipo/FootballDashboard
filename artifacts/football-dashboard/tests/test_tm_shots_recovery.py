import contextlib
import csv
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import tm_player_career as scraper
import tm_shots_recovery as shots
from collection_metadata import collection_evidence, read_metadata
from tm_career_checkpoints import Checkpoints, CheckpointStorageError


def game(game_id, shots=None, season=2026, competition="XX1", club=5, minutes=90):
    goal = {"goalsScoredTotal": 0}
    if shots is not None:
        goal.update(scoringAttempts=shots, scoringAttemptsOnGoal=shots // 2)
    return {
        "gameInformation": {"gameId": game_id, "seasonId": season, "competitionId": competition,
                            "competitionTypeId": 1,
                            "date": {"dateTimeUTC": f"2026-12-{game_id:02d}T20:00:00Z"}},
        "clubsInformation": {"club": {"clubId": club}, "opponent": {"clubId": 9}},
        "statistics": {"generalStatistics": {"participationState": "played"},
                       "playingTimeStatistics": {"playedMinutes": minutes},
                       "goalStatistics": goal},
    }


GOOD = {"performance": [game(1, 4), game(2, 2)]}                # 6 tirs, 3 cadrés
BAD = {"performance": [game(1), game(2)]}                       # même fiche, sans aucun tir
BAD_NEW = {"performance": [game(1), game(2),                    # + un match d'une nouvelle compétition
                           game(3, season=2027, competition="XX2")]}


def rows(pid, data):
    return scraper.aggregate_player(pid, f"Joueur {pid}", {}, data)


def write_export(folder, label, players):
    """Écrit un export précédent : {player_id: réponse} -> les trois CSV de la ligue."""
    summary, career, matches = [], [], []
    for pid, data in players.items():
        s, c, m, _ = rows(pid, data)
        summary.append(s)
        career.extend(c)
        matches.extend(m)
    with contextlib.redirect_stdout(io.StringIO()):
        scraper.write_csv(f"{folder}/{label}_summary.csv", summary, scraper.SUMMARY_COLS)
        scraper.write_csv(f"{folder}/{label}_career.csv", career, scraper.CAREER_COLS)
        scraper.write_csv(f"{folder}/{label}_matches.csv", matches, scraper.MATCHES_COLS)


def read_rows(path):
    with open(path, newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


class ShotsLostTest(unittest.TestCase):
    OLD = {"career_shots_total": "10", "career_minutes": "900"}

    def test_signature_is_zero_shots_without_a_shorter_career(self):
        lost = lambda **new: shots.shots_lost(self.OLD, {"career_shots_total": 0, "career_minutes": 900, **new})
        self.assertTrue(lost())
        self.assertTrue(lost(career_minutes=990))
        self.assertFalse(lost(career_minutes=800))              # carrière amputée : autre chose
        self.assertFalse(lost(career_shots_total=3))            # il reste des tirs
        self.assertFalse(shots.shots_lost({"career_shots_total": "0", "career_minutes": "900"},
                                          {"career_shots_total": 0, "career_minutes": 900}))
        self.assertFalse(shots.shots_lost(None, {"career_shots_total": 0, "career_minutes": 900}))
        self.assertFalse(shots.shots_lost({}, {"career_shots_total": 0, "career_minutes": 900}))

    def test_retries_setting(self):
        for value, expected in (("0", 0), ("3", 3), ("9", 2), ("-1", 2), ("x", 2)):
            with patch.dict(os.environ, {"TM_SHOTS_RETRIES": value}):
                self.assertEqual(shots.retries(), expected)
        with patch.dict(os.environ, clear=False):
            os.environ.pop("TM_SHOTS_RETRIES", None)
            self.assertEqual(shots.retries(), 2)


class RecoverTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        write_export(self.temp.name, "xx", {"1": GOOD, "2": GOOD})
        self.baseline = shots.Baseline(self.temp.name, "xx")
        self.summary, self.career, self.matches = [], [], []
        for pid, data in (("1", BAD_NEW), ("2", GOOD)):
            s, c, m, _ = rows(pid, data)
            self.summary.append(s)
            self.career.extend(c)
            self.matches.extend(m)
        self.requested, self.kept = [], []

    def run_recover(self, answers, stop=lambda: False, tries=2, baseline="default"):
        """answers : une réponse (ou None) par relecture, dans l'ordre."""
        answers = list(answers)

        def refetch(pid):
            self.requested.append(pid)
            data = answers.pop(0) if answers else None
            return None if data is None else (*rows(pid, data)[:3], data)
        return shots.recover(self.summary, self.career, self.matches,
                             self.baseline if baseline == "default" else baseline,
                             refetch, lambda pid, data: self.kept.append(pid), stop, tries)

    def by_player(self, pid):
        return ([r for r in self.summary if r["player_id"] == pid],
                [r for r in self.career if r["player_id"] == pid],
                [r for r in self.matches if r["player_id"] == pid])

    def test_only_the_lost_player_is_requested_and_replaced(self):
        healthy = [r for r in self.summary if r["player_id"] == "2"][0]
        report = self.run_recover([GOOD])
        self.assertEqual(self.requested, ["1"])
        self.assertEqual(self.kept, ["1"])
        self.assertEqual(report, {"suspects": 1, "retried": True, "recovered": 1, "carried": 0,
                                  "unresolved": 0, "carried_ids": [], "unresolved_ids": []})
        summary, career, matches = self.by_player("1")
        self.assertEqual((summary[0]["career_shots_total"], summary[0]["career_shots_on_goal"]), (6, 3))
        self.assertEqual(sum(r["shots_total"] for r in career), 6)
        self.assertEqual(sorted(r["game_id"] for r in matches), [1, 2])    # la fiche relue remplace l'ancienne
        self.assertIs([r for r in self.summary if r["player_id"] == "2"][0], healthy)
        self.assertEqual(len(self.summary), 2)

    def test_second_try_recovers_after_a_failed_first(self):
        report = self.run_recover([None, GOOD])
        self.assertEqual(self.requested, ["1", "1"])
        self.assertEqual(report["recovered"], 1)
        self.assertEqual(self.by_player("1")[0][0]["career_shots_total"], 6)

    def test_a_fiche_that_stays_empty_is_not_a_recovery(self):
        report = self.run_recover([BAD_NEW, BAD_NEW])
        self.assertEqual(self.requested, ["1", "1"])
        self.assertEqual(self.kept, [])
        self.assertEqual((report["recovered"], report["carried"], report["carried_ids"]), (0, 1, ["1"]))
        self.assertEqual((report["unresolved"], report["unresolved_ids"]), (0, []))

    def test_unrecovered_player_keeps_the_last_known_shots_and_new_lines_stay_at_zero(self):
        self.run_recover([])
        summary, career, matches = self.by_player("1")
        self.assertEqual((summary[0]["career_shots_total"], summary[0]["career_shots_on_goal"]), (6, 3))
        known = [r for r in career if r["competition_id"] == "XX1"][0]
        new = [r for r in career if r["competition_id"] == "XX2"][0]
        self.assertEqual((known["shots_total"], known["shots_on_goal"]), (6, 3))
        self.assertEqual((new["shots_total"], new["shots_on_goal"]), (0, 0))
        by_game = {r["game_id"]: r for r in matches}
        self.assertEqual((by_game[1]["shots_total"], by_game[2]["shots_total"], by_game[3]["shots_total"]), (4, 2, 0))
        self.assertEqual(by_game[1]["shots_on_goal"], 2)
        self.assertTrue(all(isinstance(r["shots_total"], int) for r in matches))

    def test_stop_means_no_request_but_values_are_still_kept(self):
        report = self.run_recover([GOOD], stop=lambda: True)
        self.assertEqual(self.requested, [])
        self.assertEqual((report["recovered"], report["carried"]), (0, 1))
        self.assertEqual(self.by_player("1")[0][0]["career_shots_total"], 6)

    def test_stop_in_the_middle_of_the_retries(self):
        state = {"calls": 0}

        def stop():
            return state["calls"] >= 1
        refetch_calls = []

        def refetch(pid):
            state["calls"] += 1
            refetch_calls.append(pid)
            return None
        report = shots.recover(self.summary, self.career, self.matches, self.baseline,
                               refetch, lambda *a: None, stop, 2)
        self.assertEqual(refetch_calls, ["1"])
        self.assertEqual(report["carried_ids"], ["1"])

    def test_zero_retries_goes_straight_to_the_last_known_values(self):
        report = self.run_recover([GOOD], tries=0)
        self.assertEqual(self.requested, [])
        self.assertEqual(report["carried"], 1)
        self.assertEqual(self.by_player("1")[0][0]["career_shots_total"], 6)

    def test_without_a_previous_export_nothing_changes(self):
        with tempfile.TemporaryDirectory() as empty:
            before = [dict(r) for r in self.summary]
            report = self.run_recover([GOOD], baseline=shots.Baseline(empty, "xx"))
            self.assertEqual(report["suspects"], 0)
            self.assertEqual(self.requested, [])
            self.assertEqual(self.summary, before)
        self.assertEqual(self.run_recover([GOOD], baseline=None)["suspects"], 0)

    def test_a_new_player_is_never_a_suspect(self):
        s, c, m, _ = rows("3", BAD)
        self.summary.append(s)
        self.career.extend(c)
        self.matches.extend(m)
        self.run_recover([GOOD, GOOD])
        self.assertNotIn("3", self.requested)


def league_with_a_silent_player(silent_minutes=1000, position="Centre-Back", peer_shots=8, peers=40):
    """Une ligue où les pairs ont des tirs dans trois saisons d'une même compétition, et le joueur 7 aucun."""
    summary, career = [], []
    for number in range(peers):
        pid = str(100 + number)
        summary.append({"player_id": pid, "current_position": "Central Midfield", "career_shots_total": 24})
        career.extend({"player_id": pid, "competition_id": "XX1", "season": season, "matches_played": 20,
                       "minutes": 1500, "shots_total": peer_shots} for season in (2024, 2025, 2026))
    summary.append({"player_id": "7", "current_position": position, "career_shots_total": 0})
    career.extend({"player_id": "7", "competition_id": "XX1", "season": season, "matches_played": 30,
                   "minutes": silent_minutes, "shots_total": 0} for season in (2024, 2025, 2026))
    return summary, career


class SilentPlayersTest(unittest.TestCase):
    def test_no_shot_over_thirty_matches_where_peers_shoot_is_flagged(self):
        self.assertEqual(shots.silent_players(*league_with_a_silent_player()), {"7"})

    def test_what_is_not_silent_is_left_alone(self):
        for label, league in (
                ("pas assez de minutes", league_with_a_silent_player(silent_minutes=800)),
                ("gardien", league_with_a_silent_player(position="Goalkeeper")),
                ("pairs sans tirs : la source ne fournit pas ces statistiques",
                 league_with_a_silent_player(peer_shots=0)),
                ("pas assez de pairs pour juger la compétition", league_with_a_silent_player(peers=20))):
            with self.subTest(label):
                self.assertEqual(shots.silent_players(*league), set())

    def test_a_player_with_some_shots_is_not_silent(self):
        summary, career = league_with_a_silent_player()
        career[-1]["shots_total"] = 1
        self.assertEqual(shots.silent_players(summary, career), set())

    def test_works_on_text_rows_read_back_from_csv(self):
        summary, career = league_with_a_silent_player()
        as_text = lambda rows: [{k: str(v) for k, v in row.items()} for row in rows]
        self.assertEqual(shots.silent_players(as_text(summary), as_text(career)), {"7"})


class SilentRecoverTest(unittest.TestCase):
    """Fiche déjà vide dans l'export précédent : rien à garder, seulement une relecture."""

    def setUp(self):
        self.summary, self.career = league_with_a_silent_player()
        self.matches = []
        self.requested, self.kept = [], []
        self.empty = tempfile.TemporaryDirectory()
        self.addCleanup(self.empty.cleanup)
        self.baseline = shots.Baseline(self.empty.name, "xx")        # première collecte : pas d'export précédent

    def recover(self, answer):
        def refetch(pid):
            self.requested.append(pid)
            return answer
        return shots.recover(self.summary, self.career, self.matches, self.baseline, refetch,
                             lambda pid, data: self.kept.append(pid), lambda: False, 2)

    def test_the_silent_player_is_requested_again_and_replaced_when_shots_come_back(self):
        again = ({"player_id": "7", "career_shots_total": 9}, [{"player_id": "7", "shots_total": 9}], [], {"performance": []})
        report = self.recover(again)
        self.assertEqual(self.requested, ["7"])
        self.assertEqual(self.kept, ["7"])
        self.assertEqual((report["suspects"], report["recovered"], report["unresolved"]), (1, 1, 0))
        self.assertEqual([r["career_shots_total"] for r in self.summary if r["player_id"] == "7"], [9])

    def test_a_player_who_stays_silent_is_reported_and_left_as_collected(self):
        report = self.recover(None)
        self.assertEqual(self.requested, ["7", "7"])
        self.assertEqual((report["recovered"], report["carried"], report["unresolved"], report["unresolved_ids"]),
                         (0, 0, 1, ["7"]))
        self.assertEqual([r["career_shots_total"] for r in self.summary if r["player_id"] == "7"], [0])

    def test_too_many_suspects_do_not_load_the_source_but_known_values_are_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            write_export(folder, "xx", {"1": GOOD, "2": GOOD, "3": GOOD})
            summary, career, matches = [], [], []
            for pid in ("1", "2", "3"):
                s, c, m, _ = rows(pid, BAD)
                summary.append(s)
                career.extend(c)
                matches.extend(m)
            requested = []
            with patch.object(shots, "MAX_REFETCH", 2):
                report = shots.recover(summary, career, matches, shots.Baseline(folder, "xx"),
                                       lambda pid: requested.append(pid), lambda *a: None, lambda: False, 2)
            self.assertEqual(requested, [])
            self.assertEqual((report["suspects"], report["retried"], report["carried"]), (3, False, 3))
            self.assertEqual([r["career_shots_total"] for r in summary], [6, 6, 6])


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.out = self.root / "full"
        self.out.mkdir()
        scraper._blocked.clear()
        scraper._budget_expired.clear()
        scraper._temporary_failure.clear()
        scraper._deadline = None
        self.addCleanup(scraper._blocked.clear)
        self.addCleanup(setattr, scraper, "_deadline", None)
        write_export(self.out, "xx", {"1": GOOD})

    def collect(self, answers, extra_env=None, scrape_rows=BAD_NEW):
        """Une collecte de la ligue « xx » dont la fiche du joueur 1 arrive sans tirs."""
        answers = list(answers)
        s, c, m, _ = rows("1", scrape_rows)

        def scrape(*args, checkpoints, **kwargs):
            checkpoints.put("1", scrape_rows)
            return [s], list(c), list(m), {"XX1": 1}, []

        def fetch(pid):
            self.requested.append(pid)
            if callable(answers[0]):
                return answers.pop(0)()
            return answers.pop(0)
        self.requested = []
        env = dict(extra_env or {})
        with patch.object(sys, "argv", ["scraper", "--league", "xx", "--out-dir", str(self.out),
                                       "--checkpoint-dir", str(self.root / "cp"), "--campaign", "camp"]), \
             patch.dict(os.environ, env), \
             patch.object(scraper.os.path, "exists", return_value=True), \
             patch.object(scraper, "max_season_in_csv", return_value=2026), \
             patch.object(scraper, "load_player_meta_from_league_csv",
                          return_value={"1": {"player_name": "Joueur 1"}}), \
             patch.object(scraper.tm_waf, "warm_up"), \
             patch.object(scraper, "scrape_players", side_effect=scrape), \
             patch.object(scraper, "fetch_player_career", side_effect=fetch), \
             patch.object(scraper, "_polite_pause"), \
             contextlib.redirect_stdout(io.StringIO()) as log:
            scraper.cli()
        return log.getvalue()

    def exported(self):
        return {name: read_rows(self.out / f"xx_{name}.csv") for name in ("summary", "career", "matches")}

    def test_a_relecture_recovers_the_real_shots(self):
        log = self.collect([GOOD])
        self.assertEqual(self.requested, ["1"])
        data = self.exported()
        self.assertEqual(data["summary"][0]["career_shots_total"], "6")
        self.assertEqual(data["summary"][0]["career_shots_on_goal"], "3")
        self.assertIn("TM_SHOTS ", log)
        success = read_metadata(self.out, "xx")["last_success"]
        self.assertEqual(success["shots_recovery"],
                         {"suspects": 1, "retried": True, "recovered": 1, "carried": 0,
                          "unresolved": 0, "carried_ids": [], "unresolved_ids": []})
        self.assertEqual(Checkpoints(self.root / "cp", "camp").get("1")["data"], GOOD)   # point de reprise remplacé
        # le compte rendu ne gêne pas la lecture de la preuve de fraîcheur par le reste du pipeline
        stamp, status = collection_evidence(self.out, "xx")
        self.assertIsNotNone(stamp)
        self.assertEqual(status, "updated")

    def test_when_the_fiche_stays_empty_the_last_known_shots_are_published(self):
        log = self.collect([BAD, BAD])
        self.assertEqual(self.requested, ["1", "1"])
        data = self.exported()
        self.assertEqual(data["summary"][0]["career_shots_total"], "6")
        by_game = {r["game_id"]: r["shots_total"] for r in data["matches"]}
        self.assertEqual(by_game, {"1": "4", "2": "2", "3": "0"})
        self.assertEqual(read_metadata(self.out, "xx")["last_success"]["shots_recovery"],
                         {"suspects": 1, "retried": True, "recovered": 0, "carried": 1,
                          "unresolved": 0, "carried_ids": ["1"], "unresolved_ids": []})
        self.assertIn('"carried_ids": ["1"]', log)
        self.assertEqual(Checkpoints(self.root / "cp", "camp").get("1")["data"], BAD_NEW)

    def test_retries_can_be_switched_off(self):
        self.collect([], extra_env={"TM_SHOTS_RETRIES": "0"})
        self.assertEqual(self.requested, [])
        self.assertEqual(self.exported()["summary"][0]["career_shots_total"], "6")

    def test_no_suspect_no_request_and_no_extra_evidence(self):
        write_export(self.out, "xx", {"1": BAD})            # la semaine précédente n'avait pas de tirs
        self.collect([])
        self.assertEqual(self.requested, [])
        self.assertNotIn("shots_recovery", read_metadata(self.out, "xx")["last_success"])
        self.assertEqual(self.exported()["summary"][0]["career_shots_total"], "0")

    def test_a_refusal_during_a_relecture_stops_everything_and_keeps_previous_exports(self):
        before = {p.name: p.read_bytes() for p in self.out.glob("xx_*.csv")}

        def refuse():
            scraper._blocked.set()
            return None
        with self.assertRaises(SystemExit) as raised:
            self.collect([refuse])
        self.assertEqual(raised.exception.code, scraper.BLOCKED_EXIT_CODE)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.out.glob("xx_*.csv")})
        self.assertEqual(read_metadata(self.out, "xx")["last_attempt"]["reason"], "access_blocked")

    def test_a_bug_in_the_recovery_never_fails_the_league(self):
        with patch.object(scraper, "recover", side_effect=RuntimeError("boom")):
            log = self.collect([])
        self.assertIn("TM_SHOTS_SKIPPED xx: RuntimeError: boom", log)
        self.assertEqual(self.exported()["summary"][0]["career_shots_total"], "0")
        self.assertEqual(read_metadata(self.out, "xx")["last_attempt"]["status"], "success")

    def test_a_checkpoint_storage_failure_is_still_a_storage_failure(self):
        with patch.object(scraper, "recover", side_effect=CheckpointStorageError("down")):
            with self.assertRaises(CheckpointStorageError):
                self.collect([])
        self.assertEqual(read_metadata(self.out, "xx")["last_attempt"]["reason"], "checkpoint_storage")


if __name__ == "__main__":
    unittest.main()
