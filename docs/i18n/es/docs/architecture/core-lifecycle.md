<a id="core-lifecycle"></a>
# Ciclo de vida principal

<a id="harness-unit"></a>
## Unidad de harness

Una unidad de harness es un directorio portátil con material reutilizable del harness y archivos de control del framework.

Archivos obligatorios:

```text
unit/
  unit.yaml
  UNIT_AGENT.md
  operational-map.md
  candidates/
  versions/
  provenance/
```

`operational-map.md` es el documento de orientación local de la unidad. Registra la comprensión actual del agente: qué mejora la unidad, cómo se usa el entorno objetivo, qué artefactos o evidencia son útiles, cómo se ejecuta y restablece normalmente, capacidades ausentes del agente operador, herramientas de la unidad o del agente objetivo, puntos frágiles, supuestos, preguntas abiertas y ubicación de la evidencia anterior. Debe orientar al agente sin convertirse en un procedimiento rígido.

Carpetas opcionales habituales:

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
## Candidatos

Un candidato es un lote coherente de cambios o una hipótesis, no una edición de archivo ni un commit de Git. Los cambios relacionados de configuración, herramientas, instrucciones o validadores pueden acumularse en un candidato si deben probarse y promoverse juntos. Los agentes pueden mantener varios candidatos abiertos para problemas independientes, como una mejora del harness objetivo y una reparación separada de la evaluación.

```text
candidates/cand-0001/
  candidate.yaml
  rationale.md
  changes/
  validation/
  evidence/
  notes.md
```

Los cambios del candidato se aplican mediante el framework. Las capas de cambios no pueden editar rutas protegidas como `unit.yaml`, `versions/`, `provenance/`, `.evolve/` o `candidates/`.

Cada candidato actual declara:

- un plano de impacto: `target_harness`, `evaluation`, `infrastructure` o `mixed`;
- un nivel de validación: `structural`, `targeted`, `representative` o `full`;
- una etapa del ciclo de vida: `accumulating`, `ready`, `validating`, `needs_rebase`, `promoted` o `rejected`;
- la versión promovida del harness en la que se basa.

La validación es proporcional al riesgo. Las comprobaciones estructurales sirven para cambios solo de metadatos; las dirigidas, para reparaciones aisladas de infraestructura o evaluadores; las ejecuciones representativas, para cambios de comportamiento del harness. Las regresiones completas se reservan para cambios amplios y controles de versiones. El agente puede elegir un nivel más fuerte, pero no debe repetir todo el benchmark de artefactos por cada edición incremental de configuración.

Los cambios de evaluación y del harness objetivo normalmente deben seguir en candidatos separados para que un juez modificado no sea la única prueba de que un harness modificado mejoró. Un candidato puede seguir `accumulating` mientras agrupa trabajo relacionado y pasar a `ready` cuando sea lo bastante coherente para validarlo.

<a id="promotion"></a>
## Promoción

La promoción aplica a la unidad una capa de cambios candidata lista, crea una instantánea restaurable en `versions/` y actualiza la procedencia. Las versiones promovidas siguen siendo lineales aunque el trabajo candidato sea paralelo.

Si dos candidatos abiertos comparten base, promover uno marca el otro como `needs_rebase`. Conserva archivos e historial, pero debe reconciliarse con la versión nueva y reunir evidencia reciente antes de promoverse. La evidencia anterior queda como procedencia y no satisface la barrera de la nueva versión base.

La integridad de las referencias de evidencia se comprueba al adjuntarlas y de nuevo al promover. Deben existir la ejecución y el artefacto declarados, el archivo almacenado del artefacto y cualquier archivo de evidencia referido directamente. La evidencia narrativa puede omitir esas referencias.

<a id="run-integrity"></a>
## Integridad de las ejecuciones

Una ejecución solo es modificable mientras tenga estado `running`; en esa fase pueden adjuntarse artefactos. La primera transición `run finish` exitosa es terminal: se rechazan artefactos posteriores y finalizaciones repetidas para impedir reescribir silenciosamente el resultado original.

<a id="stop-records"></a>
## Registros de parada

Cada parada, del objetivo o del operador, escribe un registro de parada con `harneloop run stop`. Una ejecución tiene como máximo uno, guardado como `runtime/runs/<run-id>/stop.yaml`. Contiene:

- `reason`: `criteria_met`, `criteria_unmet_no_approach`, `budget_exhausted`, `environment_blocked`, `input_needed`, `operator_stop` o `error`;
- `stopped_by`: `target` u `operator`;
- cada criterio con su `claimed_status` (`met`, `unmet` o `unknown`), `evidence_ref` opcional y `checks` opcionales declarados por el objetivo (cadenas de comando, listas de argumentos u objetos de comprobación estructurados; se pasan con `--check ID=COMMAND` en `harneloop run stop`);
- `budget_used` y `budget_remaining`;
- `unverified`, una lista de lo que no se comprobó;
- `note`, texto libre.

Una ejecución no puede finalizarse como `stopped` hasta que exista su registro de parada. Harneloop contrasta el registro de parada cada vez que se escribe él o un veredicto sobre la misma ejecución. Una parada `criteria_met` que contradice un veredicto calculado se marca como `false_completion`. Un `operator_stop` con presupuesto restante requiere una nota; un presupuesto restante no registrado cuenta como presupuesto restante. `harneloop state stop` sigue siendo un estado del ciclo de vida de toda la unidad, no una parada de ejecución.

<a id="criteria-and-proofs"></a>
## Criterios y pruebas

Los criterios de la unidad se declaran en `criteria.yaml` antes del primer ensayo y se gestionan con `harneloop criteria add`, `harneloop criteria list`, `harneloop criteria snapshot` y `harneloop criteria prove`. Cada criterio registra:

- `id`, `statement` y `source` (la línea de la especificación o las palabras del usuario);
- `kind`: `computed`, `judged` o `visual`;
- para criterios `computed`: `command` (cadena de shell o lista de argumentos), `expected` (código de salida, coincidencia de stdout o `threshold` numérico) y `timeout_seconds` opcional;
- `negative_controls` que una comprobación calculada debe rechazar: `pristine` (una ruta declarada o una instantánea de solo lectura registrada bajo `runtime/criteria/snapshots/` con `harneloop criteria snapshot`), `mutation` (un script o comando aplicado a una copia temporal del espacio de trabajo) o `artifact` (un archivo degradado o sustituido colocado en una copia temporal);
- `positive_controls` opcionales (entradas `workspace`, `mutation` o `artifact` conocidas como buenas) que la comprobación debe superar.

`harneloop criteria prove` ejecuta cada comprobación calculada contra cada uno de sus controles en copias temporales nuevas, nunca en el espacio de trabajo real, y escribe `.evolve/criteria/proof.yaml` con `discriminating: true|false`, códigos de salida, extractos de salida y hashes SHA-256 de `criteria.yaml`, el comando de comprobación y los archivos de comprobación referenciados, y los controles. Un criterio calculado sin controles negativos no es discriminante. Cualquier cambio en `criteria.yaml`, la comprobación o sus controles deja obsoleta la prueba hasta que `harneloop criteria prove` se ejecute de nuevo.

<a id="profiles-providers-and-trials"></a>
## Perfiles, proveedores y ensayos

Los perfiles objetivo residen en `profiles/<name>.yaml` y se gestionan con `harneloop profile add`, `harneloop profile list` y `harneloop profile test`. Cada perfil declara su `adapter` de ejecución (`codex-cli`, `claude-cli`, `command` o el futuro `chat-api`), `model` y `effort` opcionales, `capability_tier` (`small`, `mid` o `frontier`), modo de `isolation` (`clean` está implementado actualmente; `native` y `production` quedan registrados como aún no implementados), `budget` (`wall_seconds`, `tool_calls`, `tokens`), una anulación opcional de `repair_turns` de la puerta de finalización (`--repair-turns`, que usa `3`, `2` o `1` por defecto según el nivel de capacidad) y `context_policy`. `harneloop profile test` verifica que el adaptador esté instalado y autenticado sin gastar una llamada al modelo cuando sea posible.

Los proveedores de espacio de trabajo aíslan la ejecución de ensayos tras cinco operaciones (`create`, `exec`, `export`, `reset` y `restore-pristine`) además de escrituras directas de archivos sin envoltorios de quoting de shell:

- `local-copy`: registra una instantánea prístina de solo lectura mediante el almacén de instantáneas de criterios y se ejecuta en una copia temporal sin modificar la carpeta fuente real;
- `docker`: lanza un contenedor desde una imagen declarada con el espacio de trabajo copiado o montado por bind desde una copia temporal, registra una instantánea prístina y limpia el contenedor después;
- `command`: delega las operaciones del espacio de trabajo en scripts proporcionados por el usuario declarados bajo `workspace_provider` en `environment/contract.yaml` mediante `harneloop environment connect`.

