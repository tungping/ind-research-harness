# Industry Research Harness (IRH)

**Industry Research Harness (IRH)** 是一个面向半导体与算力供应链、宏观经济与政策合规、专利无效与技术尽调、硬件失效根因分析（FA/RCA）等多领域的**持续研究与证据溯源工具**（支持可插拔行业规则包 `DomainPack`）。

多数 AI 研究工具的做法是“喂几篇资料、生成一篇长文摘要”，看完即弃：你很难查清某句结论到底出自哪份原文，也很难在两周后出现反面证据时，知道过去哪几条判断应该一并作废。

IRH 换了一种做法——把行业研究维护成一套**带版本历史的证据库（Canonical State）**：
- **每条结论都必须挂在原文上**：核心观点（`Thesis`）与具体判断（`Claim`）必须引用按 SHA-256 存档的原始资料快照（`SourceSnapshot`）和逐字引文（`Evidence`）；
- **先过代码质检，再入库**：模型给出的草稿必须先通过 5 道确定性质检（查字段、查原文逐字匹配、查口径单位、查信源是否真独立、查独立盲审），通过后才能以条件版本提交（CAS）写入状态库；
- **出现反证时自动撤回下游结论**：建观点时需要先写明“什么信号出现就算我错（`Falsifier`）”。一旦后续资料触发反证，系统会自动顺着依赖链把受影响的判断标记为撤回（`Retracted`），并在查阅旧报告时弹出提醒。

> **使用边界**：IRH 生成的所有报告与可视化界面均为研究状态的只读视图，仅用于辅助梳理行业证据与逻辑链条，不提供实盘交易执行、仓位管理、买卖指令或收益承诺。
>
> 核心领域术语见 [`CONTEXT.md`](CONTEXT.md)，离线浏览与跨版本对比操作指南见 [`docs/usage/`](docs/usage/)。

---

## 1. 工作流程与核心机制

```
                         [ 本地文件 / 目录 / 网页 URL / 采集快照 ]
                                           │
                                           ▼ (入库与正文提取)
                                 [ 内容寻址存储 (CAS) ]
                                 (SHA-256 原文与结构化摘录)
                                           │
                                           ▼
[ 研究提问 / 计划生成 ] ──► [ Research Contract ] (锁定本次允许引用的资料范围与证伪条件)
                                           │
                                           ▼
[ Executor: CLI / API / Ollama ] ──► [ Result Package ] (提出 Claim / Thesis / 证据关联)
                                           │
                                           ▼
[ Reviewer & 5 道质检门禁 ] ──► (逐字引文核对 / 口径单位 / 独立信源 / 语义盲审对比)
                                           │
                                           ▼ (StateDiff + base_state_version 条件提交)
                                   [ State Authority ]
                                           │
                    ┌──────────────────────┼──────────────────────┐
                    ▼                      ▼                      ▼
          [ 带版本的研究状态 ]     [ 预测账本与故障归因 ]    [ 可视化与报告导出 ]
          (支持撤回与跨版本对比)    (到期核对与六类原因记录)  (HTML / Web / 回放 / Markdown)
```

1. **带版本历史的状态库（State Authority）**：基于 SQLite 写锁与版本号校验（`base_state_version`），维护 `原始快照 -> 证据引文 -> 具体判断 -> 核心观点` 四层关系。支持随时回看任意历史版本，也能在旧证据被推翻时自动撤回依赖它的上层结论。
2. **先定范围再研究（Research Contract）**：每次运行前先锁定允许引用的资料快照、问题类型和预设反证条件（`Falsifiers`），防止模型把训练语料里的未经证实传闻混进结论。
3. **5 道代码级质检（5-Stage QA Engine）**：不靠模型“自我反省”，而是用确定性代码逐层拦截：
   - **第 1 关（结构完整性）**：检查返回格式、必填字段与引用结构；
   - **第 2 关（原文逐字核对）**：核对快照 SHA-256，确认每段引文在原文中逐字存在，杜绝编造引文；
   - **第 3 关（时间与口径）**：检查时间窗口、财务口径和数量单位是否前后一致；
   - **第 4 关（信源独立性）**：识别多家媒体转载同一篇通稿的情况，防止把同源洗稿算成“多方交叉验证”；
   - **第 5 关（独立评审）**：由独立 Reviewer 完成盲审或双盲对比评审后才允许入库。
