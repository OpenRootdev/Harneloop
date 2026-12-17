<a id="core-lifecycle"></a>
# Kernlebenszyklus

<a id="harness-unit"></a>
## Harness-Einheit

Eine Harness-Einheit ist ein portables Verzeichnis mit wiederverwendbarem Harness-Material und Framework-Steuerdateien.

Erforderliche Dateien:

```text
unit/
  unit.yaml
  UNIT_AGENT.md
  operational-map.md
  candidates/
  versions/
  provenance/
```

`operational-map.md` ist das einheitenlokale Orientierungsdokument. Es erfasst das aktuelle Verständnis des Agenten: Verbesserungsziel, Nutzung der Zielumgebung, hilfreiche Artefakte oder Evidenz, übliche Ausführungs- und Reset-Wege, Fähigkeitslücken des operierenden Agenten, Einheiten- oder Zielagentenwerkzeuge, bekannte Schwachstellen, Annahmen, offene Fragen und frühere Evidenzablagen. Es soll orientieren, ohne zum starren Ablauf zu werden.

Übliche optionale Verzeichnisse:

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
## Kandidaten

Ein Kandidat ist ein zusammenhängendes Änderungsbündel oder eine Hypothese, nicht eine Dateibearbeitung oder ein Git-Commit. Zusammen zu testende und zu promovierende Konfigurations-, Werkzeug-, Anweisungs- oder Validatoränderungen können in einem Kandidaten gesammelt werden. Für unabhängige Probleme dürfen mehrere Kandidaten offenbleiben, etwa eine Ziel-Harness-Verbesserung und eine separate Evaluationsreparatur.

```text
candidates/cand-0001/
  candidate.yaml
  rationale.md
  changes/
  validation/
  evidence/
  notes.md
```

Kandidatenänderungen werden durch das Framework angewandt. Kandidaten-Overlays dürfen geschützte Pfade wie `unit.yaml`, `versions/`, `provenance/`, `.evolve/` oder `candidates/` nicht ändern.

Jeder aktuelle Kandidat deklariert:

- eine Auswirkungsebene: `target_harness`, `evaluation`, `infrastructure` oder `mixed`;
- eine Validierungsstufe: `structural`, `targeted`, `representative` oder `full`;
- eine Lebenszyklusphase: `accumulating`, `ready`, `validating`, `needs_rebase`, `promoted` oder `rejected`;
- die promovierte Harness-Version, auf der er basiert.

Validierung ist risikoproportional. Strukturelle Prüfungen passen zu reinen Metadatenänderungen, gezielte Prüfungen zu isolierten Infrastruktur- oder Evaluatorreparaturen, repräsentative Ausführungen zu Harness-Verhaltensänderungen. Vollständige Regressionen bleiben breiten Änderungen und Release-Prüfpunkten vorbehalten. Der Agent kann stärker prüfen, sollte aber nicht für jede kleine Konfigurationsänderung den gesamten Artefaktbenchmark wiederholen.

Evaluations- und Ziel-Harness-Änderungen sollten normalerweise getrennte Kandidaten bleiben, damit ein geänderter Bewerter nicht der alleinige Verbesserungsnachweis für einen geänderten Harness ist. Ein Kandidat kann beim Sammeln verwandter Arbeit `accumulating` bleiben und zu `ready` wechseln, sobald er zusammenhängend genug für die Validierung ist.

<a id="promotion"></a>
## Promotion

Promotion wendet ein bereites Kandidaten-Overlay auf die Einheit an, erzeugt unter `versions/` einen wiederherstellbaren Snapshot und aktualisiert die Provenienz. Promovierte Versionen bleiben linear, auch bei paralleler Kandidatenarbeit.

Teilen zwei offene Kandidaten dieselbe Basis, markiert die Promotion eines Kandidaten den anderen als `needs_rebase`. Dateien und Historie bleiben intakt, aber vor Promotion muss er mit der neuen Version abgeglichen werden und frische Evidenz sammeln. Frühere Evidenz bleibt Provenienz und erfüllt nicht die Prüfung der neuen Basisversion.

Evidenzreferenzen werden beim Anhängen und erneut bei Promotion auf Integrität geprüft. Deklarierte Ausführung und Artefakt müssen existieren, die gespeicherte Artefaktdatei muss noch vorliegen und direkt referenzierte Evidenzdateien müssen existieren. Narrative Evidenz darf diese Referenzen auslassen.

<a id="run-integrity"></a>
## Ausführungsintegrität