Los adaptadores objetivo limpios se ejecutan en entornos depurados (`codex-cli` ejecuta `codex exec --ephemeral --ignore-user-config --output-schema <file> --json` con un `CODEX_HOME` temporal que contiene solo una copia de `auth.json` eliminada inmediatamente después; `claude-cli` elimina `CLAUDE_*` y `ANTHROPIC_*`, se ejecuta desde un directorio de trabajo vacío con `--effort` pasado explícitamente y convierte los rechazos de cuenta en una parada `environment_blocked`; `command` ejecuta un script del usuario como objetivo).

`harneloop trial run <unit> --profile <p> --arm baseline|candidate [--candidate-id c] --task <ref> --trials N` prepara el espacio de trabajo y la instantánea prístina, inyecta material candidato orientado al objetivo solo en el brazo `candidate`, lanza el objetivo aplicando el presupuesto total, ejecuta la puerta de finalización del candidato cuando está activada, exige un registro de parada estructurado (convirtiendo salidas ausentes o malformadas en una parada `error`), ejecuta los criterios calculados de `criteria.yaml` contra los artefactos exportados como veredictos y registra `trials/trial-NNNN/` (`trial.yaml`, `stop.json`, `verdicts.json` y `gate.json` en el brazo candidato) vinculado a `runtime/runs/` y al intento activo. `trials/` está protegido de las capas candidatas y excluido de los paquetes thin. `harneloop trial status` informa ensayos activos o interrumpidos, y `harneloop trial stop` escribe un registro `operator_stop`. Cuando se pasan las opciones de juez (`--judge-profile`, `--probe-writer-profile` y `--fail-check-derive-profile` opcional), `harneloop trial run` invoca la canalización de juez y sondas en el plano de evaluación después de la ronda final de la puerta y registra `judge/`, `probes/` y veredictos `executed_probe`.

<a id="completion-gate-two-planes"></a>
## Puerta de finalización (dos planos)

La puerta de finalización y la canalización de veredictos existen en dos planos separados:

- **Plano del harness objetivo (puerta de finalización):** pertenece a un candidato y solo se activa cuando ese candidato declara un `agent-facing/gate.yaml` habilitado (o `gate.yaml`) dentro de `candidates/<id>/changes/`. El brazo `baseline` y los candidatos sin una configuración de puerta habilitada nunca la ejecutan. Un candidato de referencia listo para copiar se incluye en `examples/completion-gate/`.
- **Plano de evaluación (canalización de veredictos):** se ejecuta después de la ronda final de la puerta sobre el espacio de trabajo exportado, de forma idéntica tanto si la puerta estaba activada como desactivada. Los resultados de la puerta nunca se convierten en veredictos, y los veredictos nunca regresan al objetivo.

Cuando un objetivo controlado por una puerta se detiene con `reason: criteria_met`, la puerta vuelve a ejecutar el plan de comprobaciones declarado por el propio objetivo (`criteria[*].checks`) en copias temporales nuevas tanto del espacio de trabajo del objetivo como de la instantánea prístina del ensayo, usando el asistente de ejecución de controles con un entorno depurado (`HARNELOOP_UNIT` y los secretos del anfitrión eliminados). Las comprobaciones que fallan en la entrega se reportan como `failing`, las que también pasan en la instantánea prístina (o no la rechazan) se reportan como `non_discriminating`, y los criterios públicos sin una comprobación discriminante del objetivo se reportan como `uncovered`.

Si algo se reporta, la puerta relanza el objetivo en el mismo espacio de trabajo con la tarea original, el informe de la puerta y un recordatorio de emitir un nuevo registro de parada. Los adaptadores reutilizan la reanudación nativa de sesión cuando está disponible (`codex exec resume` dentro del `CODEX_HOME` temporal aislado del ensayo, `claude -p --resume` dentro del directorio de trabajo vacío del ensayo) y, en caso contrario, recurren a una invocación nueva con la retroalimentación. Los turnos de reparación terminan cuando ya no se reporta nada, cuando se alcanza `repair_turns` (anulación del perfil o valor por nivel de capacidad `3`/`2`/`1`, opcionalmente limitado por `max_repair_turns` en `gate.yaml`) o cuando se agota el presupuesto total compartido (`wall_seconds`, `tool_calls`, `tokens`).

**Regla de filtración:** la puerta solo ve las comprobaciones declaradas por el propio objetivo y los enunciados públicos de los criterios (`id`, `kind`, `statement`). Nunca ejecuta ni revela comandos de comprobación, valores esperados, controles o pruebas de `criteria.yaml`. El informe de cada ronda, la retroalimentación enviada, los metadatos del turno de reparación, el nuevo registro de parada y el presupuesto usado se escriben en `trials/trial-NNNN/gate.json`, y `trial.yaml` registra si la puerta se ejecutó, cuántas rondas se ejecutaron y el estado final de la puerta.

