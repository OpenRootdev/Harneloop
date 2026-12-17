<a id="core-lifecycle"></a>
# Ciclo de vida central

<a id="harness-unit"></a>
## Unidade de harness

Uma unidade de harness é um diretório portátil com material reutilizável do harness e arquivos de controle do framework.

Arquivos obrigatórios:

```text
unit/
  unit.yaml
  UNIT_AGENT.md
  operational-map.md
  candidates/
  versions/
  provenance/
```

`operational-map.md` é o documento de orientação local da unidade. Registra o entendimento atual do agente: o que a unidade melhora, como usar o ambiente-alvo, quais artefatos ou evidências são úteis, como executar e reinicializar normalmente, lacunas de capacidade do agente operador, ferramentas da unidade ou do agente-alvo, pontos frágeis, premissas, questões em aberto e onde ficam as evidências anteriores. Deve orientar sem virar um procedimento rígido.

Pastas opcionais comuns:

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

Um candidato é um lote coerente de mudanças ou uma hipótese, não uma edição de arquivo nem um commit Git. Mudanças relacionadas de configuração, ferramentas, instruções ou validadores podem se acumular em um candidato quando devem ser testadas e promovidas juntas. Agentes podem manter vários candidatos abertos para problemas independentes, como uma melhoria do harness-alvo e um reparo separado da avaliação.

```text
candidates/cand-0001/
  candidate.yaml
  rationale.md
  changes/
  validation/
  evidence/
  notes.md
```

Mudanças candidatas são aplicadas pelo framework. Overlays de candidatos não podem editar caminhos protegidos como `unit.yaml`, `versions/`, `provenance/`, `.evolve/` ou `candidates/`.

Cada candidato atual declara:

- um plano de impacto: `target_harness`, `evaluation`, `infrastructure` ou `mixed`;
- um nível de validação: `structural`, `targeted`, `representative` ou `full`;
- uma etapa do ciclo de vida: `accumulating`, `ready`, `validating`, `needs_rebase`, `promoted` ou `rejected`;
- a versão promovida do harness na qual se baseia.

A validação é proporcional ao risco. Verificações estruturais servem para mudanças apenas de metadados; direcionadas, para reparos isolados de infraestrutura ou avaliadores; execuções representativas, para mudanças de comportamento do harness. Suítes completas de regressão ficam para mudanças amplas e marcos de lançamento. O agente pode escolher um nível mais forte, mas não deve repetir todo o benchmark de artefatos a cada edição incremental de configuração.

Mudanças na avaliação e no harness-alvo normalmente devem permanecer em candidatos separados, para que um juiz modificado não seja a única prova de melhoria de um harness modificado. Um candidato pode ficar em `accumulating` enquanto agrupa trabalho relacionado e passar a `ready` quando estiver coerente o bastante para validar.

<a id="promotion"></a>
## Promoção

A promoção aplica um overlay candidato pronto à unidade, cria um snapshot restaurável em `versions/` e atualiza a procedência. Versões promovidas permanecem lineares, mesmo quando o trabalho com candidatos é paralelo.

Se dois candidatos abertos compartilham a mesma base, promover um marca o outro como `needs_rebase`. Seus arquivos e histórico permanecem intactos, mas ele deve ser reconciliado com a nova versão e reunir evidências novas antes da promoção. Evidências anteriores permanecem como procedência e não atendem ao controle da nova versão-base.

A integridade das referências de evidências é verificada ao anexá-las e novamente na promoção. A execução e o artefato declarados devem existir, o arquivo armazenado do artefato deve continuar presente e qualquer arquivo de evidência diretamente referenciado deve existir. Evidências narrativas podem omitir essas referências.

<a id="run-integrity"></a>
## Integridade das execuções

Uma execução só é mutável enquanto seu status é `running`; artefatos podem ser anexados nessa fase. A primeira transição `run finish` bem-sucedida é terminal: adições posteriores de artefatos e tentativas repetidas de finalização são rejeitadas para impedir a reescrita silenciosa do resultado original.

<a id="stop-records"></a>
## Registros de parada

Cada parada, do alvo ou do operador, grava um registro de parada com `harneloop run stop`. Uma execução tem no máximo um, salvo como `runtime/runs/<run-id>/stop.yaml`. Ele contém:

- `reason`: `criteria_met`, `criteria_unmet_no_approach`, `budget_exhausted`, `environment_blocked`, `input_needed`, `operator_stop` ou `error`;
- `stopped_by`: `target` ou `operator`;
- cada critério com seu `claimed_status` (`met`, `unmet` ou `unknown`), `evidence_ref` opcional e `checks` opcionais declarados pelo alvo (strings de comando, listas de argumentos ou objetos estruturados de verificação; passáveis como `--check ID=COMMAND` no `harneloop run stop`);
- `budget_used` e `budget_remaining`;
- `unverified`, uma lista do que não foi verificado;
- `note`, texto livre.

Uma execução não pode ser finalizada como `stopped` até que seu registro de parada exista. O Harneloop confronta o registro de parada sempre que ele ou um veredito sobre a mesma execução é gravado. Uma parada `criteria_met` contradita por um veredito calculado é marcada como `false_completion`. Um `operator_stop` com orçamento restante exige uma nota; um orçamento restante não registrado conta como orçamento restante. `harneloop state stop` continua sendo um estado do ciclo de vida da unidade inteira, não uma parada de execução.

<a id="criteria-and-proofs"></a>
## Critérios e provas

Os critérios da unidade são declarados em `criteria.yaml` antes da primeira tentativa e gerenciados com `harneloop criteria add`, `harneloop criteria list`, `harneloop criteria snapshot` e `harneloop criteria prove`. Cada critério registra:

- `id`, `statement` e `source` (a linha da especificação ou as palavras do usuário);
- `kind`: `computed`, `judged` ou `visual`;
- para critérios `computed`: `command` (string de shell ou lista de argumentos), `expected` (código de saída, correspondência de stdout ou `threshold` numérico) e `timeout_seconds` opcional;
- `negative_controls` que uma verificação calculada deve rejeitar: `pristine` (um caminho declarado ou um snapshot somente leitura registrado em `runtime/criteria/snapshots/` com `harneloop criteria snapshot`), `mutation` (um script ou comando aplicado a uma cópia temporária do workspace) ou `artifact` (um arquivo degradado ou substituído colocado em uma cópia temporária);
- `positive_controls` opcionais (entradas `workspace`, `mutation` ou `artifact` sabidamente boas) que a verificação deve aprovar.

`harneloop criteria prove` executa cada verificação calculada contra cada um de seus controles em cópias temporárias novas, nunca no workspace real, e grava `.evolve/criteria/proof.yaml` com `discriminating: true|false`, códigos de saída, trechos de saída e hashes SHA-256 de `criteria.yaml`, do comando de verificação e dos arquivos de verificação referenciados, e dos controles. Um critério calculado sem controles negativos não é discriminante. Qualquer mudança em `criteria.yaml`, na verificação ou em seus controles torna a prova obsoleta até que `harneloop criteria prove` execute novamente.

<a id="profiles-providers-and-trials"></a>
## Perfis, provedores e ensaios

Os perfis-alvo ficam em `profiles/<name>.yaml` e são gerenciados com `harneloop profile add`, `harneloop profile list` e `harneloop profile test`. Cada perfil declara seu `adapter` de execução (`codex-cli`, `claude-cli`, `command` ou futuro `chat-api`), `model` e `effort` opcionais, `capability_tier` (`small`, `mid` ou `frontier`), modo de `isolation` (`clean` está implementado; `native` e `production` ficam registrados como ainda não implementados), `budget` (`wall_seconds`, `tool_calls`, `tokens`), substituição opcional de `repair_turns` do portão de conclusão (`--repair-turns`, com padrão `3`, `2` ou `1` conforme o nível de capacidade) e `context_policy`. `harneloop profile test` verifica se o adaptador está instalado e autenticado sem gastar uma chamada de modelo sempre que possível.

Os provedores de workspace isolam a execução dos ensaios atrás de cinco operações (`create`, `exec`, `export`, `reset` e `restore-pristine`), além de gravações diretas de arquivos sem wrappers de quoting de shell:

- `local-copy`: registra um snapshot imaculado somente leitura por meio do armazenamento de snapshots de critérios e executa em uma cópia temporária sem modificar a pasta-fonte real;
- `docker`: inicia um contêiner a partir de uma imagem declarada com o workspace copiado ou montado por bind a partir de uma cópia temporária, registra um snapshot imaculado e limpa o contêiner depois;
- `command`: delega operações do workspace a scripts fornecidos pelo usuário declarados em `workspace_provider` no `environment/contract.yaml` via `harneloop environment connect`.