Eine Ausführung ist nur im Status `running` veränderbar; in dieser Phase lassen sich Artefakte anhängen. Der erste erfolgreiche `run finish`-Übergang ist endgültig: spätere Artefaktzugaben und wiederholte Abschlussversuche werden abgewiesen, damit das Originalergebnis nicht still überschrieben werden kann.

<a id="stop-records"></a>
## Stopp-Datensätze

Jeder Stopp, ob durch das Ziel oder durch den Operator, schreibt mit `harneloop run stop` genau einen Stopp-Datensatz. Eine Ausführung hat höchstens einen, gespeichert als `runtime/runs/<run-id>/stop.yaml`. Er enthält:

- `reason`: `criteria_met`, `criteria_unmet_no_approach`, `budget_exhausted`, `environment_blocked`, `input_needed`, `operator_stop` oder `error`;
- `stopped_by`: `target` oder `operator`;
- jedes Kriterium mit seinem `claimed_status` (`met`, `unmet` oder `unknown`), optionalem `evidence_ref` und optionalen zieldeklarierten `checks` (Befehlszeichenketten, Argumentlisten oder strukturierte Prüfobjekte; übergibbar über `--check ID=COMMAND` bei `harneloop run stop`);
- `budget_used` und `budget_remaining`;
- `unverified`, eine Liste dessen, was nicht geprüft wurde;
- `note`, freier Text.

Eine Ausführung kann erst als `stopped` abgeschlossen werden, wenn ihr Stopp-Datensatz existiert. Harneloop gleicht den Stopp-Datensatz jedes Mal ab, wenn er selbst oder ein Urteil zur selben Ausführung geschrieben wird. Ein `criteria_met`-Stopp, dem ein berechnetes Urteil widerspricht, wird als `false_completion` markiert. Ein `operator_stop` mit verbleibendem Budget verlangt eine Notiz; ein nicht erfasstes Restbudget zählt als verbleibendes Budget. `harneloop state stop` bleibt ein Lebenszykluszustand der ganzen Einheit, kein Stopp einer Ausführung.

<a id="criteria-and-proofs"></a>
## Kriterien und Nachweise

Einheitskriterien werden vor dem ersten Versuch in `criteria.yaml` deklariert und mit `harneloop criteria add`, `harneloop criteria list`, `harneloop criteria snapshot` und `harneloop criteria prove` verwaltet. Jedes Kriterium erfasst:

- `id`, `statement` und `source` (die Spezifikationszeile oder die Worte des Nutzers);
- `kind`: `computed`, `judged` oder `visual`;
- für `computed`-Kriterien: `command` (Shell-Zeichenkette oder Argumentliste), `expected` (Exit-Code, stdout-Treffer oder numerischer `threshold`) und optionales `timeout_seconds`;
- `negative_controls`, die eine berechnete Prüfung ablehnen muss: `pristine` (ein deklarierter Pfad oder ein schreibgeschützter Snapshot unter `runtime/criteria/snapshots/`, erfasst mit `harneloop criteria snapshot`), `mutation` (ein Skript oder ein Befehl, der auf eine temporäre Kopie des Arbeitsbereichs angewendet wird) oder `artifact` (eine verschlechterte oder ersetzte Datei in einer temporären Kopie);
- optionale `positive_controls` (bekannt gute `workspace`-, `mutation`- oder `artifact`-Eingaben), die die Prüfung bestehen muss.

`harneloop criteria prove` führt jede berechnete Prüfung gegen jede ihrer Kontrollen in frischen temporären Kopien aus, niemals im echten Arbeitsbereich, und schreibt `.evolve/criteria/proof.yaml` mit `discriminating: true|false`, Exit-Codes, Ausgabeausschnitten und SHA-256-Hashes von `criteria.yaml`, dem Prüfbefehl und referenzierten Prüfdateien sowie den Kontrollen. Ein berechnetes Kriterium ohne Negativkontrollen ist nicht trennscharf. Jede Änderung an `criteria.yaml`, der Prüfung oder ihren Kontrollen macht den Nachweis veraltet, bis `harneloop criteria prove` erneut läuft.

<a id="profiles-providers-and-trials"></a>
## Profile, Provider und Trials

