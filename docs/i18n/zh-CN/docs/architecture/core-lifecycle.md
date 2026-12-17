<a id="core-lifecycle"></a>
# 核心生命周期

<a id="harness-unit"></a>
## Harness 单元

harness 单元是一个可移植目录，包含可复用的 harness 材料和框架控制文件。

必需文件：

```text
unit/
  unit.yaml
  UNIT_AGENT.md
  operational-map.md
  candidates/
  versions/
  provenance/
```

`operational-map.md` 是单元内的导航文档，记录代理的当前理解：单元要改进什么、目标环境如何使用、哪些产物或证据有用、通常如何运行与重置、操作代理的能力缺口、单元或目标代理工具、已知脆弱点、假设、未决问题及既有证据的位置。它应引导代理，而不是成为僵硬流程。

常见可选目录：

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
## 候选项

候选是一批连贯变更或一个假设，不是单次文件编辑或 Git 提交。应一起测试和提升的相关设置、工具、指令或验证器变更可积累在同一候选中。针对独立问题，代理可同时保留多个候选，例如目标 harness 改进和独立的评估修复。

```text
candidates/cand-0001/
  candidate.yaml
  rationale.md
  changes/
  validation/
  evidence/
  notes.md
```

候选变更通过框架应用。候选覆盖层不能编辑 `unit.yaml`、`versions/`、`provenance/`、`.evolve/` 或 `candidates/` 等受保护路径。

当前每个候选声明：

- 影响层面：`target_harness`、`evaluation`、`infrastructure` 或 `mixed`；
- 验证层级：`structural`、`targeted`、`representative` 或 `full`；
- 生命周期阶段：`accumulating`、`ready`、`validating`、`needs_rebase`、`promoted` 或 `rejected`；
- 它基于的已提升 harness 版本。

验证与风险成比例。仅元数据变更适合结构检查；独立基础设施或评估器修复适合定向检查；改变 harness 行为的工作适合代表性运行。完整回归套件用于广泛变更和发布检查点。代理可以选择更强层级，但不应为每次增量设置修改重跑整个产物基准。

评估与目标 harness 的变更通常应使用独立候选，以免修改过的评判者成为修改过的 harness 改善的唯一证据。候选可在积累相关工作时保持 `accumulating`，待足够连贯可验证时再转为 `ready`。

<a id="promotion"></a>
## 提升

提升将一个就绪候选覆盖层应用到 harness 单元，在 `versions/` 下创建可恢复快照，并更新来源记录。即使候选并行开发，已提升版本仍保持线性。

如果两个开放候选共享同一基线，提升一个会将另一个标记为 `needs_rebase`。它的文件与历史保留，但提升前必须与新版本协调并收集新证据。旧证据仍作为来源记录，不能满足新基线版本的门槛。

证据引用在附加时以及提升时再次进行完整性检查。声明的运行和产物必须存在，产物存储文件必须仍存在，直接引用的证据文件也必须存在。叙述性证据可以不包含这些引用。

<a id="run-integrity"></a>
## 运行完整性

运行仅在状态为 `running` 时可修改，此时可附加产物。第一次成功的 `run finish` 转换是终态；之后添加产物和重复结束都会被拒绝，防止悄悄改写原始结果。

<a id="stop-records"></a>
## 停止记录

每次停止，无论由目标还是由操作员发起，都会通过 `harneloop run stop` 写入一条停止记录。一次运行最多有一条，保存为 `runtime/runs/<run-id>/stop.yaml`。其中包含：

- `reason`：`criteria_met`、`criteria_unmet_no_approach`、`budget_exhausted`、`environment_blocked`、`input_needed`、`operator_stop` 或 `error`；
- `stopped_by`：`target` 或 `operator`；
- 每项标准及其 `claimed_status`（`met`、`unmet` 或 `unknown`）、可选的 `evidence_ref`，以及目标声明的可选 `checks`（命令字符串、参数列表或结构化检查对象；可作为 `--check ID=COMMAND` 传给 `harneloop run stop`）；
- `budget_used` 与 `budget_remaining`；
- `unverified`，未检查内容的列表；
- `note`，自由文本。

