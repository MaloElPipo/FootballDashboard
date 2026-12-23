"""Rattrapage ciblé des tirs perdus dans des exports DÉJÀ publiés.

Le correctif de tm_shots_recovery protège les collectes à venir. Les ligues collectées avant lui
(semaine 52 de 2026 : 98 joueurs dans les 51 premières ligues, 5 dans les 12 suivantes) ont publié des
joueurs à 0 tir alors que l'export de la semaine précédente en avait. Ce module les rattrape sans refaire
une seule collecte de ligue : il ne touche qu'aux lignes de ces joueurs.

  1. Référence : l'export de la semaine précédente (dossier tm_career d'un commit de main).
  2. Plan : par ligue, les joueurs « perdus » (la référence avait des tirs, l'export publié n'en a plus,
     ses minutes n'ont pas baissé) et « muets » (voir tm_shots_recovery). Hors ligne, sans requête.
  3. Simulation par défaut : le plan, son code RATTRAPAGE-… et rien d'autre. L'application exige ce code,
     recopié de la simulation : on n'applique que ce qui a été examiné, sur les fichiers examinés.
  4. Application : relecture des fiches chez la source (une seule file de requêtes, cadence la plus lente
     de la collecte, un refus arrête tout), sinon reprise des tirs de la référence (tm_shots_recovery.recover).
     Chaque joueur corrigé est vérifié contre ses lignes d'origine AVANT la moindre écriture ; un joueur qui
     ne passe pas la vérification reste tel qu'il est publié et figure au bilan sous « refusés ».
  5. Écriture par ligue, atomique (career_export_transaction), puis collection.json : empreintes
     recalculées et compte rendu dans last_success.shots_repair. La date de collecte ne change pas.

La saison courante (tm_career_current) et les archives publiques se refont par les étapes habituelles :
scripts/make_current_season.py, puis « Reconstruction seule » de scrape-weekly.

Un refus de la source (code 75), un budget épuisé (76), une file suspendue ou un accès non réconcilié
arrêtent le rattrapage sans rien écrire. En simulation, aucune requête et aucune écriture.
"""
import argparse
import csv
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from career_export_transaction import export_transaction
from collection_metadata import collection_evidence, fingerprints, read_metadata, write_metadata
from tm_shots_recovery import (CAREER_KEY, CAREER_SHOTS, MATCH_SHOTS, SUMMARY_SHOTS, Baseline, recover, retries,
                               shots_lost, silent_players)

DATA_KINDS = ("summary", "career", "matches")
DEFAULT_MAX_LOST = 150        # au-delà, la référence est presque sûrement la mauvaise : on s'arrête
DEFAULT_MAX_REQUESTS = 300    # plafond de requêtes vers la source pour tout le rattrapage
DEFAULT_BUDGET_SECONDS = 1500
MAX_LISTED = 50
EXIT_ERROR = 1
EXIT_CONFIRMATION = 2
EXIT_BLOCKED = 75             # même contrat que tm_player_career.BLOCKED_EXIT_CODE : ne jamais réessayer seul
EXIT_BUDGET = 76              # même contrat que tm_player_career.BUDGET_EXIT_CODE


class RepairError(RuntimeError):
    """Le rattrapage s'arrête sans rien écrire."""


class ConfirmationError(RepairError):
    """La confirmation ne correspond pas au plan actuel."""


class SourceBlocked(RepairError):
    """La source a refusé : arrêt global, aucun fichier modifié."""


class BudgetExhausted(RepairError):
    """Temps ou nombre de requêtes épuisé avant la fin : aucun fichier modifié."""


def _text(value):
    return "" if value is None else str(value)


def _number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return 0