Zielprofile liegen in `profiles/<name>.yaml` und werden mit `harneloop profile add`, `harneloop profile list` und `harneloop profile test` verwaltet. Jedes Profil deklariert seinen Laufzeitadapter `adapter` (`codex-cli`, `claude-cli`, `command` oder künftig `chat-api`), optionales `model` und `effort`, die `capability_tier` (`small`, `mid` oder `frontier`), den `isolation`-Modus (`clean` ist derzeit implementiert; `native` und `production` sind als noch nicht implementiert vermerkt), das `budget` (`wall_seconds`, `tool_calls`, `tokens`), eine optionale Completion-Gate-`repair_turns`-Überschreibung (`--repair-turns`, standardmäßig `3`, `2` oder `1` je nach Fähigkeitsstufe) und die `context_policy`. `harneloop profile test` prüft möglichst ohne Modellaufruf, ob der Adapter installiert und authentifiziert ist.

Workspace-Provider isolieren die Trial-Ausführung hinter fünf Operationen (`create`, `exec`, `export`, `reset` und `restore-pristine`) sowie direkten Dateischreibvorgängen ohne Shell-Quoting-Wrapper:

- `local-copy`: erfasst über den Criteria-Snapshot-Speicher einen schreibgeschützten ursprünglichen Snapshot und läuft in einer temporären Kopie, ohne den echten Quellordner zu ändern;
- `docker`: startet einen Container aus einem deklarierten Image, wobei der Arbeitsbereich aus einer temporären Kopie kopiert oder per Bind-Mount eingebunden wird, erfasst einen ursprünglichen Snapshot und räumt den Container danach auf;
- `command`: delegiert Arbeitsbereichsoperationen an vom Nutzer bereitgestellte Skripte, die unter `workspace_provider` in `environment/contract.yaml` über `harneloop environment connect` deklariert werden.

Saubere Zieladapter laufen in bereinigten Umgebungen (`codex-cli` führt `codex exec --ephemeral --ignore-user-config --output-schema <file> --json` mit einem temporären `CODEX_HOME` aus, das nur eine sofort danach gelöschte Kopie von `auth.json` enthält; `claude-cli` entfernt `CLAUDE_*` und `ANTHROPIC_*`, läuft aus einem leeren Arbeitsverzeichnis mit explizit übergebenem `--effort` und bildet Kontoverweigerungen auf einen `environment_blocked`-Stopp ab; `command` führt ein Nutzerskript als Ziel aus).

`harneloop trial run <unit> --profile <p> --arm baseline|candidate [--candidate-id c] --task <ref> --trials N` bereitet Arbeitsbereich und ursprünglichen Snapshot vor, injiziert kandidatenbezogenes zielgerichtetes Material nur im `candidate`-Arm, startet das Ziel unter Durchsetzung des Gesamtbudgets, führt bei Aktivierung das Completion Gate des Kandidaten aus, verlangt einen strukturierten Stopp-Datensatz (fehlende oder fehlerhafte Ausgaben werden in einen `error`-Stopp umgewandelt), führt berechnete Kriterien aus `criteria.yaml` gegen exportierte Artefakte als Urteile aus und erfasst `trials/trial-NNNN/` (`trial.yaml`, `stop.json`, `verdicts.json` und im Kandidatenarm `gate.json`), verknüpft mit `runtime/runs/` und dem aktiven Versuch. `trials/` ist vor Kandidaten-Overlays geschützt und aus Thin-Paketen ausgeschlossen. `harneloop trial status` meldet laufende oder unterbrochene Trials, und `harneloop trial stop` schreibt einen `operator_stop`-Datensatz. Wenn Judge-Optionen (`--judge-profile`, `--probe-writer-profile` und optional `--fail-check-derive-profile`) übergeben werden, ruft `harneloop trial run` nach der finalen Gate-Runde die Judge- und Probe-Pipeline auf der Evaluierungsebene auf und erfasst `judge/`, `probes/` und `executed_probe`-Urteile.

<a id="completion-gate-two-planes"></a>
## Completion Gate (zwei Ebenen)

Das Completion Gate und die Verdict-Pipeline liegen auf zwei getrennten Ebenen:

- **Ziel-Harness-Ebene (Completion Gate):** von einem Kandidaten verwaltet und nur aktiviert, wenn dieser Kandidat ein aktiviertes `agent-facing/gate.yaml` (oder `gate.yaml`) innerhalb von `candidates/<id>/changes/` deklariert. Der `baseline`-Arm und Kandidaten ohne aktivierte Gate-Konfiguration führen es nie aus. Ein kopierbarer Referenzkandidat liegt in `examples/completion-gate/`.
- **Evaluierungsebene (Verdict-Pipeline):** läuft nach der finalen Gate-Runde auf dem exportierten Arbeitsbereich, identisch unabhängig davon, ob das Gate ein- oder ausgeschaltet war. Gate-Ergebnisse werden nie zu Urteilen, und Urteile fließen nie zum Ziel zurück.

