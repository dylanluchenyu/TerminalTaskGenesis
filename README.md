# TerminalTaskGenesis

用户选一个方向，TerminalTaskGenesis 据此调研真实工作场景，设计一道原创终端任务，并把题面、初始环境、参考解和评分器打包成可复现的任务目录。题型由任务内容决定。新增方向不需要写新的 Python 类。

```text
用户选择主题
    ↓
Research Agent          → Task Idea · Materials · Initial Rubric
    ↓
Planning Agent          → Task Specification · Environment Plan · Refined Rubric
    ↓
Env Agent               → 初始文件、镜像、初始状态检查
    ↓
Initial Verifier        → 初版评分器 v0 与独立测量脚本
    ↓
Solution Agents         → 原解执行与三方投票 → 变异、边界样本执行与三方投票
    ↓
Evaluation Refinement   → Detect False Positives · Detect False Negatives · Update Verifier
    ↓
Validation              → 重建环境、重放解法、用新样例复验
    ↓
Trajectory Judge        → 通过，或根据证据退回相应阶段
    ↓
Accepted                → 导出一道任务
```

## 运行

需要 Python 3.9+，编排程序只用标准库。完整出题需要可用的 Docker 引擎，以及支持 Chat Completions 和 JSON 对象输出的模型。提前设置环境变量 `MODEL` 和 `OPENAI_API_KEY`。

```sh
python3 -m terminaltaskgenesis --topic "日志轮转后的重复统计" --out runs/logs
```

运行目录必须是新目录。省略 `--out` 时自动创建 `runs/<时间>/`。只想先看素材或设计时可以分步试跑。

```sh
# 只做公开检索，无需模型或 Docker
python3 -m terminaltaskgenesis --topic "log rotation timezone" --research-only

# 用模型完成研究和规划，停在草稿阶段，无需 Docker
python3 -m terminaltaskgenesis --topic "日志轮转后的重复统计" --until planning
```

| 参数 | 用途 |
|---|---|
| `--source FILE` | 改用本地文本资料，可重复指定。默认自动联网检索 |
| `--solutions 4` | 生成 N 份不同的候选脚本，N 至少为 2。通过投票的正确解至少要有 2 份 |
| `--steps 3` | 每次试解最多几轮终端交互 |
| `--retries 2` | Judge 允许的额外重试轮数 |
| `--model NAME`、`--auditor-model NAME` | 生成模型和独立复核模型。默认使用同一模型分开调用，仍可能有共同偏差 |
| `--judge-models J1 J2 J3` | 按顺序指定三位 Solution Judge 的模型，使用同一服务地址。省略时各自独立调用 `--auditor-model`，后者默认使用生成模型 |
| `--base-url URL` | 兼容服务地址，包含 `/v1`。自定义服务读取 `TERMINALTASKGENESIS_API_KEY` |

## 提示词与调用位置

[英文提示词](terminaltaskgenesis/agents/prompts.py)按角色说明输入、步骤、限制、完成条件、JSON 格式及缺少信息时的处理。[模型客户端](terminaltaskgenesis/model.py)把这些指令放在系统消息里，把当次输入单独序列化成 JSON。模型提供设计和脚本，运行器负责执行、采集观测、比较与验收。

| 调用文件 | 模型角色 | 提示词及职责 |
|---|---|---|
| `research.py` | `search`、`research` | `SEARCH` 定检索词，`SELECT` 区分来源事实和原创设计 |
| `planning.py` | `planning` | `PLAN` 确定公开要求和逐项测量规则 |
| `environment.py` | `environment` | `CREATE` 生成起始材料和初始检查 |
| `initial_verifier.py` | `audit`、`verifier` | `AUDIT` 编写测量脚本，`WRITE` 编写 v0 |
| `solutions.py` | `solution`、`cases` | `SOLVE` 独立试解，`CASES` 从合格父解生成变异与边界对 |
| [`voting.py`](terminaltaskgenesis/agents/voting.py) | `solution_judge` | 三份 `SOLUTION_JUDGES` 提示词独立检查同一份提交，Python 汇总票数 |
| `evaluation_refinement.py` | `refinement` | `repair()` 根据逐项误收、误拒选择或合并两组修订指令 |
| `validation.py` | 复用 `cases` 和 `solution_judge` | 重建、重放、为新样本投票，冻结的评分器对所有样本判分两次 |
| `trajectory_judge.py` | `judge` | `REVIEW` 检查支持证据和反例，定位失败原因 |