在停止记录存在之前，运行不能以 `stopped` 结束。每当停止记录本身或同一运行的裁定被写入时，Harneloop 都会交叉核对停止记录。被计算型裁定否定的 `criteria_met` 停止会被标记为 `false_completion`。仍有预算的 `operator_stop` 必须附带说明；未记录的剩余预算视为仍有预算。`harneloop state stop` 仍是整个单元的生命周期状态，而不是运行停止。

<a id="criteria-and-proofs"></a>
## 标准与证明

单元标准在首次试验前于 `criteria.yaml` 中声明，并用 `harneloop criteria add`、`harneloop criteria list`、`harneloop criteria snapshot` 和 `harneloop criteria prove` 管理。每项标准记录：

- `id`、`statement` 和 `source`（规范行或用户原话）；
- `kind`：`computed`、`judged` 或 `visual`；
- 对 `computed` 标准：`command`（shell 字符串或参数列表）、`expected`（退出码、stdout 匹配或数值 `threshold`）以及可选的 `timeout_seconds`；
- 计算型检查必须拒绝的 `negative_controls`：`pristine`（声明的路径，或记录在 `runtime/criteria/snapshots/` 下、由 `harneloop criteria snapshot` 捕获的只读快照）、`mutation`（应用于工作区临时副本的脚本或命令）或 `artifact`（放入临时副本中的退化或替换文件）；
- 可选的 `positive_controls`（已知良好的 `workspace`、`mutation` 或 `artifact` 输入），检查必须通过它们。

`harneloop criteria prove` 在全新的临时副本中针对每个控制项运行每个计算型检查，绝不触碰真实工作区，并将结果写入 `.evolve/criteria/proof.yaml`：`discriminating: true|false`、退出码、输出摘录，以及 `criteria.yaml`、检查命令与被引用检查文件和控制项的 SHA-256 哈希。没有反向对照的计算型标准不具有区分性。对 `criteria.yaml`、检查或其控制项的任何更改都会使证明过期，直到再次运行 `harneloop criteria prove`。

<a id="profiles-providers-and-trials"></a>
## 配置文件、提供器与试验

目标配置文件位于 `profiles/<name>.yaml`，并使用 `harneloop profile add`、`harneloop profile list` 和 `harneloop profile test` 管理。每个配置文件声明其运行时 `adapter`（`codex-cli`、`claude-cli`、`command` 或未来的 `chat-api`）、可选的 `model` 与 `effort`、`capability_tier`（`small`、`mid` 或 `frontier`）、`isolation` 模式（目前实现 `clean`；`native` 和 `production` 记录为尚未实现）、`budget`（`wall_seconds`、`tool_calls`、`tokens`）、完成门槛 `repair_turns` 的可选覆盖（`--repair-turns`，按能力层级默认为 `3`、`2` 或 `1`）以及 `context_policy`。`harneloop profile test` 在可能的情况下不消耗模型调用，即可验证适配器已安装并完成认证。

工作区提供器通过五种操作（`create`、`exec`、`export`、`reset` 和 `restore-pristine`）以及无 shell 引号包装器的直接文件写入来隔离试验执行：

- `local-copy`：通过标准快照存储记录只读纯净快照，并在临时副本中运行，不修改真实源目录；
- `docker`：从声明的镜像启动容器，将工作区从临时副本复制或绑定挂载进去，记录纯净快照，并在之后清理容器；
- `command`：将工作区操作委托给在 `workspace_provider` 下、于 `environment/contract.yaml` 中通过 `harneloop environment connect` 声明的用户提供脚本。

