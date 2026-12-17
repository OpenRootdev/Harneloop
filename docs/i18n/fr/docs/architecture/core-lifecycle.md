<a id="core-lifecycle"></a>
# Cycle de vie central

<a id="harness-unit"></a>
## Unité de harness

Une unité de harness est un répertoire portable contenant du matériel réutilisable du harness et les fichiers de contrôle du framework.

Fichiers requis :

```text
unit/
  unit.yaml
  UNIT_AGENT.md
  operational-map.md
  candidates/
  versions/
  provenance/
```

`operational-map.md` est le document d’orientation local de l’unité. Il consigne la compréhension actuelle de l’agent : ce que l’unité améliore, l’utilisation de l’environnement cible, les artefacts ou preuves utiles, les exécutions et réinitialisations habituelles, les capacités manquantes de l’agent opérateur, les outils de l’unité ou de l’agent cible, les fragilités, hypothèses, questions ouvertes et emplacements des preuves antérieures. Il doit guider sans devenir une procédure rigide.

Dossiers optionnels courants :

```text
agent-facing/
observers/
validators/
regression-cases/
infrastructure/
exports/
tools/
memory/
experiments/
```

<a id="candidates"></a>
## Candidats

Un candidat est un lot cohérent de changements ou une hypothèse, pas une modification de fichier ni un commit Git. Des changements liés de configuration, d’outils, d’instructions ou de validateurs peuvent s’accumuler dans un candidat s’ils doivent être testés et promus ensemble. Plusieurs candidats peuvent rester ouverts pour des problèmes indépendants, comme une amélioration du harness cible et une réparation distincte de l’évaluation.

```text
candidates/cand-0001/
  candidate.yaml
  rationale.md
  changes/
  validation/
  evidence/
  notes.md
```

Les changements candidats sont appliqués par le framework. Les couches de modifications ne peuvent pas éditer les chemins protégés tels que `unit.yaml`, `versions/`, `provenance/`, `.evolve/` ou `candidates/`.

Chaque candidat actuel déclare :

- un plan d’impact : `target_harness`, `evaluation`, `infrastructure` ou `mixed` ;
- un niveau de validation : `structural`, `targeted`, `representative` ou `full` ;
- une étape du cycle de vie : `accumulating`, `ready`, `validating`, `needs_rebase`, `promoted` ou `rejected` ;
- la version promue du harness sur laquelle il repose.

La validation est proportionnelle au risque. Les contrôles structurels conviennent aux métadonnées seules ; les contrôles ciblés, aux réparations isolées d’infrastructure ou d’évaluateur ; les exécutions représentatives, aux changements de comportement du harness. Les suites complètes sont réservées aux changements larges et aux jalons de livraison. L’agent peut choisir un niveau supérieur, mais ne devrait pas relancer tout le benchmark d’artefacts après chaque modification incrémentale de configuration.

Les changements d’évaluation et de harness cible devraient normalement rester dans des candidats distincts afin qu’un juge modifié ne soit pas la seule preuve d’amélioration d’un harness modifié. Un candidat peut rester `accumulating` pendant le regroupement des travaux, puis passer à `ready` une fois assez cohérent pour être validé.

<a id="promotion"></a>
## Promotion

La promotion applique une couche candidate prête à l’unité, crée un instantané restaurable sous `versions/` et actualise la provenance. Les versions promues restent linéaires même lorsque le travail candidat est parallèle.

Si deux candidats ouverts partagent la même base, la promotion de l’un marque l’autre `needs_rebase`. Ses fichiers et son historique restent intacts, mais il doit être réconcilié avec la nouvelle version et recueillir des preuves fraîches avant promotion. Les preuves précédentes restent dans la provenance et ne satisfont pas le contrôle de la nouvelle base.

L’intégrité des références de preuves est vérifiée à leur ajout puis à la promotion. L’exécution et l’artefact déclarés doivent exister, le fichier stocké de l’artefact doit être présent et tout fichier de preuve directement référencé doit exister. Les preuves narratives peuvent omettre ces références.