每位解题者只能看到公开任务和自己的终端反馈。三位 Solution Judge 负责评审单份提交。最后的 Trajectory Judge 汇总整次运行的证据，决定是否导出任务。

## 从主题到可执行的题目

[Pipeline](terminaltaskgenesis/pipeline.py) 编排八个阶段。[Run](terminaltaskgenesis/core.py) 保存单次运行的状态，每个角色只接收自己需要的字段。下面以[测试中的队列报表任务](tests/test_pipeline.py)为例说明一次运行。

### 1. [Research Agent](terminaltaskgenesis/agents/research.py) 从哪里找素材

根据方向生成检索词，通过[检索工具](terminaltaskgenesis/web.py)读取 Stack Overflow 问题、GitHub Issues 和可选的技术文档。联网时选取至少两个站点的材料，核对引用是否出现在取回的原文中。借鉴真实工作需求，自行设计新情境和数据。检索不接入其他评测题库。

原始结果保存在 `research.json`，选题保存在 `proposal.json`。

| 输出 | 内容 |
|---|---|
| `task_idea` | 任务设想，例如为值班人员生成每日队列报表 |
| `materials` | 按来源 ID 保存链接、原文短摘录和支持的事实。本地测试中 `S1` 是值班人员需要复核队列的记录 |
| `initial_rubric` | 每条初步要求关联已选来源。例如 `R1` 引用 `S1`，要求报表准确反映当天记录 |

### 2. [Planning Agent](terminaltaskgenesis/agents/planning.py) 如何把想法变成规格

Planning 读取整份提案，明确哪些结果算正确。在 `plan.json` 中交付三部分。

| 输出 | 内容 |
|---|---|
| `task_specification` | 公开题面、交付物及路径。例如提交 `out/colors` 和 `out/count` |
| `environment_plan` | 需要提供哪些起始文件、依赖及初始检查。例如给出 `in/queue`，确认输出目录尚未创建 |
| `refined_rubric` | 把 `R1` 拆成 `colors` 和 `count`。前者要求排序去重并忽略空行，后者要求统计全部记录，包括重复项 |

每条细化规则用 `from` 指向初版条目。允许拆分或合并，删去初版条目要在 `dropped` 中解释。规则里的 `criterion` 写进公开题面，`check` 和 `boundary` 分别描述私有检查方法和边界设计。影响解题的条件都应公开。

每条规则在试解前就要指定必交路径 `artifact`、可观测属性 `observable`、测量方法 `check`、典型违规 `violation` 和比较方式 `operator`。支持等于 `eq`、不高于 `le` 和不低于 `ge`。数值参考值 `reference` 和绝对容差 `tolerance` 在这一阶段确定，设置容差时必须说明 `justification`。精确匹配可省略参考值，由独立脚本从原始输入计算。

### 3. [Env Agent](terminaltaskgenesis/agents/environment.py) 把材料放进工作区

根据环境计划写出真实文件和 Dockerfile，核对文件清单，构建镜像并运行初始检查。示例中的 `in/queue` 有三行，依次为 `red`、`blue`、`red`。如果要求修复程序，工作区就必须包含原始故障文件和题目承诺的触发材料，初始检查要复现该故障。依赖、安装命令、检查脚本和初始文件摘要见 `manifest.json`。遗漏的计划项退回 Planning，已列明但没有装好的工具退回 Env。

### 4. [Initial Verifier](terminaltaskgenesis/agents/initial_verifier.py) 如何判定对错

**先保留 v0，再运行任何解法。** `initial/checks/<rule_id>.sh` 按公开规则检查提交。退出码 0 表示通过，1 表示违反要求，2 表示评分器故障。每条必选规则都必须有独立的检查脚本。