4. **事前预测登记与问题复盘（Forecast & Failure Ledgers）**：
   - **预测账本**：把对未来指标的判断（含截止时间与评判标准）提前记入账本，到期后对照官方发布数据裁定命中与否（`HIT` / `MISS` / `MIXED` / `UNRESOLVED`），并计算 Brier 误差；
   - **六类问题归因**：运行出错或未达预期时，按 `retrieval`（资料获取）、`contract`（任务定义）、`executor`（生成执行）、`qa`（质检拦截）、`state`（状态冲突）、`policy`（策略配置）六类留存记录。
5. **灵活接模型 + 调用额度锁（Providers & Call Ledger）**：
   - **本地订阅 CLI**：直接复用本机已登录的 `codex`、`opencode`、`cline` 命令行工具，无需额外配置 API Key；
   - **多供应商 HTTP API key + 本地 Ollama**：支持 `opencode`（OpenCode Zen，`https://opencode.ai/zen/v1`）、`cline`（Cline Pass 订阅与 `/models` 按量付费余额，`https://api.cline.bot/api/v1`）、`codex`（OpenAI API，`https://api.openai.com/v1`）、`openrouter`（OpenRouter，`https://openrouter.ai/api/v1`）、通用 `api`（DeepSeek / 自建等 OpenAI 兼容接口）及本机 `ollama`。已配置 API Key 时默认优先走 SSE 流式 HTTP 子进程路由（保留外部代理配置），未配置 Key 时回退本地 CLI（WP0 严格的纯文本受限隔离调用仍强制走隔离 CLI）；所有凭据以 `0600` 权限单独存放在仓库外的 `~/.config/irh/credentials.json`；
   - **调用账本（`RealCallLedger`）**：默认处于离线安全模式；只有显式开启 `IRH_REAL_EXECUTION=1`（或在终端输入 `/live on`）才会发起外部模型调用，并受单会话次数上限保护。

---

## 2. 快速上手

### 2.1 交互式研究终端（推荐）

在工作区目录下直接输入 `irh`（或 `irh shell` / `irh chat`），即可进入全屏 Alternate Screen（`altscreen`）交互式终端：

```bash
irh
```