<a id="run-integrity"></a>
## Intégrité des exécutions

Une exécution n’est modifiable que dans l’état `running` ; des artefacts peuvent alors être ajoutés. La première transition `run finish` réussie est terminale : les ajouts ultérieurs et les tentatives de clôture répétées sont rejetés pour éviter une réécriture silencieuse du résultat initial.

<a id="stop-records"></a>
## Enregistrements d’arrêt

Chaque arrêt, par la cible ou par l’opérateur, écrit un enregistrement d’arrêt avec `harneloop run stop`. Une exécution en a au plus un, stocké sous `runtime/runs/<run-id>/stop.yaml`. Il contient :

- `reason` : `criteria_met`, `criteria_unmet_no_approach`, `budget_exhausted`, `environment_blocked`, `input_needed`, `operator_stop` ou `error` ;
- `stopped_by` : `target` ou `operator` ;
- chaque critère avec son `claimed_status` (`met`, `unmet` ou `unknown`), son `evidence_ref` facultatif et ses `checks` facultatifs déclarés par la cible (chaînes de commande, listes d’arguments ou objets de vérification structurés ; passables via `--check ID=COMMAND` sur `harneloop run stop`) ;
- `budget_used` et `budget_remaining` ;
- `unverified`, la liste de ce qui n’a pas été vérifié ;
- `note`, texte libre.

Une exécution ne peut être terminée comme `stopped` tant que son enregistrement d’arrêt n’existe pas. Harneloop recoupe l’enregistrement d’arrêt chaque fois que lui-même ou un verdict sur la même exécution est écrit. Un arrêt `criteria_met` contredit par un verdict calculé est marqué `false_completion`. Un `operator_stop` avec du budget restant exige une note ; un budget restant non enregistré compte comme budget restant. `harneloop state stop` reste un état du cycle de vie de toute l’unité, pas un arrêt d’exécution.

<a id="criteria-and-proofs"></a>
## Critères et preuves

Les critères de l’unité sont déclarés dans `criteria.yaml` avant le premier essai et gérés avec `harneloop criteria add`, `harneloop criteria list`, `harneloop criteria snapshot` et `harneloop criteria prove`. Chaque critère enregistre :

- `id`, `statement` et `source` (la ligne de la spécification ou les mots de l’utilisateur) ;
- `kind` : `computed`, `judged` ou `visual` ;
- pour les critères `computed` : `command` (chaîne shell ou liste d’arguments), `expected` (code de sortie, correspondance stdout ou `threshold` numérique) et `timeout_seconds` facultatif ;
- `negative_controls` qu’une vérification calculée doit rejeter : `pristine` (un chemin déclaré ou un instantané en lecture seule enregistré sous `runtime/criteria/snapshots/` avec `harneloop criteria snapshot`), `mutation` (un script ou une commande appliqué à une copie temporaire de l’espace de travail) ou `artifact` (un fichier dégradé ou substitué placé dans une copie temporaire) ;
- `positive_controls` facultatifs (entrées `workspace`, `mutation` ou `artifact` connues comme bonnes) que la vérification doit réussir.

`harneloop criteria prove` exécute chaque vérification calculée contre chacun de ses contrôles dans des copies temporaires nouvelles, jamais dans l’espace de travail réel, et écrit `.evolve/criteria/proof.yaml` avec `discriminating: true|false`, les codes de sortie, des extraits de sortie et les hachages SHA-256 de `criteria.yaml`, de la commande de vérification et des fichiers de vérification référencés, ainsi que des contrôles. Un critère calculé sans contrôle négatif n’est pas discriminant. Tout changement de `criteria.yaml`, de la vérification ou de ses contrôles rend la preuve périmée jusqu’à une nouvelle exécution de `harneloop criteria prove`.

<a id="profiles-providers-and-trials"></a>
## Profils, fournisseurs et essais