[独立证据采集](terminaltaskgenesis/agents/evidence.py) 使用单独的镜像。Audit 只接收公开任务、起始环境、规则与测量信息，以及必要的测量重试提示。它看不到评分器和分数。以队列总数为例，`audit/references/count.sh` 先从原始队列独立算出 3，`audit/checks/count.sh` 再读取实际交付的数字。若提交写了 6，运行器记录实测 6、参考 3、来源脚本和对应规则，据此标记 `FAIL`。

- 测量脚本用 `$1` 读取该规则的交付物，输出简短的数值或规范化文本。退出码 0 表示取到读数，3 表示无法测量。其他非零退出码在实际测量时记为执行故障。
- 运行器先用空目录排查无输入就返回固定数值的脚本。独立计算的参考值会重复测量，并在试解前保存到 `references.json`。单独的布尔结果或通过声明不能充当读数。
- 提交缺少必交文件时，文件清单可直接证明违规。存在交付物时，运行器在两个干净环境中测量同一份产物，保存两次读数。缺失或冲突记为 `UNKNOWN`，退回 Initial Verifier 补证，禁止作为修订依据或通过验收。
- 一个已证实的违规足以判定整份提交 `FAIL`。每条规则都有合格证据才是 `PASS`，其他情况为 `UNKNOWN`。评分器的实际结果单独记录。

### 5. [Solution Agents](terminaltaskgenesis/agents/solutions.py) 如何筛选正确解和错解

```text
Task + Rubric + Environment
          ↓
生成 N 份候选解 → 各自在干净工作区执行 → 采集逐项观测
          ↓
   Judge 1   Judge 2   Judge 3
          └─────┼─────┘
              投票
                ↓
  正确解 → 生成变异解和边界样本 → 分别执行并测量
                ↓
   Judge 1   Judge 2   Judge 3
          └─────┼─────┘
              投票
                ↓
   正确解、确认的错解和边界样本
                ↓
       Evaluation Refinement
```

**第一轮筛选父解。** 每轮先按不同思路生成脚本，再逐份执行。需要继续试解的 Agent 只看到自己的历史命令和输出。脚本去除首尾空白后完全相同只算一次。不同实现可以产生相同文件。只有命令执行成功、每项测量通过且投票通过的独立原解才可作父解。至少需要两份，最终还要在重建的环境里复现。

**第二轮筛选变异解。** 从通过第一轮的父解出发，每条规则生成一次针对性修改和一对边界样本。每次在干净环境中先执行父解，再执行修改。三位 Judge 按相同标准重新审查每份产物。命令必须成功，错解必须改变交付物且违反目标规则。等价改动仍是有效解，需要补充新的反例。比如队列报表允许数字前后有空格，填入 ` 3 ` 应通过，填入 `4` 应违反 `count`。

**每份提交如何投票。** 三个请求并发发出。每位 Judge 都要检查全部规则，分别侧重公开要求、测量与容差、等价实现与反例。输入包含公开任务、脚本、退出码、终端输出、交付文件摘要、最多 4 KiB 的文本预览和未标注的原始读数。评分器、测量判定、变异目标、其他样本及同伴的票都不提供给评审。

| 情况 | 处理 |
|---|---|
| 每条规则至少两票一致，整份提交至少两票一致，且与独立实测吻合 | 采纳结论。每位 Judge 的整题票由其逐项投票计算 |
| 一位调用失败、返回不合法或弃权 | 该票按 `UNKNOWN` 处理，另外两位仍须一致 |
| 缺乏多数、整题票与逐项结论不符，或多数票与实测冲突 | 记为 `UNKNOWN`，退回 Solutions，禁止作为父解或修订依据 |
| 独立测量缺失或冲突 | 先退回 Initial Verifier 补齐证据，投票无法替代实测 |

例如，针对必交文件的上限，三票为 `PASS / PASS / FAIL`，且两次实测均在范围内，该项通过。若实测超限，同样的投票会触发复核。空提交和已确认解法的原样重放由程序重新测量，无需重复投票。冻结后新生成的验收样本需重新投票。

