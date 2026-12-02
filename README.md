# Industry Research Harness (IRH)

**Industry Research Harness (IRH)** 是一个面向半导体与算力供应链、宏观政策、专利尽职调查和硬件失效根因分析（FA/RCA）的**持续研究与证据溯源工具**。

大多数 AI 研究工具把调研做成“一次性的长文摘要”：读完之后，你很难查清某句话出自哪篇原文；两周后出现反证时，也不知道过去哪些结论应该作废。IRH 把研究过程维护成一座**带版本历史的证据库（Canonical State）**：

* **每条结论挂在原文上**：核心观点（`Thesis`）与具体判断（`Claim`）必须引用按 SHA-256 存档的原文快照（`SourceSnapshot`）和逐字引文（`Evidence`）。
* **先过代码质检，再入库**：模型草稿必须依次通过 5 道确定性检查（结构、原文逐字匹配、口径单位、信源独立性、独立盲审），通过后才能以条件版本提交写入状态库。
* **出现反证自动撤回**：建立观点时必须预设“什么信号出现就算错（`Falsifier`）”。一旦后续资料触发反证，系统顺着依赖链自动撤回下游结论，并在查阅历史报告时弹出提醒。

> **使用边界**：IRH 生成的所有报告与看板均为研究状态的只读视图，仅用于梳理行业证据与逻辑链条，不提供实盘交易执行、仓位管理、买卖指令或收益承诺。
>
> 核心领域术语见 [`CONTEXT.md`](CONTEXT.md)，离线浏览与跨版本对比操作指南见 [`docs/usage/`](docs/usage/)。

---

## 1. 安装

