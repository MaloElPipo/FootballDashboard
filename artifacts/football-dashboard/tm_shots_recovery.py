"""Tirs disparus de la fiche d'un joueur : la relire, sinon garder la dernière valeur connue.

Constat de la semaine 52 de 2026 : chaque semaine, quelques dizaines de joueurs reçoivent de
Transfermarkt une fiche valide mais sans aucune statistique de tirs. La collecte l'acceptait et
publiait 0 tir et 0 tir cadré sur toute la carrière, alors que les minutes et les buts n'avaient pas
bougé. Le trou se refermait seul une semaine plus tard, au hasard.

Deux sortes de suspects sont relus, TM_SHOTS_RETRIES fois au plus (2 par défaut, 0 pour ne pas relire) :
  - tirs perdus : l'export précédent de la ligue avait des tirs, la nouvelle fiche n'en a aucun et ses
    minutes n'ont pas baissé (sa carrière n'a pas été amputée) ;
  - tirs muets : aucun tir sur des milliers de minutes jouées dans des compétitions où presque tous les
    autres joueurs de la ligue en ont. Ce sont les fiches déjà vides dans l'export précédent, que la
    comparaison avec lui ne peut pas voir.
Si les tirs manquent toujours, un joueur « perdu » garde ceux de l'export précédent, pour son total, ses
lignes saison-compétition-club et ses matchs déjà connus : jamais un 0 à la place d'une valeur connue.
Un joueur « muet » n'a rien à garder ; il est seulement signalé. Le compte rendu part dans le journal
(TM_SHOTS) et dans collection.json (shots_recovery).

Ce module ne fait aucune requête : la relecture, l'enregistrement du point de reprise et l'arrêt
(refus de la source, budget épuisé) lui sont fournis par le collecteur.
"""
import csv
import os
from collections import defaultdict
from pathlib import Path

DEFAULT_RETRIES = 2
MAX_RETRIES = 5
MAX_REFETCH = 100    # au-delà, c'est la source qui est en cause, pas quelques fiches : on ne la sollicite pas plus
MAX_LISTED = 50      # joueurs nommés dans collection.json
SUMMARY_SHOTS = ("career_shots_total", "career_shots_on_goal")
CAREER_SHOTS = ("shots_total", "shots_on_goal")
MATCH_SHOTS = ("shots_total", "shots_on_goal", "shots_off_goal", "shots_blocked")
CAREER_KEY = ("season", "competition_id", "club_id", "is_national_team")
# « Tirs muets » : une compétition-saison compte si au moins PEER_LINES lignes de joueurs y ont joué
# PEER_PLAYED matchs et si PEER_SHARE d'entre elles ont des tirs ; il faut PEER_MINUTES minutes sans
# un seul tir dans ces compétitions (30 matchs complets) pour être signalé. Gardiens exclus.
PEER_PLAYED = 3
PEER_LINES = 30
PEER_SHARE = 0.7
PEER_MINUTES = 2700
KEEPER_WORDS = ("goal", "keeper")


def _int(value):
    """None, vide ou non numérique : 0, comme tm_player_career._safe_int."""
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return 0


def _text(value):
    return "" if value is None else str(value)


def _key(row, columns):
    # Le CSV relu donne du texte, les lignes agrégées des entiers et des booléens.
    return tuple(_text(row.get(column)) for column in columns)


def retries():
    try:
        value = int(os.environ.get("TM_SHOTS_RETRIES", DEFAULT_RETRIES))
    except ValueError:
        return DEFAULT_RETRIES
    return value if 0 <= value <= MAX_RETRIES else DEFAULT_RETRIES


def shots_lost(old, new):
    """Les tirs du joueur ont-ils disparu sans que sa carrière ait baissé ?

    old : ligne du fichier joueurs précédent (texte, ou None) ; new : ligne agrégée de cette collecte.
    """
    return (bool(old)
            and _int(old.get("career_shots_total")) > 0
            and _int(new.get("career_shots_total")) == 0
            and _int(new.get("career_minutes")) >= _int(old.get("career_minutes")))


def silent_players(summary, career):
    """Joueurs sans aucun tir là où leurs pairs de la ligue en ont, sans avoir besoin d'historique."""
    groups = defaultdict(lambda: [0, 0])      # (compétition, saison) -> [lignes, lignes avec tirs]
    for row in career:
        if _int(row.get("matches_played")) >= PEER_PLAYED:
            group = groups[_key(row, ("competition_id", "season"))]
            group[0] += 1
            group[1] += _int(row.get("shots_total")) > 0
    covered = {key for key, (lines, with_shots) in groups.items()
               if lines >= PEER_LINES and with_shots >= PEER_SHARE * lines}
    minutes, shots = defaultdict(int), defaultdict(int)
    for row in career:
        if _key(row, ("competition_id", "season")) in covered:
            minutes[row.get("player_id")] += _int(row.get("minutes"))
            shots[row.get("player_id")] += _int(row.get("shots_total"))
    return {row.get("player_id") for row in summary
            if minutes[row.get("player_id")] >= PEER_MINUTES and shots[row.get("player_id")] == 0
            and not any(word in _text(row.get("current_position")).lower() for word in KEEPER_WORDS)}