<a id="judging-probes-and-calibration"></a>
## Evaluación por jueces, sondas y calibración

`harneloop judge run` evalúa los artefactos entregados en el plano de evaluación mediante adaptadores limpios (`claude-cli`, `codex-cli` o `command`). El paquete solo contiene criterios públicos, una política de evaluación versionada (`judge-policy-v6.md` por defecto, anulable con `judges/policy.md`), los artefactos entregados y el diff desde la instantánea prístina. Por defecto excluye la transcripción del productor, el razonamiento, el autoinforme y cualquier respuesta de especificación en caché. La salida del juez registra para cada criterio el estado `met`, `violated` o `uncertain`, `verdict` y `p_pass` (registrados para análisis, nunca usados para el enrutamiento), y sondas propuestas con `scenario`, `observable`, `expect`, `clause`, `strength`, `drives_internals` y hechos nombrados. Cada cláusula de especificación citada en un hecho se verifica literalmente contra el texto de la especificación, y las revisiones se guardan en caché por `(artifact_hash, judge_config_hash)` bajo `.evolve/judge-cache/`.

**Enrutamiento por categoría de incertidumbre:** los criterios que tocan `concurrency`, `timing`, `ordering`, `performance`, `numeric_thresholds` o `external_data` (declarados con `uncertainty_categories` en `criteria.yaml` o detectados desde el texto del criterio) siempre se dirigen a sondas o computación sin importar la confianza del juez. Si el juez no propone ninguna sonda para ese criterio, el criterio queda abierto.

**Sondas en sandbox y filtrado:** `harneloop probe run` entrega solo la especificación, el contrato de sonda, las propuestas y la instantánea `original` a un escritor de sondas en sandbox (nunca `submission` ni `known_good`), luego ejecuta cada sonda en su propio proceso con su propio tiempo límite contra `submission`, `original` y el opcional `known_good`, registrando `observed`, `observed_doc`, `metrics`, el reservado `completion`, `drives_internals` y `wall_s` (`harneloop probe list` las inspecciona). El filtrado aplica una comprobación de finalización a `original` y `known_good` (nunca a `submission`, donde los hechos no medidos escalan como `unmeasured`), trata el `skip` dependiente de implementación como una observación, compara contra `known_good` (o aplica la regla de regresión cuando no se proporciona `known_good`), devuelve `FAIL` ante una regresión o un hecho `required` roto con `confidence >= 0.7`, devuelve `ESCALATE` ante un `required` de baja confianza (`< 0.7`), una diferencia `any` citada respecto de `original` a cualquier confianza o un fallo de `drives_internals` (las diferencias `any` no citadas se muestran sin escalar), y devuelve `PASS` en cualquier otro caso.

**Comprobación de FAIL:** cada `FAIL` se verifica tanto mediante una rederivación ciega (con solo la especificación, el escenario, el significado del hecho y la cita, nunca el valor esperado del juez) como mediante un segundo escritor nuevo para las sondas fallidas (dos ejecuciones). Ambos deben confirmarlo o el `FAIL` se convierte en `ESCALATE` (`disputed_fail`), nunca en `PASS`, y un `FAIL` nunca oculta escalaciones.

**Escalaciones y preguntas de especificación en caché:** las escalaciones se dividen en cuatro tipos (`permitted_behavior_differs`, `low_confidence_spec_edge`, `disputed_fail` y `unmeasured`), se agrupan por cláusula y escenario en `judges/spec-questions.json` y se responden una vez con `harneloop judge answer` (`--open` o `--require-value`; inspecciona con `harneloop judge questions`). Las respuestas en caché se aplican después del juicio como reglas a cada sujeto, incluido `known_good`, y nunca se entregan al juez.

**Calibración near-miss:** `harneloop judge calibrate` ejecuta una configuración de juez sobre al menos un negativo near-miss (que debe producir `FAIL`; una instantánea prístina por sí sola se rechaza) y entradas `known_good` opcionales (que deben producir `PASS`), guardando el resultado en el protegido `judges/<config-id>/calibration.json`. La calibración queda obsoleta cuando cambian el modelo o perfil, la política de evaluación o el conjunto de criterios.

<a id="verdicts-and-derived-outcomes"></a>
## Veredictos y resultados derivados

