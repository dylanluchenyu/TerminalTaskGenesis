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
Initial Verifier        → 待检验的评分器与独立的 Audit 检查
    ↓
Solution Agents         → Diverse Correct Solutions · Mutated Incorrect Solutions · Boundary Cases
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
| `--solutions 4` | 每轮独立试解次数，至少 2 次 |
| `--steps 3` | 每次试解最多几轮终端交互 |
| `--retries 2` | Judge 允许的额外重试轮数 |
| `--model NAME`、`--auditor-model NAME` | 生成模型和独立复核模型。默认使用同一模型分开调用，仍可能有共同偏差 |
| `--base-url URL` | 兼容服务地址，包含 `/v1`。自定义服务读取 `TERMINALTASKGENESIS_API_KEY` |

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

### 3. [Env Agent](terminaltaskgenesis/agents/environment.py) 把材料放进工作区

根据环境计划写出真实文件和 Dockerfile，核对文件清单，构建镜像并运行初始检查。示例中的 `in/queue` 有三行，依次为 `red`、`blue`、`red`。如果要求修复程序，工作区就必须包含原始故障文件和题目承诺的触发材料，初始检查要复现该故障。依赖、安装命令和检查脚本见 `manifest.json`。

### 4. [Initial Verifier](terminaltaskgenesis/agents/initial_verifier.py) 如何判定对错

在产生任何解法之前，分别调用模型生成两套可执行检查。每套都为每条规则提供一个脚本。

- **Audit** 根据公开约定和起始环境独立计算预期判定。例如从原始队列重新排序、去重并计数，再逐项检查提交。
- **Verifier** 根据细化后的评分计划编写待检验的评分器。例如用预先构造的期望列表检查颜色，并核对总数。

两者都只能检查声明的交付物，另有只读用途的原始输入副本。不同任务可以使用独立计算、约束检查或行为重放，无需统一格式的标准答案。Audit 也可能出错，两套检查一致仍需 Judge 复核依据。

### 5. [Solution Agents](terminaltaskgenesis/agents/solutions.py) 生成哪些样本

先进行多次独立试解。解题者只看到公开题面、起始文件、依赖、基础镜像和自己的终端反馈。每一步都从干净环境运行完整脚本。保存成功和失败的尝试，并检查什么都不做的空提交。

| 样本 | 生成与确认方式 | 队列示例 |
|---|---|---|
| 多种正确解 | 默认尝试 4 次，至少两份脚本不同、执行成功且通过 Audit 的解法。Judge 再看思路是否有实质差异 | 一份用 `sort -u` 和 `wc`，另一份用 `sort`、`uniq` 和 `awk` |
| 变异错解 | 每条规则各做一次。先运行通过检查的父解，再执行局部修改。要求命令成功、产物有变化，且 Audit 确认目标规则失败 | 把总数从 3 改成 6 |
| 边界样例 | 每条规则各做一对，一份应通过全部规则，另一份应刚好违反目标规则。错误产物须与该规则的变异错解不同 | 允许数字前后有空格，拒绝把 3 写成 4 |

每份衍生样本保存父解 `parent`、目标规则 `rule`、实际修改 `edit`、说明、文件摘要和逐项判定。预期标签由 Audit 执行后给出。模型声称是错解但实际仍正确，会退回 Solutions。

### 6. [Evaluation Refinement](terminaltaskgenesis/agents/evaluation_refinement.py) 怎么修评分器

对同一批产物比较 Audit 的 `expected` 和 Verifier 的 `actual`。既统计整题，也检查每条规则。测试中故意放入两个错误，能看到以下结果。

| 现象 | 记录 | 修订方向 |
|---|---|---|
| 总数检查无条件通过，错解 6 和边界错解 4 都被接受 | `false_positives` 误收 2 份 | 检查实际总数 |
| 颜色检查逐字节比较，合法空行被拒绝 | `false_negatives` 误拒 1 份 | 按题面先忽略空行 |
| 空提交因缺少颜色文件而被拒绝，总数项却错误通过 | `rule_errors.count.false_positives` | 整体结果正确也要修复单项错误 |

对照报告写入 `before.json`。有分歧或 Judge 要求返工时，模型读取提交、失败轨迹和逐条诊断，只更新评分器。用相同产物重评，写入 `after.json`。所有逐项分歧消失后才冻结题包。若题面本身有矛盾，退回 Planning。

### 7. [Validation](terminaltaskgenesis/agents/validation.py) 如何独立验收

从冻结文件重建解题和评分环境，复跑参考解及其他正确解，核对产物摘要。冻结后才从另一份正确解生成新一组变异和边界样本，生成时只给公开规则和父解，不提供开发阶段的边界设计。新错解不能复用开发或回归样本的产物。对所有样本判分两次，比较结果是否稳定。若新样本暴露误判，把它们转入回归集，修订后再生成新的一组。

### 8. [Trajectory Judge](terminaltaskgenesis/agents/trajectory_judge.py) 如何决定是否导出

Judge 查看跨轮轨迹、两版规则、工作区、解法、两套检查和验收报告，将未解决的问题退回最早有证据支持的阶段。程序另行检查构建、复现、空提交、逐项判定和覆盖范围。开发集与新验收集都必须为每条规则提供变异错解和一正一负的边界样例。模型无法跳过这些要求。

## 退回和验收

| 发现的问题 | 返回阶段与处理 |
|---|---|
| 关键资料不足或目标不可行 | Research 保存被淘汰的构想，重新选题 |
| 题面矛盾、遗漏材料或判分标准 | Planning 修订规格 |
| 文件缺失、依赖异常、初始状态错误 | Environment 重建环境，旧提交失效 |
| 初版评分器崩溃或验收时判错 | Verifier 修正检查，复用同一环境中已保存的提交 |
| 解法不足、变异无效或边界标签不符 | Solutions 追加试解并重新生成样本 |
| 评分器修订引入新误判 | Refinement 恢复初版，加入回归样例，再用新样例验收 |

判分结果不稳定时，Validation 重放同一冻结版本和同一批样本。重试耗尽后写入 `archive.json`，不会生成 `accepted/`。

## 如何回溯

每次运行只有一条跨轮的 `trajectory.jsonl`。从 `run.json` 的 `history` 查看每轮裁决，用 `evidence_seq` 定位事件。事件的 `attempt` 对应 `attempt-00/` 等目录。沿着 `command`、`result`、`submission`、`grade` 和 `decision` 可以关联命令、实际输出、提交文件和判分依据。

例如追查一次误收，先看 `validation.json` 或 `before.json` 的 `false_positives`，再用样本名找到 `submission.json` 和 `artifacts/`。沿 `rule` 查 `plan.json` 的 `from`，再到 `proposal.json` 找初始规则和来源。`held-out.json` 列出该轮用于独立验收的样本。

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

测试使用固定模型回复和临时工作目录执行真实 Shell 命令，覆盖多文件交付、修改已有程序、评分器回退和跨轮验收。它们不调用付费模型，也不构建真实容器。