干净的目标适配器在净化环境中运行（`codex-cli` 运行 `codex exec --ephemeral --ignore-user-config --output-schema <file> --json`，并使用临时的 `CODEX_HOME`，其中只含一份随后立即删除的 `auth.json` 副本；`claude-cli` 清除 `CLAUDE_*` 和 `ANTHROPIC_*`，从空工作目录运行并显式传入 `--effort`，还将账户拒绝映射为 `environment_blocked` 停止；`command` 将用户脚本作为目标运行）。

`harneloop trial run <unit> --profile <p> --arm baseline|candidate [--candidate-id c] --task <ref> --trials N` 准备工作区与纯净快照，仅在 `candidate` 臂注入候选的面向目标材料，在强制执行总体预算的同时启动目标，启用时运行候选的完成门槛，要求结构化停止记录（将缺失或格式错误的输出转换为 `error` 停止），针对导出的产物将 `criteria.yaml` 中的计算型标准作为裁定运行，并记录 `trials/trial-NNNN/`（`trial.yaml`、`stop.json`、`verdicts.json`，候选臂还有 `gate.json`），且链接到 `runtime/runs/` 和活动尝试。`trials/` 受保护，候选覆盖层不能修改，并会从 thin 包中排除。`harneloop trial status` 报告进行中或中断的试验，`harneloop trial stop` 写入 `operator_stop` 记录。当传入评判器选项（`--judge-profile`、`--probe-writer-profile` 和可选的 `--fail-check-derive-profile`）时，`harneloop trial run` 会在最后一轮完成门槛之后，在评估平面调用评判器与探针流水线，并记录 `judge/`、`probes/` 和 `executed_probe` 裁定。

<a id="completion-gate-two-planes"></a>
## 完成门槛（两个平面）

完成门槛与裁定流水线位于两个相互分离的平面：

- **目标 harness 平面（完成门槛）：** 由候选拥有，并且仅当该候选声明了已启用的 `agent-facing/gate.yaml`（或 `gate.yaml`）时才启用；该声明位于 `candidates/<id>/changes/` 内。`baseline` 臂以及没有已启用门槛配置的候选永远不会运行它。`examples/completion-gate/` 中提供了可直接复制的参考候选。
- **评估平面（裁定流水线）：** 无论门槛开启与否，都在最后一轮门槛之后对导出的工作区以相同方式运行。门槛结果绝不会成为裁定，裁定也绝不会反馈给目标。

当带门槛的目标以 `reason: criteria_met` 停止时，门槛会重新运行目标自己声明的检查计划（`criteria[*].checks`），运行位置是目标工作区和试验纯净快照的全新临时副本，并使用控制运行助手和净化环境（移除 `HARNELOOP_UNIT` 与主机秘密）。在提交物上失败的检查报告为 `failing`；在纯净快照上也能通过（或未能拒绝快照）的检查报告为 `non_discriminating`；没有区分性目标检查的公开标准报告为 `uncovered`。

如果有任何报告，门槛会在同一工作区重新启动目标，并附带原始任务、门槛报告以及发出新停止记录的提醒。适配器在可用时复用原生会话恢复（`codex exec resume` 在试验隔离的临时 `CODEX_HOME` 内，`claude -p --resume` 在试验的空工作目录内），否则回退为携带反馈的新调用。修复轮次会在不再有任何报告、达到 `repair_turns`（配置文件覆盖值或按能力层级默认 `3`/`2`/`1`，可再由 `max_repair_turns`（在 `gate.yaml` 中）限制）或共享总预算（`wall_seconds`、`tool_calls`、`tokens`）耗尽时停止。

**泄漏规则：** 门槛只能看到目标自己声明的检查和公开标准陈述（`id`、`kind`、`statement`）。它绝不运行或泄露 `criteria.yaml` 的检查命令、期望值、控制项或证明。每轮报告、发送的反馈、修复轮元数据、新停止记录和已用预算都会写入 `trials/trial-NNNN/gate.json`，而 `trial.yaml` 记录门槛是否运行、运行了多少轮以及最终门槛状态。