Les profils cibles résident dans `profiles/<name>.yaml` et sont gérés avec `harneloop profile add`, `harneloop profile list` et `harneloop profile test`. Chaque profil déclare son `adapter` d’exécution (`codex-cli`, `claude-cli`, `command` ou le futur `chat-api`), les éventuels `model` et `effort`, le `capability_tier` (`small`, `mid` ou `frontier`), le mode d’`isolation` (`clean` est actuellement implémenté ; `native` et `production` sont consignés comme pas encore implémentés), le `budget` (`wall_seconds`, `tool_calls`, `tokens`), un remplacement facultatif de `repair_turns` pour la gate de complétion (`--repair-turns`, par défaut `3`, `2` ou `1` selon le niveau de capacité) et la `context_policy`. `harneloop profile test` vérifie que l’adaptateur est installé et authentifié sans consommer d’appel au modèle lorsque c’est possible.

Les fournisseurs d’espaces de travail isolent l’exécution des essais derrière cinq opérations (`create`, `exec`, `export`, `reset` et `restore-pristine`), plus des écritures directes de fichiers sans enveloppes de quoting shell :

- `local-copy` : enregistre un instantané intact en lecture seule via le magasin d’instantanés de critères et s’exécute dans une copie temporaire sans modifier le dossier source réel ;
- `docker` : lance un conteneur depuis une image déclarée avec l’espace de travail copié ou monté en bind depuis une copie temporaire, enregistre un instantané intact, puis nettoie le conteneur ;
- `command` : délègue les opérations de l’espace de travail à des scripts fournis par l’utilisateur, déclarés sous `workspace_provider` dans `environment/contract.yaml` via `harneloop environment connect`.

Les adaptateurs cibles propres s’exécutent dans des environnements assainis (`codex-cli` exécute `codex exec --ephemeral --ignore-user-config --output-schema <file> --json` avec un `CODEX_HOME` temporaire ne contenant qu’une copie d’`auth.json` supprimée immédiatement après ; `claude-cli` retire `CLAUDE_*` et `ANTHROPIC_*`, s’exécute depuis un répertoire de travail vide avec `--effort` passé explicitement et convertit les refus de compte en arrêt `environment_blocked` ; `command` exécute un script utilisateur comme cible).

`harneloop trial run <unit> --profile <p> --arm baseline|candidate [--candidate-id c] --task <ref> --trials N` prépare l’espace de travail et l’instantané intact, injecte le matériel candidat destiné à la cible uniquement dans le bras `candidate`, lance la cible en appliquant le budget total, exécute la gate de complétion du candidat lorsqu’elle est activée, exige un enregistrement d’arrêt structuré (les sorties absentes ou mal formées deviennent un arrêt `error`), exécute les critères calculés de `criteria.yaml` sur les artefacts exportés comme verdicts, et enregistre `trials/trial-NNNN/` (`trial.yaml`, `stop.json`, `verdicts.json` et `gate.json` dans le bras candidat) en les reliant à `runtime/runs/` et à la tentative active. `trials/` est protégé des couches candidates et exclu des paquets thin. `harneloop trial status` signale les essais actifs ou interrompus, et `harneloop trial stop` écrit un enregistrement `operator_stop`. Lorsque les options de juge (`--judge-profile`, `--probe-writer-profile` et `--fail-check-derive-profile` facultatif) sont passées, `harneloop trial run` invoque le pipeline de juges et de sondes sur le plan d’évaluation après le dernier tour de gate et enregistre `judge/`, `probes/` ainsi que des verdicts `executed_probe`.

<a id="completion-gate-two-planes"></a>
## Gate de complétion (deux plans)

La gate de complétion et le pipeline de verdicts vivent sur deux plans séparés :