def _read(path):
    try:
        with open(path, newline="", encoding="utf-8") as stream:
            return list(csv.DictReader(stream))
    except (OSError, ValueError, csv.Error):
        return []


class Baseline:
    """Export précédent d'une ligue, seule référence des tirs connus.

    Le fichier joueurs sert à repérer les suspects ; les deux autres ne sont lus que s'il faut
    garder des valeurs connues.
    """

    def __init__(self, folder, label):
        self.folder, self.label = Path(folder), label
        self.summary = {row["player_id"]: row
                        for row in _read(self.folder / f"{label}_summary.csv") if row.get("player_id")}
        self._career = None
        self._matches = None

    def career(self, pid):
        if self._career is None:
            self._career = defaultdict(dict)
            for row in _read(self.folder / f"{self.label}_career.csv"):
                self._career[row.get("player_id")][_key(row, CAREER_KEY)] = row
        return self._career.get(pid, {})

    def matches(self, pid):
        if self._matches is None:
            self._matches = defaultdict(dict)
            for row in _read(self.folder / f"{self.label}_matches.csv"):
                self._matches[row.get("player_id")][_text(row.get("game_id"))] = row
        return self._matches.get(pid, {})


def carry_forward(baseline, pid, summary, career, matches):
    """Remet dans les lignes d'un joueur les tirs de l'export précédent, sur place.

    Les lignes qui n'existaient pas encore (nouveau club, nouveau match) restent à 0 : on ne
    connaît pas leurs tirs.
    """
    previous = baseline.summary[pid]
    for column in SUMMARY_SHOTS:
        summary[column] = _int(previous.get(column))
    known = baseline.career(pid)
    for row in career:
        old = known.get(_key(row, CAREER_KEY))
        if old:
            for column in CAREER_SHOTS:
                row[column] = _int(old.get(column))
    games = baseline.matches(pid)
    for row in matches:
        old = games.get(_text(row.get("game_id")))
        if old:
            for column in MATCH_SHOTS:
                row[column] = _int(old.get(column))


def recover(summary, career, matches, baseline, refetch, keep, stop, tries=DEFAULT_RETRIES):
    """Traite les joueurs dont les tirs ont disparu ou manquent. Modifie les trois listes sur place.

    refetch(pid) -> (ligne joueurs, lignes carrière, lignes matchs, réponse) ou None si la relecture échoue
    keep(pid, réponse)  enregistre la réponse relue comme point de reprise
    stop() -> bool      vrai si la source a refusé ou si le budget de la collecte est épuisé

    Retourne le compte rendu : suspects, recovered (tirs retrouvés à la relecture), carried (dernière
    valeur connue gardée) et unresolved (muets sans rien à garder), avec leurs identifiants (MAX_LISTED).
    retried est faux quand il y a trop de suspects pour solliciter la source (MAX_REFETCH) ou aucune
    relecture permise.
    """
    by_id = {row.get("player_id"): row for row in summary}
    known = baseline.summary if baseline is not None else {}
    lost = {pid for pid, row in by_id.items() if shots_lost(known.get(pid), row)}
    waiting = sorted(lost | silent_players(summary, career))
    retried = bool(tries) and 0 < len(waiting) <= MAX_REFETCH
    report = {"suspects": len(waiting), "retried": retried, "recovered": 0, "carried": 0,
              "unresolved": 0, "carried_ids": [], "unresolved_ids": []}
    if not waiting:
        return report
    fresh = {}
    for _ in range(tries if retried else 0):
        left = []
        for index, pid in enumerate(waiting):
            if stop():
                left.extend(waiting[index:])
                break
            got = refetch(pid)
            if got is not None and _int(got[0].get("career_shots_total")) > 0:
                keep(pid, got[3])
                fresh[pid] = got[:3]
            else:
                left.append(pid)
        waiting = left
        if not waiting or stop():
            break
    if fresh:
        summary[:] = [fresh[row["player_id"]][0] if row.get("player_id") in fresh else row for row in summary]
        career[:] = ([row for row in career if row.get("player_id") not in fresh]
                     + [row for pid in sorted(fresh) for row in fresh[pid][1]])
        matches[:] = ([row for row in matches if row.get("player_id") not in fresh]
                      + [row for pid in sorted(fresh) for row in fresh[pid][2]])
    carried = [pid for pid in waiting if pid in lost]
    if carried:
        pending = set(carried)
        own_career, own_matches = defaultdict(list), defaultdict(list)
        for row in career:
            if row.get("player_id") in pending:
                own_career[row["player_id"]].append(row)
        for row in matches:
            if row.get("player_id") in pending:
                own_matches[row["player_id"]].append(row)
        for pid in carried:
            carry_forward(baseline, pid, by_id[pid], own_career[pid], own_matches[pid])
    unresolved = [pid for pid in waiting if pid not in lost]
    report.update(recovered=len(fresh), carried=len(carried), unresolved=len(unresolved),
                  carried_ids=carried[:MAX_LISTED], unresolved_ids=unresolved[:MAX_LISTED])
    return report