Os adaptadores-alvo limpos executam em ambientes depurados (`codex-cli` executa `codex exec --ephemeral --ignore-user-config --output-schema <file> --json` com um `CODEX_HOME` temporário contendo apenas uma cópia de `auth.json` removida logo em seguida; `claude-cli` remove `CLAUDE_*` e `ANTHROPIC_*`, executa de um diretório vazio com `--effort` passado explicitamente e mapeia recusas de conta para uma parada `environment_blocked`; `command` executa um script do usuário como alvo).

`harneloop trial run <unit> --profile <p> --arm baseline|candidate [--candidate-id c] --task <ref> --trials N` prepara o workspace e o snapshot imaculado, injeta material candidato voltado ao alvo somente no braço `candidate`, inicia o alvo impondo o orçamento geral, executa o portão de conclusão do candidato quando ativado, exige um registro estruturado de parada (convertendo saída ausente ou malformada em uma parada `error`), executa critérios calculados de `criteria.yaml` contra artefatos exportados como vereditos e grava `trials/trial-NNNN/` (`trial.yaml`, `stop.json`, `verdicts.json` e `gate.json` no braço candidato) vinculados a `runtime/runs/` e à tentativa ativa. `trials/` é protegido de overlays de candidatos e excluído de pacotes thin. `harneloop trial status` relata ensaios ativos ou interrompidos, e `harneloop trial stop` grava um registro `operator_stop`. Quando opções de juiz (`--judge-profile`, `--probe-writer-profile` e `--fail-check-derive-profile` opcional) são passadas, `harneloop trial run` invoca o pipeline de juiz e sondas no plano de avaliação após a rodada final do portão e registra `judge/`, `probes/` e vereditos `executed_probe`.

<a id="completion-gate-two-planes"></a>
## Portão de conclusão (dois planos)

O portão de conclusão e o pipeline de vereditos vivem em dois planos separados:

- **Plano do harness-alvo (portão de conclusão):** pertence a um candidato e só é ativado quando esse candidato declara um `agent-facing/gate.yaml` habilitado (ou `gate.yaml`) dentro de `candidates/<id>/changes/`. O braço `baseline` e candidatos sem configuração habilitada de portão nunca o executam. Um candidato de referência pronto para copiar está em `examples/completion-gate/`.
- **Plano de avaliação (pipeline de vereditos):** executa depois da rodada final do portão no workspace exportado, da mesma forma com o portão ligado ou desligado. Resultados do portão nunca viram vereditos, e vereditos nunca retornam ao alvo.

Quando um alvo com portão para com `reason: criteria_met`, o portão reexecuta o plano de verificações declarado pelo próprio alvo (`criteria[*].checks`) em cópias temporárias novas do workspace do alvo e do snapshot imaculado do ensaio usando o auxiliar de execução de controles com ambiente depurado (`HARNELOOP_UNIT` e segredos do host removidos). Verificações que falham na submissão são relatadas como `failing`, verificações que também passam no snapshot imaculado (ou deixam de rejeitá-lo) são relatadas como `non_discriminating`, e critérios públicos sem uma verificação discriminante do alvo são relatados como `uncovered`.

Se algo for relatado, o portão relança o alvo no mesmo workspace com a tarefa original, o relatório do portão e um lembrete para emitir um novo registro de parada. Os adaptadores reutilizam a retomada nativa de sessão quando disponível (`codex exec resume` dentro do `CODEX_HOME` temporário isolado do ensaio, `claude -p --resume` dentro do diretório de trabalho vazio do ensaio) e, caso contrário, recorrem a uma nova invocação com o feedback. As rodadas de reparo param quando nada mais é relatado, quando `repair_turns` é alcançado (substituição do perfil ou padrão por nível de capacidade `3`/`2`/`1`, opcionalmente limitado por `max_repair_turns` em `gate.yaml`) ou quando o orçamento geral compartilhado (`wall_seconds`, `tool_calls`, `tokens`) se esgota.

**Regra de vazamento:** o portão vê somente as verificações declaradas pelo próprio alvo e as declarações públicas dos critérios (`id`, `kind`, `statement`). Ele nunca executa nem revela comandos de verificação, valores esperados, controles ou provas de `criteria.yaml`. O relatório de cada rodada, o feedback enviado, os metadados da rodada de reparo, o novo registro de parada e o orçamento usado são gravados em `trials/trial-NNNN/gate.json`, e `trial.yaml` registra se o portão executou, quantas rodadas ocorreram e o estado final do portão.