- **Plan du harness cible (gate de complétion) :** contrôlée par un candidat et activée uniquement lorsque ce candidat déclare un fichier `agent-facing/gate.yaml` activé (ou `gate.yaml`) dans `candidates/<id>/changes/`. Le bras `baseline` et les candidats sans configuration de gate activée ne l’exécutent jamais. Un candidat de référence prêt à copier est fourni dans `examples/completion-gate/`.
- **Plan d’évaluation (pipeline de verdicts) :** s’exécute après le dernier tour de gate sur l’espace de travail exporté, de la même façon que la gate soit active ou non. Les résultats de gate ne deviennent jamais des verdicts, et les verdicts ne sont jamais renvoyés à la cible.

Lorsqu’une cible contrôlée par une gate s’arrête avec `reason: criteria_met`, la gate réexécute le plan de vérifications déclaré par la cible elle-même (`criteria[*].checks`) dans des copies temporaires nouvelles de l’espace de travail de la cible et de l’instantané intact de l’essai, avec l’assistant d’exécution des contrôles dans un environnement assaini (`HARNELOOP_UNIT` et les secrets de l’hôte supprimés). Les vérifications qui échouent sur la soumission sont signalées comme `failing`, celles qui réussissent aussi sur l’instantané intact (ou ne le rejettent pas) comme `non_discriminating`, et les critères publics sans vérification discriminante de la cible comme `uncovered`.

Si quelque chose est signalé, la gate relance la cible dans le même espace de travail avec la tâche d’origine, le rapport de gate et un rappel d’émettre un nouvel enregistrement d’arrêt. Les adaptateurs réutilisent la reprise de session native lorsqu’elle existe (`codex exec resume` dans le `CODEX_HOME` temporaire isolé de l’essai, `claude -p --resume` dans le répertoire de travail vide de l’essai) et retombent sinon sur une nouvelle invocation avec le retour. Les tours de réparation cessent quand plus rien n’est signalé, quand `repair_turns` est atteint (remplacement du profil ou valeur par défaut du niveau de capacité `3`/`2`/`1`, éventuellement plafonnée par `max_repair_turns` dans `gate.yaml`) ou quand le budget global partagé (`wall_seconds`, `tool_calls`, `tokens`) est épuisé.

**Règle de fuite :** la gate ne voit que les vérifications déclarées par la cible elle-même et les énoncés publics des critères (`id`, `kind`, `statement`). Elle n’exécute ni ne révèle jamais les commandes de vérification, valeurs attendues, contrôles ou preuves de `criteria.yaml`. Le rapport de chaque tour, le retour envoyé, les métadonnées du tour de réparation, le nouvel enregistrement d’arrêt et le budget consommé sont écrits dans `trials/trial-NNNN/gate.json`, et `trial.yaml` consigne si la gate a été exécutée, combien de tours ont eu lieu et son état final.

<a id="judging-probes-and-calibration"></a>
## Juges, sondes et calibration

`harneloop judge run` évalue les artefacts soumis sur le plan d’évaluation via des adaptateurs propres (`claude-cli`, `codex-cli` ou `command`). Le paquet ne contient que les critères publics, une politique de notation versionnée (`judge-policy-v6.md` par défaut, remplaçable par `judges/policy.md`), les artefacts soumis et le diff depuis l’instantané intact. Par défaut, il exclut la transcription du producteur, le raisonnement, l’auto-rapport et toutes les réponses de spécification en cache. La sortie du juge enregistre pour chaque critère le statut `met`, `violated` ou `uncertain`, `verdict` et `p_pass` (consignés pour l’analyse, jamais utilisés pour le routage), ainsi que les sondes proposées avec `scenario`, `observable`, `expect`, `clause`, `strength`, `drives_internals` et des faits nommés. Chaque clause de spécification citée sur un fait est vérifiée mot pour mot contre le texte de la spécification, et les revues sont mises en cache selon `(artifact_hash, judge_config_hash)` sous `.evolve/judge-cache/`.