<a id="judging-probes-and-calibration"></a>
## 评判、探针与校准

`harneloop judge run` 通过干净适配器（`claude-cli`、`codex-cli` 或 `command`）在评估平面评估提交产物。数据包只包含公开标准、带版本的评分策略（默认 `judge-policy-v6.md`，可由 `judges/policy.md` 覆盖）、提交产物以及相对纯净快照的 diff。默认排除生产者转录、推理、自我报告和任何缓存的规范答案。评判器输出记录每项标准的 `met`、`violated` 或 `uncertain` 状态、`verdict` 与 `p_pass`（仅记录用于分析，绝不用于路由），以及带有 `scenario`、`observable`、`expect`、`clause`、`strength`、`drives_internals` 和命名事实的建议探针。事实中引用的每条规范条款都会对照规范文本逐字验证，评审按 `(artifact_hash, judge_config_hash)` 缓存在 `.evolve/judge-cache/` 下。

**按不确定性类别路由：** 涉及 `concurrency`、`timing`、`ordering`、`performance`、`numeric_thresholds` 或 `external_data` 的标准（用 `uncertainty_categories` 在 `criteria.yaml` 中声明，或从标准文本检测）无论评判器置信度如何，都始终路由到探针或计算。若评判器没有为这类标准提出探针，该标准保持开放。

**沙盒探针与筛查：** `harneloop probe run` 只把规范、探针契约、提案和 `original` 快照交给沙盒探针编写器（绝不提供 `submission` 或 `known_good`），然后让每个探针在独立进程中以独立超时针对 `submission`、`original` 和可选的 `known_good` 执行，并记录 `observed`、`observed_doc`、`metrics`、保留字段 `completion`、`drives_internals` 和 `wall_s`（可用 `harneloop probe list` 检查）。筛查在 `original` 和 `known_good` 上应用完成检查（绝不在 `submission` 上应用；其中未测量的事实会以 `unmeasured` 上报），将实现相关的 `skip` 视为观察结果，对照 `known_good` 筛查（未提供 `known_good` 时应用回归规则）；`FAIL` 的返回条件是回归或损坏的 `required` 事实达到 `confidence >= 0.7`，`ESCALATE` 的返回条件是低置信度 `required`（`< 0.7`）、在任何置信度下引用的 `any` 与 `original` 存在差异，或 `drives_internals` 失败（未引用的 `any` 差异会显示但不升级）；其他情况返回 `PASS`。

**FAIL 检查：** 每个 `FAIL` 都会同时通过盲重推导（只提供规范、场景、事实含义和引用，绝不提供评判器期望值）和失败探针的新第二编写器（执行两次）验证。两者都必须确认，否则该 `FAIL` 变为 `ESCALATE`（`disputed_fail`），绝不会变为 `PASS`；`FAIL` 也绝不会掩盖上报项。

**上报与缓存的规范问题：** 上报分为四类（`permitted_behavior_differs`、`low_confidence_spec_edge`、`disputed_fail` 和 `unmeasured`），在 `judges/spec-questions.json` 中按条款和场景分组，并用 `harneloop judge answer`（`--open` 或 `--require-value`；用 `harneloop judge questions` 检查）回答一次。缓存答案作为评判后规则应用于包括 `known_good` 在内的每个对象，绝不交给评判器。

**近似失败校准：** `harneloop judge calibrate` 在至少一个近似失败负例（必须 `FAIL`；单独的纯净快照会被拒绝）和可选 `known_good` 输入（必须 `PASS`）上运行评判器配置，并将结果保存在受保护的 `judges/<config-id>/calibration.json` 中。模型或配置文件、评分策略或标准集变化时，校准会过期。

<a id="verdicts-and-derived-outcomes"></a>
## 裁定与推导结果