终端采用独立全屏缓冲布局，内置可滚动转录视口（支持鼠标滚轮、`PgUp`/`PgDn` 与 `Shift+↑/↓` 翻阅长输出），退出时自动完整恢复原终端界面；顶部提供**实时多色状态栏**（展示当前工作区、LIVE 预算、Executor/Reviewer 模型名称及思考强度），执行耗时命令（如 `/model`、`/settings`）时立即显示加载提示，底部固定快捷键与输入区：
- **直接输入问题**即可启动 5 阶段研究管线（实时流式展示 AI Agent 联网抓取与推理进度；执行中按 **`Esc`** 可在 150ms 内立即终止后台子进程并返回主界面，不改写工作区状态）；
- **输入 `/`** 立即弹出实时过滤命令菜单（随输入字母动态筛选，支持 **`↑/↓`** 选择、**`Tab`** 补全对象 ID、**`Enter`** 执行）；
- **输入 `/settings`** 打开全屏可视化双栏设置中心（实时拉取各官方端点模型并分 **Free / Paid** 两栏、按供应商与模型名排序展示，支持按模型动态选择实际支持的**思考强度 (Reasoning Effort)**、配置单阶段超时时间、默认调用预算、界面语言与默认工作区，所有设置持久保存至 `~/.config/irh/config.json`）：
| 命令 | 用途 |
| :--- | :--- |
| `/status` | 查看当前工作区版本、资料数量、运行统计与所用模型 |
| `/add <路径\|URL>` | 把本地文件（`.md/.txt/.html/.pdf/.csv/.xml`）、文件夹或网页链接直接解析入库 |
| `/search <关键词或问题>` | 交由当前配置的 AI Agent 自主联网检索并整理研究资料入库 |
| `/ask <问题>` | 围绕资料库提问研究（若工作区为空或加 `--search`，自动先由 AI Agent 联网搜集资料再跑 5 道质检） |
| `/state [版本号]` | 查看当前（或指定历史版本）的观点、判断与证据列表 |
| `/explain <对象ID>` | 展开某条观点或判断背后的完整证据链、原文引文、质检记录和反面证据 |
| `/history <对象ID>` | 查看某条记录从第 1 版（`r1`）到最新版的历次修改原因 |
| `/retract <ID> <原因>` | 撤回某条被推翻的证据或判断，并自动撤回依赖它的下游结论 |
| `/diff [v1] [v2]` | 对比两个版本之间新增、修改或撤回了哪些内容（默认对比上一版与最新版） |
| `/graph` | 在终端打印当前知识图谱的节点、支持/反驳关系和证据路径 |
| `/materials [关键词]` | 浏览已入库的原始资料，或按关键词搜索正文 |
| `/runs [run_id]` | 查看历次研究运行记录及每一步的执行状态 |
| `/forecast [子命令]` | 查看或管理预测账本：`list`、`unresolved`、`resolved`、`history`、`labels`、`record`、`adjudicate` |
| `/failure [子命令]` | 查看或记录六类问题归因：`list`、`show <run_id>`、`record <req.json>` |
| `/calibration` | 查看预测校准统计与样本量门槛状态 |
| `/model [free\|paid\|all\|角色\|编号\|sync]` | 实时拉取官方目录，按**免费 / 付费**分栏及供应商→模型名排序查看可用模型与思考强度（`/model sync` 强制刷新） |
| `/effort [角色] [档位\|default]` | 列出执行器与评审器模型各自的可用推理强度，并支持双栏交互或命令行分别选择（别名 `/reasoning`、`/thinking`） |
| `/auth [子命令]` | 管理模型认证：`status`、`key [openrouter\|opencode\|cline\|codex\|api] [api_key]`（TTY 下可隐藏回显交互输入）、`ollama [model]`、`login <cli>`、`logout` |
| `/live [on [上限]\|off]` | 开启或关闭真实模型调用开关，并设置当前会话的最大调用次数 |
| `/budget` | 查看已用调用次数、剩余额度和每次调用耗时 |
| `/export [文件名.md]` | 把当前工作区的核心结论、原文引文和预测记录导出为一份 Markdown 简报 |
| `/ui [html\|replay\|paper-sim]` | 生成单文件 HTML 可视化报告、故事线回放或模拟沙盒页面 |
| `/cli <子命令...>` | 在终端内直接调用任意底层 `irh` 命令 |
| `/settings` | 打开全屏持久化设置中心（语言、默认 LIVE、预算、单阶段超时、Executor/Reviewer 模型与思考强度等） |
| `/lang [zh\|en]` | 一键切换交互界面语言（中文 `zh` / 英文 `en`） |
| `/confirm [on\|off]` | 开启或关闭写入 Canonical State 前的 `StateDiff` 预览确认提示 |
| `/domain [list\|show\|switch <id>]` | 查看 4 套内置行业规则包、当前工作区口径与单位规则，或一键切换行业包 |
| `/scenarios [版本号]` | 在终端内渲染同主题 `Bull / Base / Bear` 多空竞争情景看板（正反证据净得分与预设反证） |
| `/matrix [版本号]` | 在终端内渲染 `Entity × Metric × CY Period` 跨期核心指标对比矩阵（含财季自动对齐与环比变动） |
| `/showcase [day1\|day2\|day3\|patent\|fa\|export]` | 交互式 3 日半导体旗舰演练、专利尽调/硬件 8D 跨行业演练与 GitHub Pages 静态全息门户导出 |