`harneloop verdict add` registra un veredicto sobre un criterio de una ejecución terminada, en `runtime/runs/<run-id>/verdicts.yaml`. La fuente indica qué respalda el veredicto:

| Fuente | Requiere | Decide |
| --- | --- | --- |
| `discriminating_check` | Evidencia (y control negativo cuando no existe una prueba de `criteria.yaml`) | Un fallo en cualquier criterio; un aprobado cuando lo respalda una prueba discriminante actual en `criteria.yaml` (o un control negativo nombrado en unidades sin `criteria.yaml`) |
| `executed_probe` | Evidencia | Un aprobado o un fallo en cualquier criterio |
| `check` | Evidencia | Siempre un fallo; un aprobado solo cuando el criterio tiene una prueba discriminante actual en `criteria.yaml` |
| `judge` | Una configuración de juez | Criterios evaluados y visuales puros sin categorías de incertidumbre que exijan sonda, una vez que el juez tiene una calibración actual |
| `human` | Una persona revisora | Criterios evaluados y visuales; un fallo cuenta en cualquier criterio |

La evidencia es un ID de artefacto de la ejecución o un archivo existente. Harneloop registra su SHA-256, y un aprobado deja de contar si su evidencia cambia después. Las sondas ejecutadas escriben veredictos `executed_probe`; los veredictos de juez deciden solo criterios `judged` y `visual` puros cuando la configuración del juez tiene una calibración actual en `judges/<config-id>/calibration.json`, y nunca aceptan criterios calculados o que exigen sonda solo por un PASS del juez.

`harneloop attempt plan` fija los criterios de `criteria.yaml` cuando existe. Los indicadores explícitos `--criterion ID=KIND:STATEMENT` (donde el tipo es `computed`, `judged` o `visual`) y la alternativa `--success-check` (`check-1`, `check-2`, etc.) siguen funcionando. Un criterio que el registro de parada reclama o que un veredicto nombra, pero que el plan no declara, cuenta como calculado.

`harneloop attempt conclude` deriva el resultado; el agente solo aporta la decisión y su motivo. Un criterio falla si falla algún veredicto decisivo, se aprueba si un veredicto decisivo aprueba, y en otro caso queda sin decidir. En unidades con `criteria.yaml`, un veredicto de comprobación calculada respalda `accept` solo cuando su criterio tiene una prueba discriminante actual. El resultado es `pass` cuando todos los criterios aprueban, `partial` cuando solo algunos aprueban, `fail` cuando ninguno aprueba y al menos uno falla, e `inconclusive` en otro caso. Los artefactos esperados ausentes convierten `pass` en `partial`. La decisión `accept` se rechaza salvo que el resultado sea `pass`.

La antigua opción `--outcome` está obsoleta. Se acepta con una advertencia, nunca se usa y se guarda como `claimed_outcome`; una versión posterior la rechazará.

<a id="drift-in-the-brief"></a>
## Desviaciones en el resumen

`harneloop brief` y `.evolve/SESSION_BRIEF.md` señalan:

- ejecuciones terminadas sin conclusión de intento que no se usan como evidencia de candidato ni como fila de benchmark;
- candidatos abiertos sin evidencia para su base actual tras N días: 7 por defecto, configurable con `harneloop settings set brief.stale_candidate_days N` o `--stale-after-days N`;
- paradas `false_completion`;
- paradas del operador con presupuesto restante, junto con sus notas;
- ensayos cuya parada final aún tenía comprobaciones de puerta de finalización no cubiertas o no discriminantes;
- criterios calculados en `criteria.yaml` que no están probados, no son discriminantes o tienen pruebas obsoletas;
- jueces usados sin calibración o jueces calibrados cuya calibración está obsoleta;
- escalaciones de sondas abiertas (agrupadas por tipo) y preguntas de especificación sin responder en `judges/spec-questions.json`;
- registros que no se pueden leer.

<a id="rollback"></a>
## Reversión

La reversión restaura una instantánea promovida anterior. Debe ser una acción del framework con procedencia, no una copia manual.

<a id="wait-and-stop"></a>
## Esperar y detener

El ciclo de vida de ejecución admite espera y parada explícitas.

La espera cubre artefactos retrasados, revisión humana, trabajos en cola, periodos de espera y reconstrucciones de infraestructura.

La parada cubre evidencia suficiente, estancamiento, límites de capacidades, necesidades de permisos o casos en que el siguiente paso útil depende de una persona o un sistema externo.

Consulta [Cómo funciona Harneloop](../framework-process.md) para el ciclo completo de evolución basado en artefactos.