**配置与调用量。** 如需三个不同模型，可将下面三个变量设为同一服务上可用的模型名。默认三次调用可以使用同一模型，可能产生共同偏差。

```sh
python3 -m terminaltaskgenesis --topic "日志轮转后的重复统计" --solutions 4 \
  --judge-models "$JUDGE_1" "$JUDGE_2" "$JUDGE_3"
```

若有 R 条规则，完整的一次运行在无重复、无重试时，三位评审共调用 `3 × (N + 6R)` 次，包括 N 份原解、每条规则的 3 份开发样本及 3 份验收样本。N 为 4、R 为 2 时共 48 次评审调用。

### 6. [Evaluation Refinement](terminaltaskgenesis/agents/evaluation_refinement.py) 怎么修评分器

对同一批产物比较投票与实测共同确认的 `expected` 和 Verifier 的 `actual`。空提交作为额外检查单独保留。既统计整题，也检查每条规则。测试中故意放入两个错误，能看到以下结果。

| 现象 | 记录 | 修订方向 |
|---|---|---|
| 总数检查无条件通过，错解 6 和边界错解 4 都被接受 | `false_positives` 误收 2 份 | 检查实际总数 |
| 颜色检查逐字节比较，合法空行被拒绝 | `false_negatives` 误拒 1 份 | 按题面先忽略空行 |
| 空提交因缺少颜色文件而被拒绝，总数项却错误通过 | `rule_errors.count.false_positives` | 整体结果正确也要修复单项错误 |

对照报告写入 `before.json`。误收时，复现违规并加强缺失的检查。误拒时，找到排斥合法实现的假设并移除该限制。两类问题可在一次修订中处理。模型交回完整评分器和修改理由，Python 计算差异并写入 `revision.json`。修订只涉及评分脚本和私有测试材料。使用原有开发样本和回归样本重评，结果写入 `after.json`。逐项分歧全部消失后才冻结题包。

[数值边界测试](tests/test_evidence.py)使用固定模型回复和真实 Shell 命令。公开上限为 10 秒，调度容差为 0.25 秒。v0 只识别整数格式，遗漏上限检查。

| 提交 | 独立读数 | v0 | 修订后 |
|---|---|---|---|
| A 用行数计算 | `10` | 通过 | 通过 |
| B 用小数格式输出 | `10.00` | 误拒 | 通过 |
| C 超过上限 | `14` | 误收 | 拒绝 |
| 新边界样本 | `10.24`、`10.26` | 未参与修订 | 分别通过、拒绝 |

### 7. [Validation](terminaltaskgenesis/agents/validation.py) 如何独立验收

从冻结文件重建解题和评分环境，复跑参考解、其他正确解和空提交，重新采集证据并核对解法产物摘要。冻结后才从另一份正确解生成新一组变异和边界样本，生成时只给公开规则和父解，不提供开发阶段的边界设计。新错解不能复用开发集或历次验收集中的错误产物。对所有样本判分两次，比较结果是否稳定。只有暴露误判或导致评分器故障的验收样本转入回归集，其他验收样本继续保密。修订后重新生成验收集。

### 8. [Trajectory Judge](terminaltaskgenesis/agents/trajectory_judge.py) 如何决定是否导出

Judge 查看跨轮轨迹、两版规则、工作区、解法、两套检查和验收报告，将未解决的问题退回最早有证据支持的阶段。程序另行检查构建、复现、空提交、逐项判定和覆盖范围。开发集与新验收集都必须为每条规则提供变异错解和一正一负的边界样例。模型无法跳过这些要求。每条审查意见应引用已存在的规则和轨迹事件，说明相反证据并给出下一项可验证的检查。

## 退回和验收