---

### 2.2 命令行常用操作

所有功能也可以直接在命令行下使用，支持在子目录自动识别工作区，加 `--json` 可输出结构化 JSON：

```bash
# 1. 新建研究工作区
irh init ./my_semi_ws --mode offline --topic semiconductors-hbm
irh init ./my_patent_ws --mode offline --topic sic-mosfet-fto --domain patent-tech-dd

# 2. 导入本地资料、文件夹或网页链接
irh add ./notes/hbm3e_supply.md --date 2026-10-18 --publisher "Industry Note"
irh add https://example.com/research/cowos-update.html --date 2026-10-18

# 3. 提问并跑完 5 道质检（加 --search 可自动先联网搜集资料，加 --confirm 可在入库前预览确认，可用 --executor-effort/--reviewer-effort 覆写推理强度）
irh ask "研究10月前半美股半导体普遍大跌的原因，并给出未来需要重点关注的事件或发布。" --search --confirm
# 4. 查看当前状态、证据链与版本对比
irh status
irh state show
irh state explain ths-hbm-lead
irh state diff --from-version 1 --to-version 2

# 5. 导出 Markdown 研究简报
irh export --out ./hbm_briefing.md
```

---

### 2.3 可视化与回放页面（`irh ui` / `irh report`）

IRH 内置四套纯只读（`?mode=ro`）可视化页面，生成的单文件 HTML 不依赖任何外部服务，双击即可在浏览器打开：

```bash
# 1. 单文件交互式状态报告（含版本切换滑块、证据关系图、多空竞争情景 Bull/Base/Bear 并存对比、跨期指标矩阵与质检统计）
irh ui --mode html --out ./workspace_report.html

# 2. 故事线分步回放器（按时间点逐步回放新资料入库、观点修正、反证撤回与预测裁定）
irh ui --mode replay --out ./storyline_replay.html

# 3. $10,000 虚拟本金沙盒（对比“按证据强弱调仓”、“见新闻就追涨”与“买入持有”的表现差异）
irh ui --mode paper-sim --out ./paper_sandbox.html

# 4. 本地只读 Web 看板（仅绑定 127.0.0.1，支持在线搜索资料库、对比原文修订与查看报告）
irh ui --serve --port 8765
```

---

### 2.4 模型与认证配置（`irh models` / `irh auth`）

```bash
# 查看各渠道（codex / opencode / cline / openrouter / api / ollama）的可用状态
irh auth status

# 方式 A：使用本地订阅 CLI 登录（Codex / OpenCode / Cline）
irh auth login opencode

# 方式 B：安全配置多供应商 API Key（TTY 下执行 --stdin 会隐藏输入并在回车后立即保存，避免密钥留在 Shell 历史中）
irh auth set-key --provider openrouter --stdin   # OpenRouter (https://openrouter.ai/api/v1)
irh auth set-key --provider opencode --stdin     # OpenCode Zen（支持个人 Key 或 'public' 免费通道）
irh auth set-key --provider cline --stdin        # Cline Pass / 按量余额 (https://api.cline.bot/api/v1)
irh auth set-key --provider codex --stdin        # Codex / OpenAI API (https://api.openai.com/v1)
irh auth set-key --provider api --base-url https://api.deepseek.com/v1 --model deepseek-chat --role both --stdin

# 方式 C：使用本机 Ollama 模型
irh auth ollama qwen2.5:14b --role reviewer

# 实时查看 Free / Paid 官方模型目录，或手动补充自定义模型 ID
irh models list
irh models add openrouter deepseek/deepseek-chat
irh config set executor.provider opencode
irh config set executor.model opencode/deepseek-v4.1-flash-free
```