Wenn ein durch ein Gate überwachtes Ziel mit `reason: criteria_met` stoppt, führt das Gate den vom Ziel selbst deklarierten Prüfplan (`criteria[*].checks`) in frischen temporären Kopien sowohl des Zielarbeitsbereichs als auch des ursprünglichen Snapshots des Trials erneut aus, und zwar mit dem Hilfsprogramm zur Kontrollausführung in einer bereinigten Umgebung (`HARNELOOP_UNIT` und Host-Geheimnisse entfernt). Prüfungen, die bei der Einreichung scheitern, werden als `failing` gemeldet, Prüfungen, die auch im ursprünglichen Snapshot bestehen (oder ihn nicht ablehnen), als `non_discriminating`, und öffentliche Kriterien ohne trennscharfe Zielprüfung als `uncovered`.

Wenn etwas gemeldet wird, startet das Gate das Ziel im selben Arbeitsbereich erneut mit der ursprünglichen Aufgabe, dem Gate-Bericht und einer Erinnerung, einen neuen Stopp-Datensatz auszugeben. Adapter nutzen native Sitzungsfortsetzung, wenn verfügbar (`codex exec resume` im isolierten temporären `CODEX_HOME` des Trials, `claude -p --resume` im leeren Arbeitsverzeichnis des Trials), und greifen sonst auf einen frischen Aufruf mit dem Feedback zurück. Reparaturdurchläufe enden, sobald nichts mehr gemeldet wird, wenn `repair_turns` erreicht ist (Profilüberschreibung oder Fähigkeitsstufen-Standard `3`/`2`/`1`, optional begrenzt durch `max_repair_turns` in `gate.yaml`) oder wenn das gemeinsame Gesamtbudget (`wall_seconds`, `tool_calls`, `tokens`) erschöpft ist.

**Leakage-Regel:** das Gate sieht nur die vom Ziel selbst deklarierten Prüfungen und die öffentlichen Kriterienaussagen (`id`, `kind`, `statement`). Es führt niemals `criteria.yaml`-Prüfbefehle, Erwartungswerte, Kontrollen oder Nachweise aus und legt sie niemals offen. Bericht, gesendetes Feedback, Metadaten der Reparaturdurchläufe, neuer Stopp-Datensatz und verbrauchtes Budget jeder Runde werden in `trials/trial-NNNN/gate.json` geschrieben, und `trial.yaml` erfasst, ob das Gate lief, wie viele Runden liefen und den finalen Gate-Zustand.

<a id="judging-probes-and-calibration"></a>
## Judge-Bewertungen, Probes und Kalibrierung

`harneloop judge run` bewertet eingereichte Artefakte auf der Evaluierungsebene über saubere Adapter (`claude-cli`, `codex-cli` oder `command`). Das Paket enthält nur öffentliche Kriterien, eine versionierte Bewertungsrichtlinie (standardmäßig `judge-policy-v6.md`, überschreibbar durch `judges/policy.md`), die eingereichten Artefakte und den Diff zum ursprünglichen Snapshot. Standardmäßig schließt es Producer-Transkript, Reasoning, Selbstauskunft und alle zwischengespeicherten Spezifikationsantworten aus. Die Judge-Ausgabe erfasst je Kriterium den Status `met`, `violated` oder `uncertain`, `verdict` und `p_pass` (für Analysen erfasst, nie für Routing genutzt) sowie vorgeschlagene Probes mit `scenario`, `observable`, `expect`, `clause`, `strength`, `drives_internals` und benannten Fakten. Jede zitierte Spezifikationsklausel an einem Fakt wird wörtlich gegen den Spezifikationstext verifiziert, und Bewertungen werden nach `(artifact_hash, judge_config_hash)` unter `.evolve/judge-cache/` zwischengespeichert.

**Routing nach Unsicherheitskategorie:** Kriterien, die `concurrency`, `timing`, `ordering`, `performance`, `numeric_thresholds` oder `external_data` berühren (mit `uncertainty_categories` in `criteria.yaml` deklariert oder aus dem Kriterientext erkannt), werden unabhängig von der Judge-Zuversicht immer an Probes oder Berechnung weitergeleitet. Schlägt der Judge für so ein Kriterium keine Probe vor, bleibt das Kriterium offen.