| 发现的问题 | 返回阶段与处理 |
|---|---|
| 关键资料不足或目标不可行 | Research 保存被淘汰的构想，重新选题 |
| 题面矛盾、遗漏材料或判分标准 | Planning 修订规格 |
| 文件缺失、依赖异常、初始状态错误 | Environment 重建环境，旧提交失效 |
| 初版评分器崩溃 | Initial Verifier 修正检查，可复用已有独立证据 |
| 缺失或相互冲突的观测、测量程序崩溃 | Initial Verifier 重新生成测量程序，旧标签失效 |
| 解法不足、投票未决、变异无效或边界标签不符 | Solutions 追加试解或重新生成样本，并重新投票 |
| 验收确认误判，包括 v0 在新样本上的误判 | Refinement 从初版出发重修，复用已确认的反例，再用新样本验收 |

判分结果不稳定时，Validation 重放同一冻结版本和同一批样本。重试耗尽后写入 `archive.json`，不会生成 `accepted/`。

## 如何回溯

每次运行只有一条跨轮的 `trajectory.jsonl`。从 `run.json` 的 `history` 查看每轮裁决，用 `evidence_seq` 定位事件。事件的 `attempt` 对应 `attempt-00/` 等目录。沿着 `command`、`result`、`submission`、`grade` 和 `decision` 可以关联命令、实际输出、提交文件和判分依据。

查看 `solution_set` 可找到第一轮的正确解和失败尝试，`case_set` 记录父解与第二轮的分类。`vote` 事件和 `submission.json` 中的 `vote` 保存三份 `ballots`、各自的模型与简短理由、逐项多数票 `rules`、整题多数票 `overall`、争议项 `disputed` 及最终结论 `status`。实测依据保存在 `observations`。

例如追查一次误收，先看 `validation.json` 或 `before.json` 的 `false_positives`，按 `cases` 中的 `evidence` 相对路径打开 `submission.json`，查看 `observations` 和旁边的 `artifacts/`。沿 `rule` 查 `plan.json` 的 `from`，再到 `proposal.json` 找初始规则和来源。`held-out.json` 列出该轮用于独立验收的样本。

## 导出任务

[导出器](terminaltaskgenesis/task.py) 采用 [Harbor 任务目录](https://docs.harborframework.com/tasks/overview) 和[独立评分环境](https://docs.harborframework.com/tasks/artifacts)的约定。

```text
accepted/
├── instruction.md            公开题面和验收标准
├── task.toml                 交付路径、超时和资源
├── environment/
│   ├── Dockerfile
│   └── workspace/            题目要求的原始工程、数据及说明
├── solution/solve.sh         经重放的参考解
├── tests/
│   ├── Dockerfile
│   ├── test.sh               汇总逐项检查，写入 /logs/verifier/reward.txt
│   ├── checks/               每条规则对应的脚本
│   ├── fixtures/             私有测试数据
│   └── inputs/               未修改的初始材料
└── README.md                 给审阅者的来源、判分说明和复现方法
```

只向解题者公开题面和初始环境。评分端只接收 `task.toml` 声明的文件或目录。任务类型由生成内容决定，模型通信用的 JSON 不限制解题者的交付格式。

## 当前边界和测试

[执行层](terminaltaskgenesis/runtime.py) 支持单个 Linux 解题容器、独立评分容器和可复制的文件产物。初始材料由模型写成文本，工具可产生二进制结果。生成的任务需要 `/bin/sh`，运行期断网。多服务编排、GPU 调度和直接读取外部服务状态尚未接入。执行不受信任的提交前应另外检查评分脚本的隔离方式，尤其是需要运行提交代码的任务。

检索词会发送到公开网站，资料和执行反馈会发送给配置的模型服务。生成物用于研究，不能据此声称已经得到官方基准认证。

```sh
python3 -m unittest discover -s tests -v
```

测试使用固定模型回复和临时工作目录执行真实 Shell 命令，覆盖多文件交付、程序修复、数值边界、证据异常、评分器回退和跨轮验收。[投票测试](tests/test_voting.py)还检查并发评审、两轮先后顺序、意见分歧、弃权和实测冲突。HTTP 测试使用模拟服务。测试不调用付费模型，也不构建真实容器。测量必须能表示成简短的可重复读数。空输入检查和重复测量能发现部分无效脚本，无法证明任意生成的测量方法符合题意。