**Routage par catégorie d’incertitude :** les critères touchant `concurrency`, `timing`, `ordering`, `performance`, `numeric_thresholds` ou `external_data` (déclarés avec `uncertainty_categories` dans `criteria.yaml` ou détectés dans le texte du critère) sont toujours routés vers des sondes ou du calcul, quelle que soit la confiance du juge. Si le juge ne propose aucune sonde pour un tel critère, celui-ci reste ouvert.

**Sondes en sandbox et filtrage :** `harneloop probe run` ne remet que la spécification, le contrat de sonde, les propositions et l’instantané `original` à un rédacteur de sondes en sandbox (jamais `submission` ni `known_good`), puis exécute chaque sonde dans son propre processus avec son propre délai contre `submission`, `original` et l’éventuel `known_good`, en enregistrant `observed`, `observed_doc`, `metrics`, `completion` réservé, `drives_internals` et `wall_s` (`harneloop probe list` permet de les inspecter). Le filtrage applique une vérification de complétion sur `original` et `known_good` (jamais sur `submission`, où les faits non mesurés sont escaladés comme `unmeasured`), traite le `skip` dépendant de l’implémentation comme une observation, compare à `known_good` (ou applique la règle de régression lorsqu’aucun `known_good` n’est fourni), retourne `FAIL` en cas de régression ou de fait `required` rompu à `confidence >= 0.7`, retourne `ESCALATE` pour un `required` de faible confiance (`< 0.7`), une différence `any` citée par rapport à `original` à n’importe quel niveau de confiance ou un échec `drives_internals` (les différences `any` non citées sont affichées sans escalade), et retourne `PASS` sinon.

**Vérification des FAIL :** chaque `FAIL` est vérifié à la fois par une redérivation aveugle (avec seulement la spécification, le scénario, le sens du fait et la citation, jamais la valeur attendue du juge) et par un second rédacteur neuf sur les sondes en échec (deux exécutions). Les deux doivent confirmer, sinon le `FAIL` devient `ESCALATE` (`disputed_fail`), jamais `PASS`, et un `FAIL` ne masque jamais les escalades.

**Escalades et questions de spécification en cache :** les escalades se répartissent en quatre types (`permitted_behavior_differs`, `low_confidence_spec_edge`, `disputed_fail` et `unmeasured`), sont regroupées par clause et scénario dans `judges/spec-questions.json`, et reçoivent une réponse unique avec `harneloop judge answer` (`--open` ou `--require-value` ; inspectez avec `harneloop judge questions`). Les réponses en cache sont appliquées après jugement comme des règles à chaque sujet, y compris `known_good`, et ne sont jamais remises au juge.

**Calibration near-miss :** `harneloop judge calibrate` exécute une configuration de juge sur au moins un négatif near-miss (qui doit produire `FAIL` ; un instantané intact seul est rejeté) et des entrées `known_good` facultatives (qui doivent produire `PASS`), puis stocke le résultat dans le fichier protégé `judges/<config-id>/calibration.json`. La calibration devient périmée dès que le modèle ou le profil, la politique de notation ou l’ensemble de critères change.

<a id="verdicts-and-derived-outcomes"></a>
## Verdicts et résultats déduits

`harneloop verdict add` enregistre un verdict sur un critère d’une exécution terminée, dans `runtime/runs/<run-id>/verdicts.yaml`. La source indique ce qui étaie le verdict :

| Source | Exige | Tranche |
| --- | --- | --- |
| `discriminating_check` | Des preuves (et un contrôle négatif lorsqu’aucune preuve `criteria.yaml` n’existe) | Un échec sur tout critère ; une réussite lorsqu’elle est étayée par une preuve discriminante actuelle dans `criteria.yaml` (ou un contrôle négatif nommé dans les unités sans `criteria.yaml`) |
| `executed_probe` | Des preuves | Une réussite ou un échec sur tout critère |
| `check` | Des preuves | Toujours un échec ; une réussite seulement lorsque le critère possède une preuve discriminante actuelle dans `criteria.yaml` |
| `judge` | Une configuration de juge | Critères évalués et visuels purs sans catégories d’incertitude exigeant une sonde, une fois que le juge possède une calibration actuelle |
| `human` | Une personne relectrice | Critères évalués et visuels ; un échec compte sur tout critère |