`harneloop verdict add` 针对已结束运行的一项标准记录一条裁定，保存在 `runtime/runs/<run-id>/verdicts.yaml`。来源说明裁定的依据：

| 来源 | 需要 | 可决定 |
| --- | --- | --- |
| `discriminating_check` | 证据（当不存在 `criteria.yaml` 证明时还需要反向对照） | 任何标准的失败；有 `criteria.yaml` 中当前有效的区分性证明支持时为通过（没有 `criteria.yaml` 的单元则为指定的反向对照） |
| `executed_probe` | 证据 | 任何标准的通过或失败 |
| `check` | 证据 | 始终可决定失败；仅当该标准在 `criteria.yaml` 中有当前有效的区分性证明时才可决定通过 |
| `judge` | 评判器配置 | 没有探针必需不确定性类别的纯评判型和视觉型标准，前提是评判器具有当前校准 |
| `human` | 审查人 | 评判型和视觉型标准；失败对任何标准都有效 |

证据是运行的产物 ID 或现有文件。Harneloop 记录其 SHA-256；若证据之后发生变化，对应的通过不再计入。已执行探针写入 `executed_probe` 裁定；评判器裁定只决定纯 `judged` 和 `visual` 标准，且评判器配置必须在 `judges/<config-id>/calibration.json` 中具有当前校准，并且绝不仅凭评判器 PASS 接受计算型或探针必需标准。

`harneloop attempt plan` 在 `criteria.yaml` 存在时冻结其中的标准。显式的 `--criterion ID=KIND:STATEMENT` 标志（类型为 `computed`、`judged` 或 `visual`）以及 `--success-check` 回退（`check-1`、`check-2` 等）仍可使用。停止记录声明或裁定提及、但计划未声明的标准，按计算型处理。

`harneloop attempt conclude` 推导结果；代理只提供决定及其理由。任一决定性裁定失败，则该标准失败；有决定性裁定通过，则该标准通过；否则为未决。在有 `criteria.yaml` 的单元中，计算型检查裁定只有当其标准具有当前有效的区分性证明时才支持 `accept`。所有标准都通过时结果为 `pass`，只有部分通过时为 `partial`，没有通过且至少一项失败时为 `fail`，其余情况为 `inconclusive`。缺少预期产物会把 `pass` 变为 `partial`。`accept` 决定会被拒绝，除非结果为 `pass`。

旧的 `--outcome` 选项已弃用。它会带警告被接受，但从不使用，并保存为 `claimed_outcome`；后续版本将拒绝它。

<a id="drift-in-the-brief"></a>
## 简报中的偏差

`harneloop brief` 和 `.evolve/SESSION_BRIEF.md` 会标出：

- 没有尝试结论、也未用作候选证据或基准测试行的已结束运行；
- 在当前基线上 N 天后仍无证据的开放候选：默认 7 天，可通过 `harneloop settings set brief.stale_candidate_days N` 或 `--stale-after-days N` 设置；
- `false_completion` 停止；
- 仍有预算的操作员停止及其说明；
- 最终停止时仍有未覆盖或不具区分性的完成门槛检查的试验；
- `criteria.yaml` 中未证明、不具区分性或证明已过期的计算型标准；
- 未经校准就使用的评判器，或校准已过期的已校准评判器；
- 未解决的探针上报（按类型分组）以及 `judges/spec-questions.json` 中未回答的规范问题；
- 无法读取的记录。

<a id="rollback"></a>
## 回滚

回滚恢复先前已提升的快照。它应是带有来源记录的框架操作，而不是手工复制。

<a id="wait-and-stop"></a>
## 等待与停止

运行生命周期支持显式等待和停止。

等待涵盖产物延迟、人工审查、排队任务、冷却期和基础设施重建。

停止涵盖证据充分、进展停滞、能力边界问题、权限需求，以及下一有用步骤依赖人或外部系统的情况。

完整的产物感知演化循环见 [Harneloop 的工作方式](../framework-process.md)。
