# Tirs disparus des fiches Transfermarkt

## Ce qui se passait

Chaque semaine, quelques dizaines de joueurs recevaient de Transfermarkt une fiche valide
(minutes, buts, passes, matchs) mais **sans aucune statistique de tirs**. La collecte l'acceptait,
`_safe_int` transformait l'absence en 0, et les trois fichiers de la ligue publiaient 0 tir et 0 tir
cadré sur toute la carrière du joueur. Une semaine plus tard, une autre fiche prenait le même chemin
et la précédente redevenait normale.

Mesure sur la semaine 52 de 2026 (51 ligues terminées, 38 571 joueurs) : 98 joueurs-ligues (81 joueurs)
passés à 0 tir sur toute la carrière alors que leurs minutes n'avaient pas baissé, dont 455 lignes de
matchs. Surtout `fr1`, `be1`, `sc1`, `no1` et `ts1` (Tchéquie). Les semaines précédentes :
de 19 à 114 joueurs, et environ 96 % revenaient à la collecte suivante. La cause (réponse partielle
de la source ou variante que l'on ne lit pas) n'est pas établie.

## Ce que fait la collecte maintenant

Après la collecte d'une ligue, `tm_shots_recovery.py` cherche deux sortes de suspects :

- **Tirs perdus** : l'export précédent de la ligue (celui qui est dans `live/data/tm_career`) avait des
  tirs, la nouvelle fiche n'en a aucun et ses minutes n'ont pas baissé ;
- **Tirs muets** : plus de 2 700 minutes jouées sans un seul tir dans des compétitions-saisons où au
  moins 70 % des autres joueurs de la ligue (30 lignes au minimum) en ont. Gardiens exclus. Ce sont des
  fiches déjà vides dans l'export précédent, que la comparaison avec lui ne peut pas voir.

Chaque suspect est **relu** (une requête, à la cadence habituelle, dans le budget de la collecte), deux
fois au plus. Si la nouvelle fiche a des tirs, elle remplace l'ancienne dans les trois fichiers et dans
le point de reprise. Sinon :

- un joueur « perdu » **garde les tirs de l'export précédent** : total et tirs cadrés du joueur, lignes
  saison-compétition-club et matchs déjà connus. Jamais un 0 à la place d'une valeur connue ;
- un joueur « muet » n'a rien à garder, il est seulement signalé.

Si la source refuse pendant une relecture, la collecte s'arrête comme pour tout refus (code 75, anciens
fichiers conservés). Au-delà de 100 suspects dans une ligue, on ne relit pas (c'est la source qui va
mal, pas quelques fiches) et on garde seulement les valeurs connues. Une erreur du correctif lui-même
ne fait jamais échouer la ligue : elle est journalisée (`TM_SHOTS_SKIPPED`) et la collecte continue.

## Où le voir

- journal du run : `TM_SHOTS {"league": …, "suspects": …, "recovered": …, "carried": …, "unresolved": …}` ;
- `live/data/tm_career/<ligue>_collection.json` → `last_success.shots_recovery` (compteurs et jusqu'à 50
  identifiants conservés ou non résolus).

## Réglages

- `TM_SHOTS_RETRIES` : relectures par suspect, de 0 à 5 (2 par défaut, 0 pour ne pas relire) ;
- seuils des tirs muets et plafond de relectures : constantes en tête de `tm_shots_recovery.py`.

## Limites connues

- Un match joué depuis l'export précédent dont la fiche reste sans tirs a 0 tir (on n'en connaît pas
  la valeur) ; le total du joueur reste celui de l'export précédent jusqu'à ce que la source les serve.
- Un export déjà publié avec des zéros n'est pas corrigé par la collecte : la collecte suivante relit
  toutes les fiches, et les tirs muets restants sont relus à ce moment-là. Pour corriger sans attendre,
  voir [tm-shots-repair.md](tm-shots-repair.md) (rattrapage ciblé, sur accord, en deux temps).
- Si Transfermarkt retirait vraiment tous les tirs d'un joueur, l'ancienne valeur serait conservée.