<a id="judging-probes-and-calibration"></a>
## Julgamento, sondas e calibração

`harneloop judge run` avalia artefatos submetidos no plano de avaliação por adaptadores limpos (`claude-cli`, `codex-cli` ou `command`). O pacote contém apenas critérios públicos, uma política de pontuação versionada (padrão `judge-policy-v6.md`, substituível por `judges/policy.md`), os artefatos submetidos e o diff do snapshot imaculado. Por padrão, exclui a transcrição do produtor, raciocínio, autorrelato e quaisquer respostas de especificação em cache. A saída do juiz registra status `met`, `violated` ou `uncertain` por critério, `verdict` e `p_pass` (registrado para análise, nunca usado no roteamento) e sondas propostas com `scenario`, `observable`, `expect`, `clause`, `strength`, `drives_internals` e fatos nomeados. Cada cláusula da especificação citada em um fato é verificada literalmente contra o texto da especificação, e as revisões são cacheadas por `(artifact_hash, judge_config_hash)` em `.evolve/judge-cache/`.

**Roteamento por categoria de incerteza:** critérios que tocam `concurrency`, `timing`, `ordering`, `performance`, `numeric_thresholds` ou `external_data` (declarados com `uncertainty_categories` em `criteria.yaml` ou detectados no texto do critério) sempre são encaminhados a sondas ou computação, independentemente da confiança do juiz. Se o juiz não propuser uma sonda para tal critério, ele permanece aberto.

**Sondas em sandbox e triagem:** `harneloop probe run` entrega apenas a especificação, o contrato de sonda, as propostas e o snapshot `original` a um writer de sondas em sandbox (nunca `submission` ou `known_good`), depois executa cada sonda em seu próprio processo com seu próprio timeout contra `submission`, `original` e `known_good` opcional, registrando `observed`, `observed_doc`, `metrics`, o campo reservado `completion`, `drives_internals` e `wall_s` (`harneloop probe list` inspeciona esses dados). A triagem aplica uma verificação de conclusão em `original` e `known_good` (nunca em `submission`, onde fatos não medidos escalam como `unmeasured`), trata `skip` dependente de implementação como observação, compara com `known_good` (ou aplica a regra de regressão quando nenhum `known_good` é fornecido), retorna `FAIL` em regressão ou em um fato `required` quebrado com `confidence >= 0.7`, retorna `ESCALATE` em `required` de baixa confiança (`< 0.7`), diferença `any` citada em relação a `original` em qualquer confiança ou falha de `drives_internals` (diferenças `any` não citadas são mostradas sem escalar) e retorna `PASS` nos demais casos.

**Verificação de FAIL:** todo `FAIL` é verificado tanto por uma rederivação cega (recebendo apenas a especificação, o cenário, o significado do fato e a citação, nunca o valor esperado pelo juiz) quanto por um segundo writer novo para as sondas que falharam (duas execuções). Ambos precisam confirmar; caso contrário, o `FAIL` vira `ESCALATE` (`disputed_fail`), nunca `PASS`, e um `FAIL` nunca oculta escalonamentos.

**Escalonamentos e perguntas de especificação em cache:** os escalonamentos são de quatro tipos (`permitted_behavior_differs`, `low_confidence_spec_edge`, `disputed_fail` e `unmeasured`), agrupados por cláusula e cenário em `judges/spec-questions.json`, e respondidos uma vez com `harneloop judge answer` (`--open` ou `--require-value`; inspecione com `harneloop judge questions`). Respostas em cache são aplicadas após o julgamento como regras a todo sujeito, incluindo `known_good`, e nunca são entregues ao juiz.

**Calibração por negativos de quase acerto:** `harneloop judge calibrate` executa uma configuração de juiz em pelo menos um negativo de quase acerto (que deve produzir `FAIL`; um snapshot imaculado sozinho é rejeitado) e entradas `known_good` opcionais (que devem produzir `PASS`), armazenando o resultado no arquivo protegido `judges/<config-id>/calibration.json`. A calibração fica obsoleta quando o modelo ou perfil, a política de pontuação ou o conjunto de critérios muda.

<a id="verdicts-and-derived-outcomes"></a>
## Vereditos e resultados derivados

`harneloop verdict add` registra um veredito sobre um critério de uma execução finalizada, em `runtime/runs/<run-id>/verdicts.yaml`. A fonte indica o que sustenta o veredito:

| Fonte | Exige | Decide |
| --- | --- | --- |
| `discriminating_check` | Evidência (e controle negativo quando não existe prova em `criteria.yaml`) | Uma falha em qualquer critério; uma aprovação quando respaldada por uma prova discriminante atual em `criteria.yaml` (ou controle negativo nomeado em unidades sem `criteria.yaml`) |
| `executed_probe` | Evidência | Uma aprovação ou uma falha em qualquer critério |
| `check` | Evidência | Sempre uma falha; uma aprovação somente quando o critério tem uma prova discriminante atual em `criteria.yaml` |
| `judge` | Uma configuração de juiz | Critérios puramente avaliados e visuais sem categorias de incerteza que exigem sonda, desde que o juiz tenha calibração atual |
| `human` | Uma pessoa revisora | Critérios avaliados e visuais; uma falha conta em qualquer critério |

A evidência é um ID de artefato da execução ou um arquivo existente. O Harneloop registra seu SHA-256, e uma aprovação deixa de contar se sua evidência mudar depois. Sondas executadas gravam vereditos `executed_probe`; vereditos de juiz decidem apenas critérios puramente `judged` e `visual` quando a configuração do juiz tem calibração atual em `judges/<config-id>/calibration.json`, e nunca aceitam critérios calculados ou que exigem sonda somente com PASS do juiz.

`harneloop attempt plan` fixa critérios de `criteria.yaml` quando ele existe. As flags explícitas `--criterion ID=KIND:STATEMENT` (em que o tipo é `computed`, `judged` ou `visual`) e o fallback `--success-check` (`check-1`, `check-2` e assim por diante) continuam funcionando. Um critério que o registro de parada reivindica ou que um veredito nomeia, mas que o plano não declara, conta como calculado.

`harneloop attempt conclude` deriva o resultado; o agente fornece apenas a decisão e seu motivo. Um critério falha se algum veredito decisivo falha, é aprovado se um veredito decisivo aprova e, caso contrário, fica indeciso. Em unidades com `criteria.yaml`, um veredito de verificação calculada sustenta `accept` somente quando seu critério tem uma prova discriminante atual. O resultado é `pass` quando todos os critérios são aprovados, `partial` quando só alguns são, `fail` quando nenhum é aprovado e pelo menos um falha, e `inconclusive` nos demais casos. Artefatos esperados ausentes transformam `pass` em `partial`. A decisão `accept` é recusada, a menos que o resultado seja `pass`.

A antiga opção `--outcome` está obsoleta. Ela é aceita com um aviso, nunca usada e salva como `claimed_outcome`; uma versão futura a rejeitará.

<a id="drift-in-the-brief"></a>
## Desvios no resumo

`harneloop brief` e `.evolve/SESSION_BRIEF.md` sinalizam:

- execuções finalizadas sem conclusão de tentativa que não são usadas como evidência de candidato nem como linha de benchmark;
- candidatos abertos sem evidência para sua base atual após N dias: 7 por padrão, configurável com `harneloop settings set brief.stale_candidate_days N` ou `--stale-after-days N`;
- paradas `false_completion`;
- paradas do operador com orçamento restante, junto com suas notas;
- ensaios cuja parada final ainda tinha verificações do portão de conclusão sem cobertura ou não discriminantes;
- critérios calculados em `criteria.yaml` que não têm prova, não são discriminantes ou têm provas obsoletas;
- juízes usados sem calibração, ou juízes calibrados cuja calibração ficou obsoleta;
- escalonamentos de sondas em aberto (agrupados por tipo) e perguntas de especificação sem resposta em `judges/spec-questions.json`;
- registros que não podem ser lidos.

<a id="rollback"></a>
## Reversão

A reversão restaura um snapshot promovido anterior. Deve ser uma ação do framework com procedência, não uma cópia manual.

<a id="wait-and-stop"></a>
## Aguardar e parar

O ciclo de vida de execução suporta espera e parada explícitas.

A espera cobre artefatos atrasados, revisão humana, trabalhos em fila, períodos de espera e reconstruções de infraestrutura.

A parada cobre evidências suficientes, estagnação, limites de capacidade, necessidades de permissão ou casos em que o próximo passo útil depende de uma pessoa ou sistema externo.

Veja [Como o Harneloop funciona](../framework-process.md) para o ciclo completo de evolução orientada por artefatos.
