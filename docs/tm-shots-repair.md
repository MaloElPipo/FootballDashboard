# Rattrapage des tirs perdus dans des exports déjà publiés

Le correctif de [tm-career-shots.md](tm-career-shots.md) protège les collectes **à venir**. Les ligues
collectées avant lui n'ont pas été corrigées : en semaine 52 de 2026, 103 joueurs de 21 ligues ont été
publiés à 0 tir alors que l'export de la semaine précédente (commit `344ec7a`) en avait (98 dans les 51
premières ligues, 5 dans les 12 suivantes). Ce rattrapage les corrige **sans refaire une seule collecte de
ligue** : il ne touche qu'aux lignes de ces joueurs.

Fichiers : `artifacts/football-dashboard/tm_shots_repair.py`, `.github/workflows/tm-shots-repair.yml`,
tests `tests/test_tm_shots_repair.py`.

## Principe

1. **Référence** : le dossier `tm_career` d'un commit de `main` (l'export de la semaine précédente). Le
   workflow le récupère par son SHA exact, en lecture seule, et refuse un commit qui n'est pas dans
   l'historique de `main`.
2. **Plan** (hors ligne) : par ligue, les joueurs *perdus* (la référence avait des tirs, l'export publié
   n'en a plus, ses minutes n'ont pas baissé) et *muets* (aucun tir sur des milliers de minutes là où leurs
   pairs en ont), selon les mêmes règles que la collecte.
3. **Simulation** (confirmation vide) : affiche le plan et son code `RATTRAPAGE-XXXXXXXXXX`. Aucune
   requête, aucune écriture. Le code lie la référence, le mode (avec ou sans relecture), les suspects et
   l'empreinte des fichiers des ligues concernées : si `main` bouge entre la simulation et l'application,
   il ne correspond plus et rien n'est fait.
4. **Application** (avec le code) :
   - relecture de la fiche de chaque suspect chez la source, avec les outils de la collecte : un seul flux,
     pause entre requêtes de la collecte (0,8 requête/s, palier le plus lent), détection de refus
     inchangée ; deux essais par joueur au plus ;
   - si la fiche reste sans tirs, reprise des tirs de la référence (total, lignes saison-compétition-club,
     matchs déjà connus) ;
   - **vérification de chaque joueur avant toute écriture** : ses tirs montent, ses minutes ne baissent pas,
     son total égale la somme de ses lignes carrière, aucune ligne carrière ne disparaît, et pour les tirs
     repris de la référence rien d'autre que les tirs ne change. Un joueur qui échoue reste tel qu'il est
     publié et figure sous « refusés » dans le bilan ;
   - écriture par ligue, atomique (`career_export_transaction`), `competitions_seen` intact ; l'ordre des
     lignes du fichier ne change pas ;
   - `collection.json` : empreintes recalculées (la preuve de collecte reste valable), compte rendu dans
     `last_success.shots_repair` ; la date de collecte ne bouge pas.
5. **Saison courante** : `scripts/make_current_season.py` sur les seules ligues corrigées.
6. **Enregistrement** : commit sur `main` après contrôle du périmètre (seuls les `*_summary/_career/_matches.csv`,
   `*_collection.json` et la saison courante des ligues corrigées peuvent changer).
7. **Publication** : étape à part, « Reconstruction seule » de `scrape-weekly` (`skip_scrape = true`), qui
   refait les deux archives de chaque ligue depuis `main` ; la garde de publication vérifie qu'aucune archive
   déjà publique ne disparaît.

Le workflow partage le verrou `scrape-weekly` : jamais en même temps qu'une collecte, de l'administration de
la file ou d'une reconstruction.

## Garde-fous

| Situation | Effet |
|---|---|
| Refus de la source (403, 405, 429, captcha) | arrêt global, **rien d'écrit**, code 75, jamais relancé seul |
| Budget de temps (25 min) ou de requêtes (300) épuisé | rien d'écrit, code 76 |
| Accès non réconcilié, campagne suspendue ou sous blocage d'accès | aucune requête, rien d'écrit |
| Confirmation absente ou périmée | simulation seulement / refus (code 2) |
| Plus de 150 joueurs perdus | on s'arrête : la référence est probablement la mauvaise |
| Un fichier qui ne se réécrit pas à l'identique (fins de ligne, colonnes) | refus avant toute écriture |
| Un joueur hors suspects qui bougerait | la ligue est abandonnée |
| Fichier hors périmètre dans le commit | le workflow s'arrête avant de commiter |

## Déroulé et accords

Chaque étape est lancée **après un accord explicite** : un « oui » ne couvre qu'une action.

1. Fusionner le code et le workflow sur `main` (le workflow n'apparaît dans l'interface qu'une fois sur la
   branche par défaut).
2. Lancer **la simulation** : `reference` = `344ec7a947fc9bf805621cc27aa8baf75567dc8f`, `confirmation` vide.
   Relever le code du plan et comparer au tableau attendu ci-dessous.
3. Lancer **l'application** avec ce code (`refetch` coché). Environ 113 requêtes, soit 2 à 3 minutes de source.
4. Contrôler le commit et le bilan (artefact `tm-shots-repair`) : seuls les joueurs listés ont changé, uniquement
   leurs colonnes de tirs quand ils ont été repris de la référence.
5. Lancer **« Reconstruction seule »** de `scrape-weekly` (`skip_scrape = true`) pour republier les archives.
6. Vérifier les archives publiques contre les CSV.

À faire dans une fenêtre sans collecte (de mercredi à dimanche) : la campagne suivante démarre le lundi.

## Résultat attendu (rejeu hors ligne sur les données de la semaine 52)

| | |
|---|---|
| Ligues concernées | 24 (21 avec des joueurs perdus, 3 avec seulement des muets : arg1, ir1, ung1) |
| Joueurs perdus | 103 |
| Joueurs muets | 5 (relus, aucune valeur connue : ils restent signalés) |
| Fiches à relire | 103 + 5 × 2 essais = 113 requêtes |
| Fichiers modifiés dans `tm_career` | 21 ligues × (joueurs, carrière, matchs, `collection.json`) |
| Fichiers modifiés dans `tm_career_current` | 34 |
| Lignes carrière sans équivalent dans la référence | 32 (nouvelle saison ou compétition : valeur inconnue, à 0 si la relecture échoue) |

Rejeu des deux chemins (tirs de la référence seuls, puis fiche relue simulée) : les CSV obtenus sont
identiques octet pour octet, et un contrôle indépendant ne trouve aucune erreur.

## Limites

- Les 5 joueurs muets n'ont aucune valeur connue : la source ne les sert pas, ils restent à 0 et signalés.
- Les empreintes que la file avait scellées pour la campagne 52 ne correspondront plus aux CSV des ligues
  corrigées. Personne ne les relit : la campagne est terminée et ses ligues vérifiées.
- Comme toute relecture, celle-ci met les joueurs concernés à la date du rattrapage, pas à celle de la
  collecte de leur ligue : la collecte suivante remet tout le monde au même niveau.
- Ce rattrapage répare des exports passés. Un joueur déjà à 0 dans l'export précédent n'est pas protégé par
  la collecte (limite documentée dans `tm-career-shots.md`).