# ---------------------------------------------------------------------------------------------------
# Fichiers
# ---------------------------------------------------------------------------------------------------
def read_csv(path):
    with open(path, newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        return list(reader.fieldnames or []), list(reader)


def serialize(header, rows):
    """Octets d'un CSV écrit comme le fait la collecte (tm_player_career.write_csv)."""
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=header, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode("utf-8")


def league_codes(folder, wanted=()):
    found = sorted(path.name[:-len("_summary.csv")] for path in Path(folder).glob("*_summary.csv"))
    unknown = sorted(set(wanted) - set(found))
    if unknown:
        raise RepairError(f"Ligue(s) inconnue(s) dans {folder} : " + ", ".join(unknown))
    return [code for code in found if not wanted or code in wanted]


def load_league(code, folder):
    headers, rows = {}, {}
    for kind in DATA_KINDS:
        headers[kind], rows[kind] = read_csv(Path(folder) / f"{code}_{kind}.csv")
    return headers, rows


def check_roundtrip(code, folder):
    """Relire puis réécrire doit redonner les mêmes octets : sinon le rattrapage changerait autre chose."""
    for kind in DATA_KINDS:
        path = Path(folder) / f"{code}_{kind}.csv"
        header, rows = read_csv(path)
        if serialize(header, rows) != path.read_bytes():
            raise RepairError(f"{path.name} : la réécriture ne redonne pas les mêmes octets, rattrapage refusé")


# ---------------------------------------------------------------------------------------------------
# Plan (hors ligne)
# ---------------------------------------------------------------------------------------------------
def find_suspects(code, folder, baseline_dir):
    """Joueurs d'une ligue à rattraper, selon les mêmes règles que la collecte."""
    _, summary = read_csv(Path(folder) / f"{code}_summary.csv")
    _, career = read_csv(Path(folder) / f"{code}_career.csv")
    baseline = Baseline(baseline_dir, code)
    lost = sorted({row["player_id"] for row in summary
                   if row.get("player_id") and shots_lost(baseline.summary.get(row["player_id"]), row)})
    silent = sorted((silent_players(summary, career) - set(lost)) - {None, ""})
    names = {row.get("player_id"): row.get("player_name", "") for row in summary}
    return {"reference": bool(baseline.summary), "lost": lost, "silent": silent,
            "players": {pid: {"name": names.get(pid, ""),
                              "reference_shots": _number(baseline.summary[pid].get("career_shots_total"))
                              if pid in baseline.summary else None}
                        for pid in lost + silent}}


def make_plan(folder, baseline_dir, leagues=()):
    plan = {}
    for code in league_codes(folder, leagues):
        suspects = find_suspects(code, folder, baseline_dir)
        if suspects["lost"] or suspects["silent"]:
            plan[code] = suspects
    return plan


def plan_code(reference, refetch, plan, folder):
    """Empreinte du plan : ce qui est appliqué est exactement ce qui a été examiné en simulation.

    Elle lie la référence, le mode (avec ou sans requête), les suspects et les fichiers des ligues
    concernées : si l'un d'eux change entre la simulation et l'application, le code ne correspond plus.
    """
    body = json.dumps({"reference": reference, "refetch": bool(refetch),
                       "leagues": {code: [item["lost"], item["silent"], fingerprints(folder, code)]
                                   for code, item in sorted(plan.items())}},
                      sort_keys=True, separators=(",", ":"))
    return "RATTRAPAGE-" + hashlib.sha256(body.encode("utf-8")).hexdigest()[:10].upper()


# ---------------------------------------------------------------------------------------------------
# Correction d'une ligue (en mémoire, puis préparée hors du dossier de données)
# ---------------------------------------------------------------------------------------------------
def meta_from_summary(summary):
    """Métadonnées de relecture : celles déjà publiées, pour que seules les statistiques puissent changer."""
    return {row["player_id"]: {"player_name": row.get("player_name", ""), "team_id": row.get("current_team_id", ""),
                               "team_name": row.get("current_team_name", ""),
                               "position": row.get("current_position", ""), "age": row.get("current_age", ""),
                               "nationality": row.get("nationality", ""),
                               "shirt_number": row.get("shirt_number", "")}
            for row in summary if row.get("player_id")}


def by_player(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row.get("player_id")].append(row)
    return groups


def changed_players(old, new, headers):
    """Joueurs dont au moins une ligne diffère (colonnes de l'en-tête seulement, ordre des lignes ignoré)."""
    changed = set()
    for kind in DATA_KINDS:
        def digest(rows):
            return {pid: sorted(tuple(_text(row.get(column)) for column in headers[kind]) for row in items)
                    for pid, items in by_player(rows).items()}
        before, after = digest(old[kind]), digest(new[kind])
        changed |= {pid for pid in before.keys() | after.keys() if before.get(pid) != after.get(pid)}
    return changed


def _differing(old, new):
    return {key for key in set(old) | set(new) if _text(old.get(key)) != _text(new.get(key))}


def verify_player(pid, old, new, baseline, fetched):
    """Anomalies d'un joueur corrigé ; vide si ses nouvelles lignes peuvent remplacer les anciennes.

    old / new : {fichier: {player_id: [lignes]}}.
    """
    was, now = old["summary"][pid][0], new["summary"][pid][0]
    problems = []
    before, after = _number(was.get("career_shots_total")), _number(now.get("career_shots_total"))
    if after <= before:
        problems.append(f"tirs {before} -> {after}, aucun gain")
    if _number(now.get("career_minutes")) < _number(was.get("career_minutes")):
        problems.append(f"minutes en baisse ({was.get('career_minutes')} -> {now.get('career_minutes')})")
    old_career, new_career = old["career"].get(pid, []), new["career"].get(pid, [])
    if sum(_number(row.get("shots_total")) for row in new_career) != after:
        problems.append("le total ne correspond pas à la somme des lignes carrière")

    def keys(rows):
        return {tuple(_text(row.get(column)) for column in CAREER_KEY) for row in rows}

    if not keys(old_career) <= keys(new_career):
        problems.append("des lignes carrière ont disparu")
    if not fetched:
        known = baseline.summary.get(pid)
        if not known or _number(known.get("career_shots_total")) != after:
            problems.append("tirs gardés différents de la référence")
        if not _differing(was, now) <= set(SUMMARY_SHOTS):
            problems.append("d'autres colonnes que les tirs ont changé")
        for rows_before, rows_after, columns, label in (
                (old_career, new_career, CAREER_SHOTS, "carrière"),
                (old["matches"].get(pid, []), new["matches"].get(pid, []), MATCH_SHOTS, "matchs")):
            if len(rows_before) != len(rows_after) or any(
                    not _differing(a, b) <= set(columns) for a, b in zip(rows_before, rows_after)):
                problems.append(f"lignes {label} modifiées au-delà des tirs")
    return problems


def splice(rows, replacements):
    """Remplace les lignes d'un joueur à la place de sa première ligne : l'ordre du fichier ne bouge pas."""
    result, placed = [], set()
    for row in rows:
        pid = row.get("player_id")
        if pid in replacements:
            if pid not in placed:
                result.extend(replacements[pid])
                placed.add(pid)
            continue
        result.append(row)
    for pid, extra in replacements.items():
        if pid not in placed:
            result.extend(extra)
    return result


def repair_league(code, folder, baseline_dir, stage, suspects, refetch, stop, tries):
    """Calcule la ligue corrigée ; prépare ses fichiers dans stage/<ligue>/ s'il y a des changements.

    Ne modifie ni le dossier de données ni la référence. Retourne le compte rendu de la ligue.
    """
    headers, old = load_league(code, folder)
    new = {kind: [dict(row) for row in old[kind]] for kind in DATA_KINDS}
    baseline = Baseline(baseline_dir, code)
    fetched = set()

    def tracked(pid):
        got = refetch(pid)
        if got is not None and _number(got[0].get("career_shots_total")) > 0:
            fetched.add(pid)
        return got

    report = recover(new["summary"], new["career"], new["matches"], baseline, refetch=tracked,
                     keep=lambda pid, data: None, stop=stop, tries=tries)
    changed = changed_players(old, new, headers)
    outside = changed - set(suspects)
    if outside:
        raise RepairError(f"{code} : {len(outside)} joueur(s) modifié(s) hors suspects : {sorted(outside)[:5]}")
    old_groups = {kind: by_player(old[kind]) for kind in DATA_KINDS}
    new_groups = {kind: by_player(new[kind]) for kind in DATA_KINDS}
    accepted, rejected = [], {}
    for pid in sorted(changed):
        problems = verify_player(pid, old_groups, new_groups, baseline, pid in fetched)
        if problems:
            rejected[pid] = problems
        else:
            accepted.append(pid)
    carried = [pid for pid in accepted if pid not in fetched]
    result = {"suspects": report["suspects"], "recovered": len(accepted) - len(carried), "carried": len(carried),
              "unresolved": report["unresolved"], "rejected": len(rejected),
              "carried_ids": carried[:MAX_LISTED], "unresolved_ids": report["unresolved_ids"],
              "rejected_ids": sorted(rejected)[:MAX_LISTED],
              "rejected_reasons": {pid: rejected[pid] for pid in sorted(rejected)[:MAX_LISTED]},
              "changed_players": len(accepted), "files": []}
    if accepted:
        target = Path(stage) / code
        target.mkdir(parents=True)
        for kind in DATA_KINDS:
            final = splice(old[kind], {pid: new_groups[kind].get(pid, []) for pid in accepted})
            name = f"{code}_{kind}.csv"
            (target / name).write_bytes(serialize(headers[kind], final))
            result["files"].append(name)
    return result


def record_evidence(folder, code, reference, result, now):
    """Empreintes recalculées et compte rendu dans collection.json ; la preuve de collecte reste valide."""
    data = read_metadata(folder, code)
    success = data.get("last_success")
    if not isinstance(success, dict):
        raise RepairError(f"{code} : aucune preuve de collecte à compléter")
    success["sha256"] = fingerprints(folder, code)
    success["shots_repair"] = {
        "at": now.isoformat(), "reference": reference,
        **{key: result[key] for key in ("suspects", "recovered", "carried", "unresolved", "rejected",
                                        "carried_ids", "unresolved_ids", "rejected_ids", "changed_players")}}
    write_metadata(folder, code, data)
    if collection_evidence(folder, code)[0] is None:
        raise RepairError(f"{code} : la preuve de collecte n'est plus valable après le rattrapage")


def commit_league(code, folder, stage, reference, result, now):
    staged = sorted(path.name for path in (Path(stage) / code).iterdir())

    def prepare(directory):
        for name in staged:
            shutil.copyfile(Path(stage) / code / name, Path(directory) / name)

    with export_transaction(folder, code) as transaction:
        transaction.write(prepare, preserve_unwritten=True)     # competitions_seen reste tel quel
    record_evidence(folder, code, reference, result, now)


# ---------------------------------------------------------------------------------------------------
# Source (seul endroit qui parle à Transfermarkt)
# ---------------------------------------------------------------------------------------------------
def check_source_allowed(store=None, clearance=None):
    """Mêmes garde-fous que la collecte : accès réconcilié, aucune file suspendue ni sous blocage."""
    from scripts.collection_queue import require_access_clearance
    try:
        (clearance or require_access_clearance)()
    except RuntimeError as error:
        raise RepairError(str(error)) from error
    if store is None:
        from tm_collection_queue import GitHubStore
        store = GitHubStore()
    for _, state in store.inventory():
        if state["status"] == "suspended" or state.get("access_hold"):
            raise RepairError("Une campagne est suspendue ou sous blocage d'accès : aucune requête vers la "
                              "source avant réconciliation par un opérateur")


class Source:
    """Relectures de fiches avec les outils de la collecte : même détection de refus, même pause entre
    requêtes, par défaut la plus lente de la collecte (0,8 requête/s, palier 0). Un seul flux."""

    def __init__(self, max_requests=DEFAULT_MAX_REQUESTS, budget_seconds=DEFAULT_BUDGET_SECONDS):
        import tm_player_career
        self.tool, self.max_requests, self.budget_seconds = tm_player_career, max_requests, budget_seconds
        self.requests, self.capped = 0, False

    @property
    def blocked(self):
        return self.tool._blocked.is_set()

    @property
    def exhausted(self):
        return self.tool._budget_expired.is_set() or self.capped

    def start(self):
        self.tool._deadline = time.monotonic() + self.budget_seconds
        try:
            self.tool.tm_waf.warm_up(deadline=self.tool._deadline)
        except self.tool.tm_waf.AccessRefused:
            self.tool._blocked.set()

    def stop(self):
        if self.requests >= self.max_requests:
            self.capped = True
        return self.blocked or not self.tool._within_budget() or self.capped

    def refetcher(self, meta_by_id):
        def refetch(pid):
            if self.stop():
                return None
            self.requests += 1
            return self.tool.refetch_player(pid, meta_by_id)
        return refetch


# ---------------------------------------------------------------------------------------------------
# Déroulement
# ---------------------------------------------------------------------------------------------------
def render_summary(report):
    lines = [f"## Rattrapage des tirs perdus ({report['mode']})", "",
             f"Référence : `{report['reference']}`  ", f"Code du plan : `{report['plan_code']}`  ",
             "Relecture chez la source : " + ("oui" if report["refetch"] else "non (tirs de la référence seulement)"),
             "", "| Ligue | Perdus | Muets | Retrouvés | Gardés | Sans solution | Refusés | Joueurs corrigés |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for code, item in sorted(report["leagues"].items()):
        lines.append(f"| {code} | {len(item['lost'])} | {len(item['silent'])} | {item.get('recovered', '')} | "
                     f"{item.get('carried', '')} | {item.get('unresolved', '')} | {item.get('rejected', '')} | "
                     f"{item.get('changed_players', '')} |")
    totals = report["totals"]
    lines += ["", f"Total : {totals['lost']} perdus, {totals['silent']} muets dans {len(report['leagues'])} ligue(s)"
              + (f" ; {totals['recovered']} retrouvés, {totals['carried']} gardés, {totals['unresolved']} sans solution, "
                 f"{totals['rejected']} refusés, {report['requests']} requête(s)" if report["mode"] == "application" else "")]
    rejected = [(code, pid, reasons) for code, item in sorted(report["leagues"].items())
                for pid, reasons in item.get("rejected_reasons", {}).items()]
    if rejected:
        lines += ["", "Joueurs refusés (laissés tels que publiés) :"]
        lines += [f"- {code} {pid} : " + " ; ".join(reasons) for code, pid, reasons in rejected]
    if report.get("error"):
        lines += ["", f"**Arrêt : {report['error']}**"]
    return "\n".join(lines) + "\n"


def finish(report, report_path, summary_path):
    report["totals"] = {key: sum(len(item[key]) for item in report["leagues"].values()) for key in ("lost", "silent")}
    for key in ("recovered", "carried", "unresolved", "rejected", "changed_players"):
        report["totals"][key] = sum(item.get(key, 0) for item in report["leagues"].values())
    if report_path:
        Path(report_path).write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as stream:
            stream.write(render_summary(report))


def run(report, *, data_root, baseline_dir, reference, leagues=(), confirmation="", refetch=True,
        max_lost=DEFAULT_MAX_LOST, max_requests=DEFAULT_MAX_REQUESTS, budget_seconds=DEFAULT_BUDGET_SECONDS,
        source=None, gate=None, now=None, log=print):
    """Simulation (confirmation vide) ou application. Alimente report au fur et à mesure."""
    folder = Path(data_root) / "tm_career"
    now = now or datetime.now(timezone.utc)
    plan = make_plan(folder, baseline_dir, leagues)
    for code in plan:
        check_roundtrip(code, folder)
    code_plan = plan_code(reference, refetch, plan, folder)
    report.update(reference=reference, plan_code=code_plan, refetch=bool(refetch),
                  mode="application" if confirmation else "simulation", requests=0, changed_leagues=[],
                  leagues={code: {"lost": item["lost"], "silent": item["silent"], "reference": item["reference"],
                                  "players": item["players"]} for code, item in plan.items()})
    lost = sum(len(item["lost"]) for item in plan.values())
    log("TM_REPAIR_PLAN " + json.dumps({"plan_code": code_plan, "leagues": len(plan), "lost": lost,
                                        "silent": sum(len(item["silent"]) for item in plan.values())}))
    if lost > max_lost:
        raise RepairError(f"{lost} joueurs perdus pour un plafond de {max_lost} : la référence est probablement "
                          "la mauvaise, rien n'est fait")
    if not confirmation:
        log(f"Simulation : {len(plan)} ligue(s), {lost} joueur(s) perdus. Pour appliquer, recopier {code_plan}.")
        return 0
    if confirmation != code_plan:
        raise ConfirmationError(f"Confirmation « {confirmation} » différente du plan actuel ({code_plan}) : "
                                "relancer la simulation et recopier son code")
    if not plan:
        log("Rien à rattraper.")
        return 0
    if refetch:
        (gate or check_source_allowed)()
        source = source or Source(max_requests, budget_seconds)
        source.start()
        if source.blocked:
            raise SourceBlocked("La source a refusé l'accès dès l'ouverture de session : rien n'a été modifié")
    results = {}
    with tempfile.TemporaryDirectory() as stage:
        for code, suspects in plan.items():
            if refetch:
                _, summary = read_csv(folder / f"{code}_summary.csv")
                fetch, stop = source.refetcher(meta_from_summary(summary)), source.stop
            else:
                fetch, stop = (lambda pid: None), (lambda: False)
            results[code] = repair_league(code, folder, baseline_dir, stage,
                                          set(suspects["lost"]) | set(suspects["silent"]),
                                          fetch, stop, retries() if refetch else 0)
            report["leagues"][code].update(results[code])
            log("TM_REPAIR " + json.dumps({"league": code, **{key: value for key, value in results[code].items()
                                                              if key not in ("files", "rejected_reasons")}}))
            if refetch and (source.blocked or source.exhausted):
                break
        if refetch:
            report["requests"] = source.requests
            if source.blocked:
                raise SourceBlocked("La source a refusé l'accès : arrêt global, aucun fichier modifié")
            if source.exhausted:
                raise BudgetExhausted("Temps ou nombre de requêtes épuisé avant la fin : aucun fichier modifié")
        for code, result in results.items():
            if result["files"]:
                commit_league(code, folder, stage, reference, result, now)
                report["changed_leagues"].append(code)
    log(f"Rattrapage terminé : {len(report['changed_leagues'])} ligue(s) corrigée(s).")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-root", default="live/data", help="dossier contenant tm_career")
    parser.add_argument("--baseline-dir", required=True, help="dossier tm_career de l'export de référence")
    parser.add_argument("--reference", required=True, help="commit de la référence (traçabilité et code du plan)")
    parser.add_argument("--leagues", default="", help="codes séparés par des virgules ; vide = toutes")
    parser.add_argument("--confirmation", default="", help="vide = simulation ; sinon le code RATTRAPAGE-… du plan")
    parser.add_argument("--no-refetch", action="store_true", help="aucune requête : reprise des tirs de la référence seule")
    parser.add_argument("--max-lost", type=int, default=DEFAULT_MAX_LOST)
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS)
    parser.add_argument("--budget-seconds", type=int, default=DEFAULT_BUDGET_SECONDS)
    parser.add_argument("--report", default="", help="bilan JSON")
    parser.add_argument("--summary", default="", help="fichier Markdown à compléter (GITHUB_STEP_SUMMARY)")
    return parser


def main(argv=None, **injected):
    args = build_parser().parse_args(argv)
    wanted = tuple(code.strip().lower() for code in args.leagues.split(",") if code.strip())
    report = {"mode": "simulation", "reference": args.reference, "plan_code": "", "refetch": not args.no_refetch,
              "requests": 0, "changed_leagues": [], "leagues": {}}
    try:
        code = run(report, data_root=args.data_root, baseline_dir=args.baseline_dir, reference=args.reference,
                   leagues=wanted, confirmation=args.confirmation.strip(), refetch=not args.no_refetch,
                   max_lost=args.max_lost, max_requests=args.max_requests, budget_seconds=args.budget_seconds,
                   **injected)
    except ConfirmationError as error:
        report["error"], code = str(error), EXIT_CONFIRMATION
    except SourceBlocked as error:
        report["error"], code = str(error), EXIT_BLOCKED
    except BudgetExhausted as error:
        report["error"], code = str(error), EXIT_BUDGET
    except RepairError as error:
        report["error"], code = str(error), EXIT_ERROR
    except Exception as error:  # noqa: BLE001 - le bilan doit sortir même sur une erreur imprévue
        report["error"], code = f"{type(error).__name__}: {error}", EXIT_ERROR
    if "error" in report:
        print(f"::error title=Rattrapage des tirs::{report['error']}" if os.getenv("GITHUB_ACTIONS")
              else f"ERREUR : {report['error']}", file=sys.stderr, flush=True)
    finish(report, args.report, args.summary)
    return code


if __name__ == "__main__":
    sys.exit(main())