Une preuve est un ID d’artefact de l’exécution ou un fichier existant. Harneloop enregistre son SHA-256, et une réussite cesse de compter si sa preuve change ensuite. Les sondes exécutées écrivent des verdicts `executed_probe` ; les verdicts des juges ne tranchent que les critères `judged` et `visual` purs lorsque la configuration du juge possède une calibration actuelle dans `judges/<config-id>/calibration.json`, et n’acceptent jamais un critère calculé ou exigeant une sonde sur la seule base d’un PASS du juge.

`harneloop attempt plan` fige les critères de `criteria.yaml` lorsqu’il existe. Les drapeaux explicites `--criterion ID=KIND:STATEMENT` (où le type est `computed`, `judged` ou `visual`) et le repli `--success-check` (`check-1`, `check-2`, etc.) continuent de fonctionner. Un critère que l’enregistrement d’arrêt revendique ou qu’un verdict nomme, mais que le plan ne déclare pas, compte comme calculé.

`harneloop attempt conclude` déduit le résultat ; l’agent fournit seulement la décision et sa raison. Un critère échoue si un verdict décisif échoue, réussit si un verdict décisif réussit, et reste sinon indécis. Dans les unités avec `criteria.yaml`, le verdict d’une vérification calculée ne soutient `accept` que lorsque son critère possède une preuve discriminante actuelle. Le résultat est `pass` quand chaque critère réussit, `partial` quand seuls certains réussissent, `fail` quand aucun ne réussit et qu’au moins un échoue, et `inconclusive` sinon. Des artefacts attendus manquants transforment `pass` en `partial`. La décision `accept` est refusée tant que le résultat n’est pas `pass`.

L’ancienne option `--outcome` est dépréciée. Elle est acceptée avec un avertissement, jamais utilisée et stockée comme `claimed_outcome` ; une version ultérieure la rejettera.

<a id="drift-in-the-brief"></a>
## Dérives dans le brief

`harneloop brief` et `.evolve/SESSION_BRIEF.md` signalent :

- les exécutions terminées sans conclusion de tentative qui ne servent ni de preuve de candidat ni de ligne de benchmark ;
- les candidats ouverts sans preuve pour leur base actuelle après N jours : 7 par défaut, réglable avec `harneloop settings set brief.stale_candidate_days N` ou `--stale-after-days N` ;
- les arrêts `false_completion` ;
- les arrêts de l’opérateur avec du budget restant, avec leurs notes ;
- les essais dont l’arrêt final avait encore des vérifications de gate de complétion non couvertes ou non discriminantes ;
- les critères calculés dans `criteria.yaml` qui ne sont pas prouvés, ne sont pas discriminants ou dont les preuves sont périmées ;
- les juges utilisés sans calibration ou les juges calibrés dont la calibration est devenue périmée ;
- les escalades de sondes ouvertes (regroupées par type) et les questions de spécification sans réponse dans `judges/spec-questions.json` ;
- les enregistrements illisibles.

<a id="rollback"></a>
## Retour arrière

Le retour arrière restaure un instantané promu antérieur. Il doit être une action du framework avec provenance, pas une copie manuelle.

<a id="wait-and-stop"></a>
## Attendre et arrêter

Le cycle de vie d’exécution permet l’attente et l’arrêt explicites.

L’attente couvre les artefacts retardés, la revue humaine, les tâches en file, les délais de refroidissement et les reconstructions d’infrastructure.

L’arrêt couvre les preuves suffisantes, les plateaux, les limites de capacités, les besoins de permission ou les cas où la prochaine étape utile dépend d’une personne ou d’un système externe.

Consultez [Comment fonctionne Harneloop](../framework-process.md) pour la boucle complète d’évolution centrée sur les artefacts.