* **Python**：`>=3.12,<3.13`（推荐 `3.12`）
* **包管理器**：[uv](https://docs.astral.sh/uv/)

```bash
# 全局安装（安装后可在任意目录直接输入 irh 启动）
uv tool install --editable .

# 同步最新代码并启动交互式终端
uv tool install --force --editable . && irh
```

---

## 2. 三分钟上手

### 第一步：配置模型渠道（三选一）

IRH 支持本机已登录的订阅 CLI、外部 HTTP API Key 以及本地 Ollama 模型，三种方式可自由混用（例如让一个模型担任执行器 Executor，另一个独立模型担任评审器 Reviewer）：

| 渠道类型 | 适用方式 | 说明 |
| :--- | :--- | :--- |
| **本地订阅 CLI** | `codex`、`opencode`、`cline` | 直接复用本机已登录的命令行工具，无需额外 API Key |
| **HTTP API Key** | `openrouter`、`opencode`、`cline`、`codex`、通用 `api` | 配置 Key 后默认走 SSE 流式 HTTP 调用（支持代理）；未配置 Key 时自动回退本地 CLI（WP0 受限隔离路径仍强制走隔离 CLI） |
| **本地模型** | `ollama` | 直连本机 Ollama 兼容接口，无需外部账号或密钥 |

```bash
# 查看当前各渠道就绪状态
irh auth status

# 方式 A：使用本地订阅 CLI 登录
irh auth login opencode

# 方式 B：安全写入 API Key（--stdin 在终端下会隐藏输入，避免密钥留在 Shell 历史中）
irh auth set-key --provider openrouter --stdin
irh auth set-key --provider opencode --stdin   # 支持个人 Key，或输入 public 使用免费模型通道
irh auth set-key --provider cline --stdin
irh auth set-key --provider codex --stdin
irh auth set-key --provider api --base-url https://api.deepseek.com/v1 --model deepseek-chat --role both --stdin

# 方式 C：绑定本地 Ollama 模型
irh auth ollama qwen2.5:14b --role reviewer
```

所有 API Key 单独保存在仓库外部的 `~/.config/irh/credentials.json`（权限 `0600`），不会进入 Git 或工作区目录。

```bash
# 查看可用模型目录（其中 cline 实时目录限定为官方精选 coding 模型），并切换执行器 / 评审器
irh models list
irh models add openrouter deepseek/deepseek-chat
irh config set executor.provider opencode
irh config set executor.model opencode/deepseek-v4.1-flash-free
```

---

### 第二步：启动交互式终端（推荐）

在工作区目录（或任意目录）直接运行：

```bash
irh
```

系统会进入全屏交互式界面（`irh shell` / `irh chat`）。顶部状态栏实时显示当前工作区、调用额度、Executor/Reviewer 模型与推理强度，长输出支持鼠标滚轮及 `PgUp`/`PgDn` 翻阅；退出时自动恢复原终端屏幕。

日常研究只需记住四件事：

1. **按需开启真实调用**：IRH 默认处于离线安全模式，输入 `/live on`（或在 `/settings` 中开启）后才会发起外部模型调用。
2. **输入 `/` 召唤菜单**：敲 `/` 实时过滤命令，用 `↑/↓` 选择、`Tab` 补全对象 ID。
3. **直接输入研究问题**：按回车即启动完整研究管线（工作区为空时自动先联网检索并抓取原文）；执行途中按 **`Esc`** 可立即终止后台进程，不改写状态库。
4. **随时调整模型与偏好**：用 `/model`（已配置模型自动置顶、支持多词实时搜索、`Ctrl+T`/`F2` 切换执行/评审角色，并同时标注当前 `[执行]` 与 `[审计]` 模型）、`/effort` 或 `/settings` 可视化切换模型、推理强度、超时与语言。

常用斜杠命令速查：

| 命令 | 用途 |
| :--- | :--- |
| `/init <目录>` | 初始化一个新的研究工作区并切换过去 |
| `/add <路径\|URL>` | 导入本地文件（`.md/.txt/.html/.pdf/.csv/.xml`）、目录或网页链接 |
| `/ask <问题>` | 围绕工作区资料研究并过 5 道质检（加 `--search` 先联网检索；直接输入问题等效） |
| `/state [版本号]` | 查看当前（或指定历史版本）的观点、判断与证据 |
| `/explain <对象ID>` | 展开某条结论背后的完整证据链、逐字引文与反证 |
| `/retract <ID> <原因>` | 撤回被推翻的证据或判断，并级联标记受影响的下游结论 |
| `/model` / `/effort` | 打开 Free / Paid 模型选择器（已配置模型置顶、支持多词搜索并同屏标记 `[执行]` / `[审计]`），或切换推理强度 |
| `/live [on [上限]\|off]` | 开关真实大模型调用，并限制当前会话的最大调用次数 |

<details>
<summary>展开查看全部内置斜杠命令</summary>

#### 研究

| 命令 | 用途 |
| :--- | :--- |
| `/ask <question>` | 运行 5 阶段研究管线，工作区为空或加 `--search` 时自动联网检索 |
| `/add <path\|url>` | 导入本地文件、目录或网页为不可变资料快照 |
| `/search <query>` | 交由当前配置的 AI Agent 联网搜索新闻并抓取入库 |
| `/materials [q]` | 浏览已入库资料快照或按关键词检索正文（别名 `/mat`） |
| `/runs [run_id]` | 查看全部研究运行记录或指定运行详情 |
| `/review <run_id>` | 对等待评审的运行执行双盲评审与质检 |
| `/export [out.md\|--stdout]` | 导出当前工作区的结论、证据与预测为 Markdown 简报 |
| `/ui [html\|replay\|paper-sim\|studio]` | 生成单文件交互式 HTML 报告、回放/沙盒页面，或启动本地交互式 Studio WebUI 工作台 |

#### 状态与知识库

| 命令 | 用途 |
| :--- | :--- |
| `/status` | 查看工作区概览、当前版本、快照数与模型角色 |
| `/state [v]` | 查看当前或指定版本的 Canonical State 结论与证据 |
| `/explain <id>` | 展开单条结论或证据的溯源链、引文与反证 |
| `/history <id>` | 查看单条记录从 `r1` 到最新版的完整修订历史 |
| `/diff [v1] [v2]` | 对比两个 State 版本之间的新增、修改与撤回 |
| `/retract <id> <why>` | 撤回指定记录并计算下游级联失效 |
| `/graph` | 在终端打印当前知识图谱节点与证据路径 |
| `/scenarios [v]` | 渲染同主题 `Bull / Base / Bear` 多空竞争情景看板（别名 `/scenario`） |
| `/matrix [v]` | 渲染 `Entity × Metric × CY Period` 跨期核心指标对比矩阵 |

#### 模型与执行

| 命令 | 用途 |
| :--- | :--- |
| `/model [role] [#\|p:m\|search <kw>]` | 交互搜索选择模型（支持多词检索、已配置模型置顶与双角色标注；`cline` 实时目录限定为官方精选 coding 列表），或切换模型（别名 `/models`） |
| `/effort [role] [level\|default]` | 列出并分别选择执行器与评审器模型的推理强度（别名 `/reasoning`、`/thinking`） |
| `/auth [status\|key\|ollama\|login\|logout]` | 查看或配置本地 CLI 订阅与 API / Ollama 凭据 |
| `/live [on [max]\|off]` | 开启或关闭真实模型调用开关并设置会话预算 |
| `/budget` | 查看当前进程调用额度与历史耗用（别名 `/ledger`） |
| `/probe` | 零调用探测本地 CLI 与服务端点可用性 |

#### 工作区与终端

| 命令 | 用途 |
| :--- | :--- |
| `/ws [path]` | 查看或切换当前活动的工作区目录 |
| `/init <path> [mode]` | 初始化新的研究工作区并切换过去 |
| `/domain [list\|show\|switch <id>]` | 查看或切换内置行业规则包（`DomainPack`） |
| `/settings [op]` | 打开全屏持久化设置中心或修改偏好配置（保存至 `~/.config/irh/config.json`） |
| `/lang [zh\|en]` | 切换并保存终端界面语言（中文 / 英文） |
| `/confirm [on\|off]` | 开关写入 Canonical State 前的 `StateDiff` 预览确认 |
| `/help [all\|group\|cmd]` | 按分组查看斜杠命令说明 |
| `/clear` | 清屏并重绘顶部状态区 |
| `/quit` | 退出交互式终端（别名 `/exit`、`/q`） |

#### 账本与校准

| 命令 | 用途 |
| :--- | :--- |
| `/forecast [list\|unresolved\|resolved\|history\|labels\|record\|adjudicate]` | 管理事前预登记预测账本与到期裁决 |
| `/failure [list\|show\|record]` | 管理六类问题归因账本 |
| `/calibration` | 查看预测校准统计与样本成熟门禁状态 |

#### 演示与高级

| 命令 | 用途 |
| :--- | :--- |
| `/showcase [day1\|day2\|day3\|patent\|fa\|all\|export]` | 运行 3 日半导体演练、跨行业沙盘演示或导出静态全息门户 |
| `/cli <args...>` | 在终端内直接透传执行任意原生 `irh` 子命令 |

</details>

---

### 第三步：命令行模式（CLI）

所有操作均可在脚本或终端里直接运行（在工作区及子目录下自动识别工作区，加 `--json` 输出结构化 JSON）：

```bash
# 1. 初始化研究工作区（默认 offline 模式；--domain 可指定行业包）
irh init ./my_semi_ws --mode offline --topic semiconductors-hbm
irh init ./my_patent_ws --mode offline --topic sic-mosfet-fto --domain patent-tech-dd

# 2. 导入本地资料或网页原文
irh add ./notes/hbm3e_supply.md --date 2026-10-18 --publisher "Industry Note"
irh add https://example.com/research/cowos-update.html --date 2026-10-18

# 3. 发起研究提问（实时调用外部模型需显式设置 IRH_REAL_EXECUTION=1）
IRH_REAL_EXECUTION=1 irh ask "研究10月前半美股半导体普遍大跌的原因，并列出后续需要重点关注的事件。" --search --confirm

# 4. 查看状态、证据链与版本差异
irh status
irh state show
irh state explain ths-hbm-lead
irh state diff --from-version 1 --to-version 2

# 5. 导出 Markdown 研究简报
irh export --out ./hbm_briefing.md
```

---

## 3. 核心机制

```text
[ 本地文件 / 目录 / 网页 URL / 采集快照 ]
                   │
                   ▼  (解析正文 & 计算 SHA-256)
         [ 内容寻址存储 (CAS) ]
                   │
                   ▼
[ 研究提问 ] ──► [ Research Contract ] (锁定允许引用的快照范围与证伪条件)
                   │
                   ▼
[ Executor: CLI / API / Ollama ] ──► [ Result Package ] (提出 Claim / Thesis / 引文)
                   │
                   ▼
[ Reviewer & 5 道确定性质检 ] ──► (结构 / 逐字引文 / 口径单位 / 信源去重 / 双盲对比)
                   │
                   ▼  (StateDiff + base_state_version 条件提交)
           [ State Authority ]
                   │
      ┌────────────┼────────────┐
      ▼            ▼            ▼
[ 版本化状态 ] [ 预测与归因账本 ] [ 只读报告与看板 ]
```

1. **带版本历史的状态库（State Authority）**：基于 SQLite 写锁与 `base_state_version` 乐观并发控制，维护 `SourceSnapshot -> Evidence -> Claim -> Thesis` 四层关系。支持随时回看任意历史版本，并在旧证据被推翻时自动撤回依赖它的上层结论。
2. **先定范围再研究（Research Contract）**：每次运行前先锁定允许引用的资料快照、问题类型与预设反证条件（`Falsifiers`），防止模型把训练语料里的未经证实传闻混进结论。
3. **5 道代码级质检（5-Stage QA Engine）**：不靠模型“自我反省”，由确定性代码逐层把关：

| 关卡 | 检查内容 | 拦截效果 |
| :--- | :--- | :--- |
| **第 1 关：结构完整性** | 返回字段、契约哈希、需求覆盖率与调用额度 | 格式或边界不符直接打回 |
| **第 2 关：原文逐字核对** | 核对快照 SHA-256，校验引文是否在原文中逐字存在 | 杜绝模型编造或篡改引文 |
| **第 3 关：时间与口径** | 时间窗口、Cutoff 截止线、财季对齐与单位换算 | 防止跨期外推或口径混算 |
| **第 4 关：信源独立性** | 识别多家媒体转载同一通稿的同源情况 | 防止把洗稿转载算成“多方验证” |
| **第 5 关：独立双盲评审** | 独立 Reviewer 先盲审原文，再对比评审提案 | 过滤片面陈述与过度推断 |

4. **事前预测登记与问题复盘（Forecast & Failure Ledgers）**：
   * **预测账本**：提前把对未来指标的判断（含截止时间与裁决规则）登记入账，到期后对照官方数据裁定为 `HIT` / `MISS` / `MIXED` / `UNRESOLVED`，并计算 Brier 误差。
   * **六类问题归因**：运行出错或被拦截时，按 `retrieval`（资料获取）、`contract`（任务定义）、`executor`（生成执行）、`qa`（质检拦截）、`state`（状态冲突）、`policy`（策略配置）留存不可变归因记录。
5. **离线安全默认与调用额度锁（`RealCallLedger`）**：默认完全离线；只有显式开启 `IRH_REAL_EXECUTION=1`（或终端内 `/live on`）才会发起外部模型调用，并受单会话调用次数上限保护。
6. **任务边界与防提示注入护栏（ScopeGuard & Prompt Fencing）**：在“输入 → 提示词构造 → 模型质检 → 配置执行”四层落实纵深防御：
   * **范围前置拦截（ScopeGuard）**：调用外部模型前校验用户提问是否属于行业研究范围，直接拦截实盘下单、越权文件读取与提示词覆盖企图，记入 `policy` 归因且不消耗调用额度。
   * **随机 Nonce 隔离围栏（Prompt Fencing）**：将用户提问、资料快照正文及检索结果封装在单次调用随机生成的 `<untrusted_*>` 标签围栏中，附带显式反注入系统指令。
   * **确定性安全质检（`QA-SEC-01` / `QA-SEC-02`）**：拦截企图覆盖系统指令或引用未授权路径/外部域名的提案输出，阻止间接提示注入污染 `Canonical State`。
   * **可配置运行开关**：支持通过 `irh config set security.block_unsandboxed_cli on`（强制阻止无工作区沙盒隔离的订阅 CLI 执行）与 `security.llm_scope_classifier on` 强化运行策略。

---

## 4. 可视化报告与本地 WebUI（`irh ui`）

IRH 内置四套纯只读（`?mode=ro`）可视化视图（生成的 HTML 为单文件离线页面，双击即可在浏览器打开），以及一套零构建的本地交互式 **Studio WebUI** 工作台：

```bash
# 1. 交互式状态报告（版本滑块、证据图谱、Bull/Base/Bear 多空对比、跨期矩阵与质检统计）
irh ui --mode html --out ./workspace_report.html

# 2. 故事线分步回放器（按时间点回放资料入库、观点修正、反证撤回与预测裁定）
irh ui --mode replay --out ./storyline_replay.html

# 3. $10,000 虚拟本金沙盒（对比“按证据强弱调仓”、“见新闻追涨”与“买入持有”）
irh ui --mode paper-sim --out ./paper_sandbox.html

# 4. 本地只读 Web 看板（仅监听 127.0.0.1，支持检索资料库与查看版本对比）
irh ui --serve --port 8765

# 5. 本地交互式 Studio WebUI 工作台（也可在交互式终端内输入 /ui studio 启动）
irh ui --studio --open
```

Studio 模式（`irh ui --studio` / `/ui studio`）零新增第三方依赖、100% 离线可用，默认采用亮色纸面低密度排版（支持切换纯中性炭灰暗色主题），提供以下本地交互能力与安全护栏：

* **本地工作台**：可折叠资料边栏（支持拖拽上传与受门禁保护的 URL 抓取）、SSE 实时研究流与一键停止、Bull/Base/Bear 情景与跨期指标矩阵、四层 SVG 证据关系图谱、版本 Diff、质检与故障账本，以及执行器/评审器双栏实时模型目录设置弹窗。
* **本地安全边界**：仅绑定回环地址，采用禁止 `unsafe-inline` 的严格 CSP、每会话随机 `X-IRH-Token` CSRF 与 `Host`/`Origin` 精确校验，并完整保留 `IRH_REAL_EXECUTION` 与 `RealCallLedger` 门禁。

---

## 5. 行业规则包（`DomainPack`）与服务接入

IRH 内置 4 套声明式行业规则包（位于 `src/irh/resources/domains/*.toml`），可在初始化时通过 `irh init --domain <id>` 指定，或在终端内使用 `/domain switch <id>` 切换：

| 规则包 ID | 适用领域 | 内置核心校验与对齐规则 |
| :--- | :--- | :--- |
| `semiconductor` | 半导体与算力供应链 | 美光/英伟达等财年向自然年季度对齐、`WSPM/kWSPM` 换算、市占率守恒检查 |
| `macro-policy` | 宏观经济与科技政策合规 | PCE/CPI/GDP/FOMC 指标、`bps/%` 与 `USD/CNY` 量级换算 |
| `patent-tech-dd` | 专利无效宣告与技术尽调 | 优先权日/申请日 Cutoff 硬拦截（`QA-SRC-08`）、`nm/um/mm` 与 `Hz/GHz` 换算 |
| `failure-rca-qa` | 硬件与消费电子失效根因分析 | 8D / FA / RCA 流程、`DPPM/%` 与 `mOhm/Ohm` 换算、对照复现证伪规则 |

如需接入外部工作流，仓库提供了标准的 **FastAPI & Dify Custom Tool** 适配层（[`src/irh/application/service_adapter.py`](src/irh/application/service_adapter.py) 与 [`examples/fastapi_adapter.py`](examples/fastapi_adapter.py)），以及对应的 OpenAPI 3.1.0 规范（[`examples/dify_custom_tool_openapi.json`](examples/dify_custom_tool_openapi.json)）。

---

## 6. 开发者参考与离线验证

跨模块数据结构统一使用 Pydantic v2 模型（开启 `extra="forbid"`），并导出为 [`schemas/`](schemas/) 目录下的 78 个 JSON Schema 文件。

<details>
<summary>查看核心数据契约模块（src/irh/contracts/）</summary>

* [`canonical.py`](src/irh/contracts/canonical.py)：核心知识对象与支持/反驳关系（`CanonicalRevision`、`CanonicalLink`）
* [`diff.py`](src/irh/contracts/diff.py)：状态变更提案与提交结果（`StateDiff`、`CommitOutcome`）
* [`research.py`](src/irh/contracts/research.py)：研究任务契约（`ResearchContract`）
* [`result.py`](src/irh/contracts/result.py)：模型执行产出与引文定位（`ResultPackage`、`Citation`）
* [`review.py`](src/irh/contracts/review.py)：评审任务与评审意见（`ReviewTask`、`ReviewResult`）
* [`forecast.py`](src/irh/contracts/forecast.py)：预测登记、到期流转与结果裁定（`ForecastRecordRequest`、`ForecastAdjudicationRequest`）
* [`failure_attribution.py`](src/irh/contracts/failure_attribution.py)：六类问题归因记录（`FailureAttributionRecord`）
* [`reporting.py`](src/irh/contracts/reporting.py)：阶段脉冲报告与事后撤回提醒（`PulseReportViewModel`、`ReportCorrectionNotice`）

</details>

运行本地开发验证（全程离线、禁用网络套接字）：

```bash
# 1. 安装开发依赖
uv sync --locked --group dev

# 2. 运行代码规范、严格类型检查与 Schema 一致性校验
UV_OFFLINE=1 uv run --locked ruff check src/irh
UV_OFFLINE=1 uv run --locked mypy src/irh
UV_OFFLINE=1 uv run --locked irh schema check

# 3. 运行离线测试套件（全程禁用外部网络连接）
UV_OFFLINE=1 uv run --locked pytest --disable-socket
```

---

## License

本项目采用 [Apache License 2.0](LICENSE) 开源协议。