**Sandboxed Probes und Screening:** `harneloop probe run` gibt einem in einer Sandbox laufenden Probe-Writer nur die Spezifikation, den Probe-Vertrag, die Vorschläge und den `original`-Snapshot (niemals `submission` oder `known_good`) und führt dann jede Probe in einem eigenen Prozess mit eigenem Timeout gegen `submission`, `original` und optional `known_good` aus; erfasst werden `observed`, `observed_doc`, `metrics`, das reservierte `completion`, `drives_internals` und `wall_s` (`harneloop probe list` inspiziert sie). Das Screening wendet eine Completion-Prüfung auf `original` und `known_good` an (niemals auf `submission`, wo ungemessene Fakten als `unmeasured` eskalieren), behandelt implementierungsabhängiges `skip` als Beobachtung, prüft gegen `known_good` (oder wendet die Regressionsregel an, wenn kein `known_good` angegeben ist), gibt `FAIL` zurück, wenn eine Regression oder ein gebrochener `required`-Fakt mit `confidence >= 0.7` vorliegt, gibt `ESCALATE` bei einem `required` mit niedriger Zuversicht (`< 0.7`), einer zitierten `any`-Abweichung von `original` bei beliebiger Zuversicht oder einem `drives_internals`-Fehler zurück (unzitierte `any`-Abweichungen werden ohne Eskalation gezeigt) und gibt sonst `PASS` zurück.

**FAIL-Prüfung:** jedes `FAIL` wird sowohl durch eine blinde Neuherleitung (nur mit Spezifikation, Szenario, Faktenbedeutung und Zitat, niemals mit dem Erwartungswert des Judges) als auch durch einen frischen zweiten Writer der fehlgeschlagenen Probe(n) (zwei Ausführungen) verifiziert. Beide müssen bestätigen, sonst wird aus dem `FAIL` ein `ESCALATE` (`disputed_fail`), niemals `PASS`, und ein `FAIL` verbirgt niemals Eskalationen.

**Eskalationen und zwischengespeicherte Spezifikationsfragen:** Eskalationen fallen in vier Arten (`permitted_behavior_differs`, `low_confidence_spec_edge`, `disputed_fail` und `unmeasured`), werden nach Klausel und Szenario in `judges/spec-questions.json` gruppiert und einmal mit `harneloop judge answer` beantwortet (`--open` oder `--require-value`; Einsicht mit `harneloop judge questions`). Zwischengespeicherte Antworten werden nach der Judge-Bewertung als Regeln auf jedes Subjekt einschließlich `known_good` angewendet und dem Judge niemals übergeben.

**Near-Miss-Kalibrierung:** `harneloop judge calibrate` führt eine Judge-Konfiguration auf mindestens einem Near-Miss-Negativ aus (das ein `FAIL` ergeben muss; ein ursprünglicher Snapshot allein wird abgelehnt) sowie optionalen `known_good`-Eingaben (die ein `PASS` ergeben müssen) und speichert das Ergebnis im geschützten `judges/<config-id>/calibration.json`. Die Kalibrierung veraltet, sobald sich Modell oder Profil, Bewertungsrichtlinie oder Kriteriensatz ändern.

<a id="verdicts-and-derived-outcomes"></a>
## Urteile und abgeleitete Ergebnisse

`harneloop verdict add` erfasst ein Urteil zu einem Kriterium einer abgeschlossenen Ausführung, in `runtime/runs/<run-id>/verdicts.yaml`. Die Quelle gibt an, was das Urteil stützt:

| Quelle | Verlangt | Entscheidet |
| --- | --- | --- |
| `discriminating_check` | Evidenz (und Negativkontrolle, wenn kein `criteria.yaml`-Nachweis existiert) | Ein Scheitern bei jedem Kriterium; ein Bestehen, wenn es durch einen aktuellen trennscharfen Nachweis in `criteria.yaml` gestützt ist (oder durch eine benannte Negativkontrolle in Einheiten ohne `criteria.yaml`) |
| `executed_probe` | Evidenz | Ein Bestehen oder Scheitern bei jedem Kriterium |
| `check` | Evidenz | Immer ein Scheitern; ein Bestehen nur, wenn das Kriterium einen aktuellen trennscharfen Nachweis in `criteria.yaml` hat |
| `judge` | Eine Judge-Konfiguration | Reine bewertete und visuelle Kriterien ohne probeerforderliche Unsicherheitskategorien, sobald der Judge eine aktuelle Kalibrierung hat |
| `human` | Eine prüfende Person | Bewertete und visuelle Kriterien; ein Scheitern zählt bei jedem Kriterium |