---

### 2.5 内置多行业规则包（`DomainPack`）与 FastAPI / Dify 服务适配

IRH 内置 4 套声明式行业规则包（位于 `src/irh/resources/domains/*.toml`，可通过 `irh init --domain <id>` 指定）：
- `semiconductor`：半导体与算力供应链研究（含美光/英伟达财年向自然年季度对齐、`WSPM/kWSPM` 换算与市占率守恒检查）
- `macro-policy`：宏观经济数据（PCE/CPI/GDP/FOMC）与科技政策合规研究（含 `bps/%` 与 `USD/CNY` 量级换算）
- `patent-tech-dd`：专利无效宣告、FTO 与技术尽职调查（含优先权日/申请日 Cutoff 硬拦截 `QA-SRC-08` 与 `nm/um/mm`、`Hz/GHz` 换算）
- `failure-rca-qa`：硬件与消费电子失效根因分析（8D/FA/RCA，含 `DPPM/%`、`mOhm/Ohm` 换算与对照复现证伪规则）

同时提供标准 **FastAPI & Dify Custom Tool** 适配层（`src/irh/application/service_adapter.py` 与 `examples/fastapi_adapter.py`），将只读工作区状态、多空情景与跨期指标矩阵、5 道确定性 QA 校验与单轮研究封装为 REST 接口及 OpenAPI 3.1.0 规范（`examples/dify_custom_tool_openapi.json`）。
---

## 3. 数据结构与 JSON Schema

跨模块数据统一使用 Pydantic v2 模型（开启 `extra="forbid"`），并同步生成 `schemas/` 目录下的 78 个 JSON Schema：

- **契约代码**：[`src/irh/contracts/`](src/irh/contracts/)
  - `canonical.py`：核心知识对象与支持/反驳关系（`CanonicalRevision`、`CanonicalLink`）
  - `diff.py`：状态变更提案与提交结果（`StateDiff`、`CommitOutcome`）
  - `research.py`：研究任务契约（`ResearchContract`）
  - `result.py`：模型执行产出与引文定位（`ResultPackage`、`Citation`）
  - `review.py`：评审任务与评审意见（`ReviewTask`、`ReviewResult`）
  - `forecast.py`：预测登记、到期流转与结果裁定（`ForecastRecordRequest`、`ForecastAdjudicationRequest`）
  - `failure_attribution.py`：六类问题归因记录（`FailureAttributionRecord`）
  - `reporting.py`：阶段脉冲报告与事后撤回提醒（`PulseReportViewModel`、`ReportCorrectionNotice`）
- **JSON Schema 目录**：[`schemas/`](schemas/)（可运行 `irh schema check` 检查代码模型与 Schema 文件是否一致）。

---

## 4. 安装与本地验证

- **Python 版本**：`>=3.12,<3.13`（推荐 3.12.12）
- **包管理工具**：[uv](https://docs.astral.sh/uv/)

```bash
# 一行命令全局安装 irh（安装后可在任意目录下直接输入 irh 启动）
uv tool install --editable .

# 一行命令强制更新到最新代码并直接启动交互式终端
uv tool install --force --editable . && irh

# 安装开发环境依赖（用于跑测试与静态检查）
uv sync --locked --group dev
# 3. 运行代码规范、类型检查与 Schema 校验
UV_OFFLINE=1 uv run --locked ruff check src/irh
UV_OFFLINE=1 uv run --locked mypy src/irh
UV_OFFLINE=1 uv run --locked irh schema check

# 4. 运行离线测试套件（全程禁用外部网络连接）
UV_OFFLINE=1 uv run --locked pytest --disable-socket
```

---

## License

本项目采用 [Apache License 2.0](LICENSE) 开源协议。
