import contextlib
import hashlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import tm_player_career as scraper
import tm_shots_repair as repair
from collection_metadata import collection_evidence, complete_attempt, fingerprints, read_metadata, start_attempt

WORKFLOW = Path(__file__).resolve().parents[3] / ".github/workflows/tm-shots-repair.yml"
REFERENCE = "a" * 40
META = {"team_id": "5", "team_name": "Club Cinq", "position": "Attack", "age": "25",
        "nationality": "France", "shirt_number": "9"}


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


GOOD = {"performance": [game(1, 4), game(2, 2)]}                       # 6 tirs, 3 cadrés, 180 minutes
EMPTY = {"performance": [game(1), game(2)]}                            # la même fiche sans aucun tir
FRESH = {"performance": [game(1, 4), game(2, 2), game(3, 8)]}          # relue plus tard : un match de plus
TRUNCATED = {"performance": [game(1, 4, minutes=40)]}                  # relue amputée : moins de minutes


def aggregate(pid, data):
    return scraper.aggregate_player(pid, f"Joueur {pid}", META, data)


def write_league(folder, code, players, attempt=True):
    summary, career, matches = [], [], []
    for pid, data in players.items():
        s, c, m, _ = aggregate(pid, data)
        summary.append(s)
        career.extend(c)
        matches.extend(m)
    with contextlib.redirect_stdout(io.StringIO()):
        scraper.write_csv(f"{folder}/{code}_summary.csv", summary, scraper.SUMMARY_COLS)
        scraper.write_csv(f"{folder}/{code}_career.csv", career, scraper.CAREER_COLS)
        scraper.write_csv(f"{folder}/{code}_matches.csv", matches, scraper.MATCHES_COLS)
    Path(f"{folder}/{code}_competitions_seen.csv").write_text("competition_id,n_players_with_match\r\nXX1,4\r\n")
    if attempt:
        start_attempt(folder, code)
        complete_attempt(folder, code, evidence={"campaign": "run-1", "collected_from": "2026-12-21T09:00:00+00:00",
                                                 "collected_through": "2026-12-21T10:00:00+00:00"})


def tree(folder):
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(Path(folder).iterdir()) if path.is_file() and not path.name.startswith(".")}