Evidenz ist eine Artefakt-ID der Ausführung oder eine vorhandene Datei. Harneloop erfasst ihren SHA-256, und ein Bestehen zählt nicht mehr, wenn sich seine Evidenz später ändert. Ausgeführte Probes schreiben `executed_probe`-Urteile; Judge-Urteile entscheiden nur reine `judged`- und `visual`-Kriterien, wenn die Judge-Konfiguration eine aktuelle Kalibrierung in `judges/<config-id>/calibration.json` hat, und akzeptieren berechnete oder probeerforderliche Kriterien niemals allein aufgrund eines Judge-PASS.

`harneloop attempt plan` friert Kriterien aus `criteria.yaml` ein, wenn sie existiert. Explizite `--criterion ID=KIND:STATEMENT`-Flags (mit der Art `computed`, `judged` oder `visual`) und der `--success-check`-Fallback (`check-1`, `check-2` und so weiter) funktionieren weiter. Ein Kriterium, das der Stopp-Datensatz beansprucht oder ein Urteil nennt, das der Plan aber nicht deklariert, zählt als berechnet.

`harneloop attempt conclude` leitet das Ergebnis ab; der Agent liefert nur die Entscheidung und ihre Begründung. Ein Kriterium scheitert, wenn ein entscheidendes Urteil scheitert, besteht, wenn ein entscheidendes Urteil besteht, und ist sonst unentschieden. In Einheiten mit `criteria.yaml` stützt ein berechnetes Prüfungsurteil `accept` nur, wenn sein Kriterium einen aktuellen trennscharfen Nachweis hat. Das Ergebnis ist `pass`, wenn jedes Kriterium besteht, `partial`, wenn nur einige bestehen, `fail`, wenn keines besteht und mindestens eines scheitert, und sonst `inconclusive`. Fehlende erwartete Artefakte machen aus `pass` ein `partial`. Die Entscheidung `accept` wird abgewiesen, solange das Ergebnis nicht `pass` ist.

Die alte Option `--outcome` ist veraltet. Sie wird mit einer Warnung angenommen, nie verwendet und als `claimed_outcome` gespeichert; ein späteres Release wird sie ablehnen.

<a id="drift-in-the-brief"></a>
## Drift im Brief

`harneloop brief` und `.evolve/SESSION_BRIEF.md` markieren:

- abgeschlossene Ausführungen ohne Versuchsabschluss, die weder als Kandidatenevidenz noch als Benchmark-Zeile dienen;
- offene Kandidaten ohne Evidenz für ihre aktuelle Basis nach N Tagen: standardmäßig 7, einstellbar mit `harneloop settings set brief.stale_candidate_days N` oder `--stale-after-days N`;
- `false_completion`-Stopps;
- Operator-Stopps mit verbleibendem Budget, samt ihren Notizen;
- Trials, deren finaler Stopp noch ungedeckte oder nicht trennscharfe Completion-Gate-Prüfungen hatte;
- berechnete Kriterien in `criteria.yaml`, die unbewiesen oder nicht trennscharf sind oder deren Nachweise veraltet sind;
- ohne Kalibrierung genutzte Judges oder kalibrierte Judges, deren Kalibrierung veraltet ist;
- offene Probe-Eskalationen (nach Art gruppiert) und unbeantwortete Spezifikationsfragen in `judges/spec-questions.json`;
- Datensätze, die sich nicht lesen lassen.

<a id="rollback"></a>
## Rollback

Rollback stellt einen früheren promovierten Snapshot wieder her. Es sollte eine Framework-Aktion mit Provenienz sein, keine manuelle Kopie.

<a id="wait-and-stop"></a>
## Warten und Stoppen

Der Laufzeitlebenszyklus unterstützt ausdrückliches Warten und Stoppen.

Warten deckt verzögerte Artefakte, menschliche Prüfung, wartende Jobs, Abkühlzeiten und Infrastrukturneubauten ab.

Stoppen deckt ausreichende Evidenz, Plateaus, Fähigkeitsgrenzen, Berechtigungsbedarf oder Fälle ab, in denen der nächste hilfreiche Schritt von Menschen oder externen Systemen abhängt.

Die vollständige artefaktorientierte Entwicklungsschleife findet ihr unter [Wie Harneloop funktioniert](../framework-process.md).