def read_rows(path):
    import csv
    with open(path, newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


class FakeSource:
    """Remplace la source : jamais de réseau. payloads : {player_id: réponse ou None}."""

    def __init__(self, payloads=None, block_after=None, exhausted=False, blocked=False):
        self.payloads, self.block_after = payloads or {}, block_after
        self.requests, self.blocked, self.exhausted, self.started = 0, blocked, exhausted, False

    def start(self):
        self.started = True

    def stop(self):
        return self.blocked or self.exhausted

    def refetcher(self, meta_by_id):
        def refetch(pid):
            if self.stop():
                return None
            self.requests += 1
            if self.block_after is not None and self.requests > self.block_after:
                self.blocked = True
                return None
            data = self.payloads.get(pid)
            if data is None:
                return None
            meta = meta_by_id[pid]
            summary, career, matches, _ = scraper.aggregate_player(pid, meta.get("player_name") or f"player_{pid}",
                                                                   meta, data)
            return summary, career, matches, data
        return refetch


class Forbidden:
    """Source dont aucune méthode ne doit être appelée."""

    def __getattr__(self, name):
        raise AssertionError(f"la source ne devait pas être sollicitée ({name})")


def no_gate():
    raise AssertionError("la garde d'accès ne devait pas être consultée")


class RepairTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.data_root = base / "data"
        self.folder = self.data_root / "tm_career"
        self.reference = base / "reference"
        self.folder.mkdir(parents=True)
        self.reference.mkdir()
        self.out = base / "out"
        self.out.mkdir()
        # xx1 : p1 et p4 ont perdu leurs tirs, p2 est sain, p3 n'en a jamais eu. yy1 : p5 perdu, p6 sain.
        write_league(self.reference, "xx1", {"1": GOOD, "2": GOOD, "3": EMPTY, "4": GOOD})
        write_league(self.folder, "xx1", {"1": EMPTY, "2": GOOD, "3": EMPTY, "4": EMPTY})
        write_league(self.reference, "yy1", {"5": GOOD, "6": GOOD})
        write_league(self.folder, "yy1", {"5": EMPTY, "6": GOOD})
        write_league(self.folder, "zz1", {"7": GOOD})              # ligue sans référence : rien à rattraper
        patcher = patch.object(scraper, "fetch_player_career", side_effect=AssertionError("requête réseau interdite"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_repair(self, confirmation="", refetch=True, source=None, gate=lambda: None, **options):
        report = {}
        log = []
        code = repair.run(report, data_root=self.data_root, baseline_dir=self.reference, reference=REFERENCE,
                          confirmation=confirmation, refetch=refetch, source=source, gate=gate,
                          log=log.append, **options)
        return code, report, log

    def plan_code(self, refetch=True, **options):
        return self.run_repair(refetch=refetch, source=Forbidden(), gate=no_gate, **options)[1]["plan_code"]

    def apply(self, refetch=True, source=None, gate=lambda: None, **options):
        return self.run_repair(self.plan_code(refetch, **options), refetch, source, gate, **options)

    def rows(self, code, kind):
        return read_rows(self.folder / f"{code}_{kind}.csv")

    def player_rows(self, code, kind, pid):
        return [row for row in self.rows(code, kind) if row["player_id"] == pid]


class PlanTest(RepairTestCase):
    def test_plan_lists_the_players_who_lost_their_shots(self):
        plan = repair.make_plan(self.folder, self.reference)
        self.assertEqual(sorted(plan), ["xx1", "yy1"])
        self.assertEqual(plan["xx1"]["lost"], ["1", "4"])
        self.assertEqual(plan["yy1"]["lost"], ["5"])
        self.assertEqual(plan["xx1"]["players"]["1"], {"name": "Joueur 1", "reference_shots": 6})
        self.assertTrue(plan["xx1"]["reference"])

    def test_league_filter_and_unknown_league(self):
        self.assertEqual(sorted(repair.make_plan(self.folder, self.reference, ["yy1"])), ["yy1"])
        with self.assertRaises(repair.RepairError):
            repair.make_plan(self.folder, self.reference, ["nope"])

    def test_league_without_reference_has_nothing_to_repair(self):
        self.assertNotIn("zz1", repair.make_plan(self.folder, self.reference))

    def test_plan_code_is_bound_to_mode_reference_and_files(self):
        plan = repair.make_plan(self.folder, self.reference)
        code = repair.plan_code(REFERENCE, True, plan, self.folder)
        self.assertRegex(code, r"^RATTRAPAGE-[0-9A-F]{10}$")
        self.assertEqual(code, repair.plan_code(REFERENCE, True, plan, self.folder))
        self.assertNotEqual(code, repair.plan_code(REFERENCE, False, plan, self.folder))
        self.assertNotEqual(code, repair.plan_code("b" * 40, True, plan, self.folder))
        with open(self.folder / "yy1_summary.csv", "ab") as stream:
            stream.write(b"")                                  # même contenu : même code
        self.assertEqual(code, repair.plan_code(REFERENCE, True, plan, self.folder))
        (self.folder / "xx1_competitions_seen.csv").write_text("competition_id,n_players_with_match\r\nXX1,5\r\n")
        self.assertNotEqual(code, repair.plan_code(REFERENCE, True, plan, self.folder))


class SimulationTest(RepairTestCase):
    def test_simulation_writes_nothing_and_never_touches_the_source(self):
        before = tree(self.folder)
        code, report, log = self.run_repair("", source=Forbidden(), gate=no_gate)
        self.assertEqual(code, 0)
        self.assertEqual(tree(self.folder), before)
        self.assertEqual(report["mode"], "simulation")
        self.assertTrue(any("Pour appliquer, recopier RATTRAPAGE-" in line for line in log))
        self.assertEqual(sorted(report["leagues"]), ["xx1", "yy1"])
        self.assertFalse([p for p in self.folder.iterdir() if p.name.startswith(".") and not p.name.endswith(".lock")])

    def test_wrong_confirmation_is_refused_before_any_request(self):
        before = tree(self.folder)
        with self.assertRaises(repair.ConfirmationError):
            self.run_repair("RATTRAPAGE-0000000000", source=Forbidden(), gate=no_gate)
        self.assertEqual(tree(self.folder), before)

    def test_confirmation_from_another_mode_is_refused(self):
        code = self.plan_code(refetch=False)
        with self.assertRaises(repair.ConfirmationError):
            self.run_repair(code, refetch=True, source=Forbidden(), gate=no_gate)

    def test_too_many_lost_players_stops_everything(self):
        before = tree(self.folder)
        with self.assertRaises(repair.RepairError):
            self.run_repair("", source=Forbidden(), gate=no_gate, max_lost=2)
        self.assertEqual(tree(self.folder), before)

    def test_a_file_that_does_not_round_trip_is_refused(self):
        path = self.folder / "xx1_career.csv"
        path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
        with self.assertRaisesRegex(repair.RepairError, "xx1_career.csv"):
            self.run_repair("", source=Forbidden(), gate=no_gate)


class CarryForwardTest(RepairTestCase):
    """Sans relecture : les tirs de la référence, et rien d'autre."""

    def test_only_the_lost_players_change_and_only_their_shots(self):
        before = {kind: self.rows("xx1", kind) for kind in ("summary", "career", "matches")}
        before_yy = tree(self.folder)
        code, report, _ = self.apply(refetch=False, source=Forbidden(), gate=no_gate)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(report["changed_leagues"]), ["xx1", "yy1"])
        shots = {"summary": {"career_shots_total", "career_shots_on_goal"},
                 "career": {"shots_total", "shots_on_goal"},
                 "matches": {"shots_total", "shots_on_goal", "shots_off_goal", "shots_blocked"}}
        for kind, old_rows in before.items():
            new_rows = self.rows("xx1", kind)
            self.assertEqual([r["player_id"] for r in new_rows], [r["player_id"] for r in old_rows])
            for old, new in zip(old_rows, new_rows):
                differing = {k for k in old if old[k] != new[k]}
                if old["player_id"] in ("1", "4"):
                    self.assertLessEqual(differing, shots[kind])
                else:
                    self.assertFalse(differing)
        summary = {row["player_id"]: row for row in self.rows("xx1", "summary")}
        self.assertEqual((summary["1"]["career_shots_total"], summary["1"]["career_shots_on_goal"]), ("6", "3"))
        self.assertEqual(summary["4"]["career_shots_total"], "6")
        self.assertEqual(summary["3"]["career_shots_total"], "0")             # jamais eu de tirs : intact
        self.assertEqual(sum(int(r["shots_total"]) for r in self.player_rows("xx1", "career", "1")), 6)
        self.assertEqual(sum(int(r["shots_total"]) for r in self.player_rows("xx1", "matches", "1")), 6)
        self.assertNotEqual(tree(self.folder)["yy1_summary.csv"], before_yy["yy1_summary.csv"])
        self.assertEqual(tree(self.folder)["xx1_competitions_seen.csv"], before_yy["xx1_competitions_seen.csv"])
        self.assertEqual(tree(self.folder)["zz1_summary.csv"], before_yy["zz1_summary.csv"])
        self.assertEqual(report["leagues"]["xx1"]["carried"], 2)
        self.assertEqual(report["leagues"]["xx1"]["recovered"], 0)

    def test_collection_evidence_stays_valid_and_records_the_repair(self):
        stamp_before = collection_evidence(self.folder, "xx1")[0]
        before = read_metadata(self.folder, "xx1")
        self.apply(refetch=False, source=Forbidden(), gate=no_gate, now=repair.datetime(2026, 12, 24, tzinfo=repair.timezone.utc))
        after = read_metadata(self.folder, "xx1")
        self.assertEqual(collection_evidence(self.folder, "xx1")[0], stamp_before)       # date de collecte inchangée
        self.assertEqual(after["last_success"]["sha256"], fingerprints(self.folder, "xx1"))
        self.assertEqual(after["last_attempt"], before["last_attempt"])
        record = after["last_success"]["shots_repair"]
        self.assertEqual((record["reference"], record["carried"], record["recovered"], record["changed_players"]),
                         (REFERENCE, 2, 0, 2))
        self.assertEqual(record["carried_ids"], ["1", "4"])
        self.assertEqual(record["at"], "2026-12-24T00:00:00+00:00")
        untouched = {k: v for k, v in after["last_success"].items() if k not in ("sha256", "shots_repair")}
        self.assertEqual(untouched, {k: v for k, v in before["last_success"].items() if k != "sha256"})
        self.assertEqual(after["last_success"]["sha256"]["competitions_seen"],
                         before["last_success"]["sha256"]["competitions_seen"])

    def test_a_second_run_finds_nothing_left_to_repair(self):
        self.apply(refetch=False, source=Forbidden(), gate=no_gate)
        self.assertEqual(repair.make_plan(self.folder, self.reference), {})

    def test_no_leftover_files_from_the_transaction(self):
        self.apply(refetch=False, source=Forbidden(), gate=no_gate)
        leftovers = [p.name for p in self.folder.iterdir() if p.name.startswith(".") and not p.name.endswith(".lock")]
        self.assertEqual(leftovers, [])


class RefetchTest(RepairTestCase):
    def test_fresh_fiche_replaces_the_rows_and_keeps_published_metadata(self):
        source = FakeSource({"1": FRESH, "4": FRESH, "5": FRESH})
        code, report, _ = self.apply(source=source, gate=lambda: None)
        self.assertEqual(code, 0)
        self.assertTrue(source.started)
        self.assertEqual(source.requests, 3)
        summary = {row["player_id"]: row for row in self.rows("xx1", "summary")}
        self.assertEqual(summary["1"]["career_shots_total"], "14")
        self.assertEqual(summary["1"]["career_matches_played"], "3")                    # la fiche relue, pas l'ancienne
        for column, key in (("current_team_name", "team_name"), ("nationality", "nationality"),
                            ("current_age", "age"), ("shirt_number", "shirt_number")):
            self.assertEqual(summary["1"][column], META[key])                            # métadonnées publiées gardées
        self.assertEqual(len(self.player_rows("xx1", "matches", "1")), 3)
        self.assertEqual(sum(int(r["shots_total"]) for r in self.player_rows("xx1", "career", "1")), 14)
        self.assertEqual((report["leagues"]["xx1"]["recovered"], report["leagues"]["xx1"]["carried"]), (2, 0))
        self.assertEqual(report["requests"], 3)

    def test_failed_rereads_fall_back_on_the_reference(self):
        source = FakeSource({"1": FRESH})                                                # 4 et 5 : relecture impossible
        _, report, _ = self.apply(source=source, gate=lambda: None)
        summary = {row["player_id"]: row for row in self.rows("xx1", "summary")}
        self.assertEqual(summary["1"]["career_shots_total"], "14")
        self.assertEqual(summary["4"]["career_shots_total"], "6")                        # reprise de la référence
        self.assertEqual((report["leagues"]["xx1"]["recovered"], report["leagues"]["xx1"]["carried"]), (1, 1))
        self.assertEqual(report["leagues"]["yy1"]["carried"], 1)

    def test_a_reread_that_does_not_pass_the_checks_leaves_the_player_untouched(self):
        source = FakeSource({"1": TRUNCATED, "4": FRESH})
        before = {kind: self.player_rows("xx1", kind, "1") for kind in ("summary", "career", "matches")}
        _, report, _ = self.apply(source=source, gate=lambda: None)
        for kind, old in before.items():
            self.assertEqual(self.player_rows("xx1", kind, "1"), old)
        league = report["leagues"]["xx1"]
        self.assertEqual((league["rejected"], league["rejected_ids"], league["changed_players"]), (1, ["1"], 1))
        self.assertIn("minutes en baisse", " ".join(league["rejected_reasons"]["1"]))
        self.assertEqual(read_metadata(self.folder, "xx1")["last_success"]["shots_repair"]["rejected_ids"], ["1"])
        self.assertIn("Joueurs refusés", repair.render_summary({**report, "totals": {
            "lost": 3, "silent": 0, "recovered": 0, "carried": 0, "unresolved": 0, "rejected": 1, "changed_players": 0}}))

    def test_the_access_gate_is_consulted_before_the_source(self):
        order = []

        def gate():
            order.append("garde")

        class Ordered(FakeSource):
            def start(self):
                order.append("source")
                super().start()

        self.apply(source=Ordered({"1": FRESH, "4": FRESH, "5": FRESH}), gate=gate)
        self.assertEqual(order, ["garde", "source"])

    def test_refused_gate_means_no_request_and_no_write(self):
        before = tree(self.folder)
        code = self.plan_code()

        def refuse():
            raise repair.RepairError("campagne suspendue")

        with self.assertRaisesRegex(repair.RepairError, "suspendue"):
            self.run_repair(code, source=Forbidden(), gate=refuse)
        self.assertEqual(tree(self.folder), before)

    def test_refusal_by_the_source_stops_everything_and_writes_nothing(self):
        before = tree(self.folder)
        source = FakeSource({"1": FRESH, "4": FRESH, "5": FRESH}, block_after=2)       # xx1 relue, puis refus dans yy1
        with self.assertRaises(repair.SourceBlocked):
            self.apply(source=source, gate=lambda: None)
        self.assertEqual(tree(self.folder), before)

    def test_refusal_at_session_opening_sends_no_request(self):
        before = tree(self.folder)
        source = FakeSource(blocked=True)
        with self.assertRaises(repair.SourceBlocked):
            self.apply(source=source, gate=lambda: None)
        self.assertEqual((source.requests, tree(self.folder)), (0, before))

    def test_exhausted_budget_writes_nothing(self):
        before = tree(self.folder)
        with self.assertRaises(repair.BudgetExhausted):
            self.apply(source=FakeSource({"1": FRESH}, exhausted=True), gate=lambda: None)
        self.assertEqual(tree(self.folder), before)


class InvariantTest(RepairTestCase):
    def test_a_change_outside_the_suspects_aborts_the_league(self):
        def meddling(summary, career, matches, baseline, refetch, keep, stop, tries):
            summary[1]["career_goals"] = "99"                       # un joueur sain : jamais censé bouger
            return {"suspects": 0, "retried": False, "recovered": 0, "carried": 0, "unresolved": 0,
                    "carried_ids": [], "unresolved_ids": []}

        before = tree(self.folder)
        with patch.object(repair, "recover", meddling), tempfile.TemporaryDirectory() as stage:
            with self.assertRaisesRegex(repair.RepairError, "hors suspects"):
                repair.repair_league("xx1", self.folder, self.reference, stage, {"1", "4"},
                                     lambda pid: None, lambda: False, 0)
            self.assertEqual(list(Path(stage).iterdir()), [])
        self.assertEqual(tree(self.folder), before)


def group(summary, career=(), matches=()):
    pid = summary["player_id"]
    return {"summary": {pid: [summary]}, "career": {pid: list(career)}, "matches": {pid: list(matches)}}


def summary_row(shots, minutes="180", goals="2"):
    return {"player_id": "1", "career_shots_total": str(shots), "career_shots_on_goal": str(shots // 2),
            "career_minutes": minutes, "career_goals": goals}


def career_row(shots, club="5", minutes="180"):
    return {"player_id": "1", "season": "2026", "competition_id": "XX1", "club_id": club,
            "is_national_team": "False", "shots_total": str(shots), "shots_on_goal": str(shots // 2),
            "minutes": minutes}


def match_row(game_id, shots):
    return {"player_id": "1", "game_id": game_id, "shots_total": str(shots), "shots_on_goal": "0",
            "shots_off_goal": "0", "shots_blocked": "0", "played_minutes": "90"}


class VerifyPlayerTest(unittest.TestCase):
    """Les règles qui décident si un joueur corrigé peut remplacer ses lignes publiées."""

    class Baseline:
        summary = {"1": {"career_shots_total": "6"}}

    def problems(self, old, new, fetched):
        return repair.verify_player("1", old, new, self.Baseline, fetched)

    def published(self):
        return group(summary_row(0), [career_row(0)], [match_row("1", 0), match_row("2", 0)])

    def carried(self):
        return group(summary_row(6), [career_row(6)], [match_row("1", 4), match_row("2", 2)])

    def test_clean_players_pass(self):
        self.assertEqual(self.problems(self.published(), self.carried(), False), [])
        fresh = group(summary_row(14, minutes="270", goals="3"), [career_row(14, minutes="270")],
                      [match_row("1", 4), match_row("2", 2), match_row("3", 8)])
        self.assertEqual(self.problems(self.published(), fresh, True), [])

    def test_no_gain(self):
        self.assertIn("aucun gain", " ".join(self.problems(self.published(), self.published(), True)))

    def test_minutes_must_not_drop(self):
        new = group(summary_row(6, minutes="90"), [career_row(6)])
        self.assertIn("minutes en baisse", " ".join(self.problems(self.published(), new, True)))

    def test_total_must_equal_the_career_rows(self):
        new = group(summary_row(6), [career_row(4)])
        self.assertIn("somme des lignes carrière", " ".join(self.problems(self.published(), new, True)))

    def test_no_career_row_may_disappear(self):
        old = group(summary_row(0), [career_row(0), career_row(0, club="7")])
        new = group(summary_row(6), [career_row(6)])
        self.assertIn("lignes carrière ont disparu", " ".join(self.problems(old, new, True)))

    def test_kept_shots_must_be_the_reference_ones(self):
        new = group(summary_row(7), [career_row(7)], [match_row("1", 4), match_row("2", 3)])
        self.assertIn("différents de la référence", " ".join(self.problems(self.published(), new, False)))

    def test_kept_shots_must_not_change_anything_else(self):
        new = self.carried()
        new["summary"]["1"][0]["career_goals"] = "9"
        self.assertIn("d'autres colonnes", " ".join(self.problems(self.published(), new, False)))
        new = self.carried()
        new["career"]["1"][0]["minutes"] = "1"
        self.assertIn("lignes carrière modifiées", " ".join(self.problems(self.published(), new, False)))
        new = self.carried()
        new["matches"]["1"] = new["matches"]["1"][:1]
        self.assertIn("lignes matchs modifiées", " ".join(self.problems(self.published(), new, False)))


class MainTest(RepairTestCase):
    def argv(self, *extra):
        return ["--data-root", str(self.data_root), "--baseline-dir", str(self.reference), "--reference", REFERENCE,
                "--report", str(self.out / "bilan.json"), "--summary", str(self.out / "bilan.md"), *extra]

    def call(self, *extra, **injected):
        with contextlib.redirect_stderr(io.StringIO()):
            return repair.main(self.argv(*extra), log=lambda line: None, **injected)

    def test_simulation_report_and_summary(self):
        self.assertEqual(self.call("--no-refetch"), 0)
        report = json.loads((self.out / "bilan.json").read_text())
        self.assertEqual((report["mode"], report["totals"]["lost"], report["totals"]["silent"]), ("simulation", 3, 0))
        self.assertIn(report["plan_code"], (self.out / "bilan.md").read_text())

    def test_exit_codes(self):
        self.call("--no-refetch")
        code = json.loads((self.out / "bilan.json").read_text())["plan_code"]
        self.assertEqual(self.call("--no-refetch", "--confirmation", "RATTRAPAGE-0000000000"),
                         repair.EXIT_CONFIRMATION)
        self.assertEqual(self.call("--no-refetch", "--leagues", "nope"), repair.EXIT_ERROR)
        self.assertEqual(self.call("--no-refetch", "--confirmation", code), 0)
        report = json.loads((self.out / "bilan.json").read_text())
        self.assertEqual(sorted(report["changed_leagues"]), ["xx1", "yy1"])
        refused = FakeSource({"1": FRESH}, blocked=True)
        self.assertEqual(self.main_refetch(refused), repair.EXIT_BLOCKED)

    def main_refetch(self, source, gate=lambda: None):
        write_league(self.folder, "xx1", {"1": EMPTY, "2": GOOD, "3": EMPTY, "4": EMPTY})
        write_league(self.folder, "yy1", {"5": EMPTY, "6": GOOD})
        self.call()
        code = json.loads((self.out / "bilan.json").read_text())["plan_code"]
        return self.call("--confirmation", code, source=source, gate=gate)

    def test_budget_exit_code_and_report_carry_the_reason(self):
        self.assertEqual(self.main_refetch(FakeSource(exhausted=True)), repair.EXIT_BUDGET)
        self.assertIn("épuisé", json.loads((self.out / "bilan.json").read_text())["error"])

    def test_unexpected_error_still_produces_a_report(self):
        def boom():
            raise ValueError("inattendu")

        self.assertEqual(self.main_refetch(FakeSource(), gate=boom), repair.EXIT_ERROR)
        self.assertIn("ValueError", json.loads((self.out / "bilan.json").read_text())["error"])


class HelpersTest(unittest.TestCase):
    def test_exit_codes_follow_the_collection_contract(self):
        # scrape-weekly ne relance jamais un 75 dans un nouveau processus : ce code doit rester celui de la collecte.
        self.assertEqual((repair.EXIT_BLOCKED, repair.EXIT_BUDGET), (scraper.BLOCKED_EXIT_CODE, scraper.BUDGET_EXIT_CODE))
        self.assertEqual((repair.EXIT_BLOCKED, repair.EXIT_BUDGET), (75, 76))

    def test_splice_keeps_the_order_of_the_file(self):
        rows = [{"player_id": pid, "n": i} for i, pid in enumerate("aabbcab")]
        result = repair.splice(rows, {"b": [{"player_id": "b", "n": "x"}], "z": [{"player_id": "z", "n": "end"}]})
        self.assertEqual([(r["player_id"], r["n"]) for r in result],
                         [("a", 0), ("a", 1), ("b", "x"), ("c", 4), ("a", 5), ("z", "end")])

    def test_meta_comes_from_the_published_summary(self):
        row = {"player_id": "9", "player_name": "N", "current_team_id": "1", "current_team_name": "T",
               "current_position": "P", "current_age": "30", "nationality": "X", "shirt_number": "4"}
        self.assertEqual(repair.meta_from_summary([row]),
                         {"9": {"player_name": "N", "team_id": "1", "team_name": "T", "position": "P", "age": "30",
                                "nationality": "X", "shirt_number": "4"}})

    def test_serialize_matches_the_collection_writer(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            summary = aggregate("1", GOOD)[0]
            scraper.write_csv(f"{folder}/a.csv", [summary], scraper.SUMMARY_COLS)
            self.assertEqual(repair.serialize(scraper.SUMMARY_COLS, [summary]), Path(f"{folder}/a.csv").read_bytes())


class SourceTest(unittest.TestCase):
    """Le vrai wrapper, sans réseau : cadence, refus et plafonds viennent de tm_player_career."""

    def setUp(self):
        for name in ("_blocked", "_budget_expired"):
            getattr(scraper, name).clear()
            self.addCleanup(getattr(scraper, name).clear)
        self.addCleanup(setattr, scraper, "_deadline", None)

    def test_start_sets_the_deadline_and_a_refused_session_marks_the_source_blocked(self):
        source = repair.Source(max_requests=5, budget_seconds=60)
        with patch.object(scraper.tm_waf, "warm_up") as warm_up:
            source.start()
        warm_up.assert_called_once()
        self.assertIsNotNone(scraper._deadline)
        self.assertFalse(source.blocked)
        with patch.object(scraper.tm_waf, "warm_up", side_effect=scraper.tm_waf.AccessRefused("refus")):
            repair.Source().start()
            source = repair.Source()
            source.start()
        self.assertTrue(source.blocked)
        self.assertTrue(source.stop())

    def test_requests_are_counted_and_capped(self):
        source = repair.Source(max_requests=2, budget_seconds=60)
        scraper._deadline = None
        with patch.object(scraper, "refetch_player", return_value=("s", [], [], {})) as refetch:
            fetch = source.refetcher({})
            self.assertEqual([fetch("1"), fetch("2")], [("s", [], [], {})] * 2)
            self.assertFalse(source.exhausted)
            self.assertIsNone(fetch("3"))
        self.assertEqual((refetch.call_count, source.requests, source.exhausted), (2, 2, True))

    def test_blocked_source_stops_without_request(self):
        source = repair.Source()
        scraper._blocked.set()
        with patch.object(scraper, "refetch_player") as refetch:
            self.assertIsNone(source.refetcher({})("1"))
        refetch.assert_not_called()


class AccessGateTest(unittest.TestCase):
    class Store:
        def __init__(self, *states):
            self.states = states

        def inventory(self):
            return [(index, state) for index, state in enumerate(self.states)]

    def test_unreconciled_access_blocks(self):
        def refuse():
            raise RuntimeError("Historical Transfermarkt refusal is not reconciled")

        with self.assertRaisesRegex(repair.RepairError, "not reconciled"):
            repair.check_source_allowed(self.Store(), clearance=refuse)

    def test_suspended_or_held_campaign_blocks(self):
        for state in ({"status": "suspended"}, {"status": "active", "access_hold": {"reason": "captcha"}}):
            with self.assertRaisesRegex(repair.RepairError, "suspendue"):
                repair.check_source_allowed(self.Store({"status": "complete"}, state), clearance=lambda: None)

    def test_clear_state_passes(self):
        repair.check_source_allowed(self.Store({"status": "complete"}, {"status": "active"}), clearance=lambda: None)

    def test_the_real_clearance_file_is_reconciled(self):
        repair.check_source_allowed(self.Store(), clearance=None)


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_manual_only_and_serialised_with_the_collection(self):
        self.assertRegex(self.text, r"(?m)^on:\n  workflow_dispatch:")
        for trigger in ("schedule:", "push:", "pull_request", "workflow_run", "repository_dispatch"):
            self.assertNotIn(trigger, self.text)
        self.assertRegex(self.text, r"(?m)^concurrency:\n  group: scrape-weekly\n  cancel-in-progress: false")

    def test_inputs_never_reach_a_shell_script_directly(self):
        in_script, offenders = False, []
        for line in self.text.splitlines():
            stripped = line.strip()
            if re.match(r"run:\s*\|", stripped):
                in_script, indent = True, len(line) - len(line.lstrip())
                continue
            if in_script and stripped and len(line) - len(line.lstrip()) <= indent:
                in_script = False
            if in_script and "${{" in line:
                offenders.append(line.strip())
        self.assertEqual(offenders, [])

    def test_every_write_is_behind_the_confirmation(self):
        steps = re.split(r"(?m)^      - ", self.text)
        for step in steps:
            if "git push" in step or "git commit" in step or "make_current_season" in step or "playwright install" in step:
                self.assertIn("inputs.confirmation != ''", step)
        self.assertEqual(self.text.count("git push"), 1)
        self.assertIn("git push origin HEAD:main", self.text)

    def test_reference_is_an_exact_commit_and_confirmation_a_plan_code(self):
        self.assertIn("^[0-9a-f]{40}$", self.text)
        self.assertIn("^RATTRAPAGE-[0-9A-F]{10}$", self.text)

    def test_the_source_is_only_contacted_with_the_collection_tools(self):
        self.assertIn("tm_shots_repair.py", self.text)
        self.assertNotIn("TM_PAUSE", self.text)                  # cadence : celle de la collecte, jamais plus rapide
        self.assertNotIn("curl", self.text)

    def test_only_the_expected_files_can_be_committed(self):
        self.assertIn("git diff --cached --name-only", self.text)
        self.assertIn("hors périmètre", self.text)


if __name__ == "__main__":
    unittest.main()
