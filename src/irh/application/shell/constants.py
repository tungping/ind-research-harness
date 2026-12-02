"""Unified slash command registry, groups, and constants for the interactive IRH shell."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CommandGroup:
    """Display group metadata for slash commands in /help and completion menus."""

    id: str
    title_zh: str
    title_en: str
    badge_zh: str
    badge_en: str
    secondary: bool = False

    def title(self, lang: str) -> str:
        return self.title_en if lang == "en" else self.title_zh

    def badge(self, lang: str) -> str:
        return self.badge_en if lang == "en" else self.badge_zh


@dataclass(frozen=True)
class ArgOption:
    """Static subcommand or argument option for a slash command."""

    value: str
    desc_zh: str
    desc_en: str

    def description(self, lang: str) -> str:
        return self.desc_en if lang == "en" else self.desc_zh


@dataclass(frozen=True)
class CommandSpec:
    """Single source of truth for a built-in slash command."""

    name: str
    group: str
    desc_zh: str
    desc_en: str
    handler: str
    args_hint: str = ""
    aliases: tuple[str, ...] = ()
    takes_args: bool = True
    arg_options: tuple[ArgOption, ...] = ()
    arg_completer: str | None = None

    @property
    def syntax(self) -> str:
        return f"{self.name} {self.args_hint}".strip()

    def description(self, lang: str) -> str:
        return self.desc_en if lang == "en" else self.desc_zh


COMMAND_GROUPS: tuple[CommandGroup, ...] = (
    CommandGroup(
        id="research",
        title_zh="研究",
        title_en="Research",
        badge_zh="研究",
        badge_en="Research",
        secondary=False,
    ),
    CommandGroup(
        id="state",
        title_zh="状态与知识库",
        title_en="State & Knowledge",
        badge_zh="状态",
        badge_en="State",
        secondary=False,
    ),
    CommandGroup(
        id="model",
        title_zh="模型与执行",
        title_en="Models & Execution",
        badge_zh="模型",
        badge_en="Model",
        secondary=False,
    ),
    CommandGroup(
        id="system",
        title_zh="工作区与终端",
        title_en="Workspace & Shell",
        badge_zh="系统",
        badge_en="System",
        secondary=False,
    ),
    CommandGroup(
        id="ledger",
        title_zh="账本与校准",
        title_en="Ledgers & Eval",
        badge_zh="账本",
        badge_en="Ledger",
        secondary=True,
    ),
    CommandGroup(
        id="demo",
        title_zh="演示与高级",
        title_en="Showcase & Advanced",
        badge_zh="演示",
        badge_en="Demo",
        secondary=True,
    ),
)

COMMAND_GROUP_BY_ID: dict[str, CommandGroup] = {group.id: group for group in COMMAND_GROUPS}


COMMAND_REGISTRY: tuple[CommandSpec, ...] = (
    # --- research ---
    CommandSpec(
        name="/ask",
        group="research",
        args_hint="<question>",
        desc_zh="运行 5 阶段研究管线，空库时自动联网搜索",
        desc_en="Run 5-stage research inquiry; auto-searches web if empty",
        handler="_cmd_ask",
    ),
    CommandSpec(
        name="/add",
        group="research",
        args_hint="<path|url>",
        desc_zh="导入本地文件、目录或网页为不可变资料快照",
        desc_en="Ingest local file, directory, or URL into workspace",
        handler="_cmd_add",
    ),
    CommandSpec(
        name="/search",
        group="research",
        args_hint="<query>",
        desc_zh="联网搜索新闻并自动抓取入库",
        desc_en="Search live web news and ingest digest into workspace",
        handler="_cmd_search",
    ),
    CommandSpec(
        name="/materials",
        group="research",
        args_hint="[q]",
        aliases=("/mat",),
        desc_zh="浏览已入库资料快照或按关键词检索全文",
        desc_en="List saved source snapshots or search full text",
        handler="_cmd_materials",
    ),
    CommandSpec(
        name="/runs",
        group="research",
        args_hint="[run_id]",
        desc_zh="查看全部研究运行记录或指定运行详情",
        desc_en="List research runs or inspect a specific run",
        handler="_cmd_runs",
    ),
    CommandSpec(
        name="/review",
        group="research",
        args_hint="<run_id>",
        desc_zh="对等待评审的运行执行双盲评审与质检",
        desc_en="Run blind-compare review and QA on a waiting run",
        handler="_cmd_review",
    ),
    CommandSpec(
        name="/export",
        group="research",
        args_hint="[out.md|--stdout]",
        desc_zh="导出当前工作区结论、证据与预测为 Markdown",
        desc_en="Export theses, claims, evidence and forecasts to Markdown",
        handler="_cmd_export",
    ),
    CommandSpec(
        name="/ui",
        group="research",
        args_hint="[mode]",
        desc_zh="生成离线交互式 HTML 可视化报告看板",
        desc_en="Generate offline interactive HTML visualization report",
        handler="_cmd_ui",
        arg_options=(
            ArgOption(
                value="html",
                desc_zh="单文件交互式全息报告看板",
                desc_en="Interactive single-file HTML dashboard",
            ),
            ArgOption(
                value="replay",
                desc_zh="历史 Cutoff 观点演进回放看板",
                desc_en="Historical cutoff conviction replay",
            ),
            ArgOption(
                value="paper-sim",
                desc_zh="研究观点驱动模拟组合看板",
                desc_en="Research-driven paper portfolio simulation",
            ),
            ArgOption(
                value="studio",
                desc_zh="启动本地交互式 Studio WebUI 工作台",
                desc_en="Launch local interactive Studio WebUI workbench",
            ),
        ),
    ),
    # --- state ---
    CommandSpec(
        name="/status",
        group="state",
        desc_zh="查看工作区概览、当前版本、快照数与模型角色",
        desc_en="Show workspace overview, state version, snapshots & models",
        handler="_cmd_status",
        takes_args=False,
    ),
    CommandSpec(
        name="/state",
        group="state",
        args_hint="[v]",
        desc_zh="查看当前或指定版本 Canonical State 结论与证据",
        desc_en="List objects in Canonical State at version v",
        handler="_cmd_state",
    ),
    CommandSpec(
        name="/explain",
        group="state",
        args_hint="<id>",
        desc_zh="展开单条结论或证据的溯源链、引文与反证",
        desc_en="Inspect provenance chain, quotes & counter-evidence",
        handler="_cmd_explain",
        arg_completer="objects",
    ),
    CommandSpec(
        name="/history",
        group="state",
        args_hint="<id>",
        desc_zh="查看单条结论或证据对象的历次版本修订",
        desc_en="Show full revision history of a state object",
        handler="_cmd_history",
        arg_completer="objects",
    ),
    CommandSpec(
        name="/diff",
        group="state",
        args_hint="[v1] [v2]",
        desc_zh="对比两个 State 版本之间的新增、修改与撤回",
        desc_en="Compare additions, updates and retractions across versions",
        handler="_cmd_diff",
    ),
    CommandSpec(
        name="/retract",
        group="state",
        args_hint="<id> <why>",
        desc_zh="撤回指定记录并计算下游级联失效",
        desc_en="Retract an object and compute downstream cascade",
        handler="_cmd_retract",
        arg_completer="objects",
    ),
    CommandSpec(
        name="/graph",
        group="state",
        desc_zh="打印当前工作区行业知识图谱节点与关系路径",
        desc_en="Print industry knowledge graph nodes and provenance paths",
        handler="_cmd_graph",
        takes_args=False,
    ),
    CommandSpec(
        name="/scenarios",
        group="state",
        args_hint="[v]",
        aliases=("/scenario",),
        desc_zh="渲染多空竞争情景看板与预设反证条件",
        desc_en="Render Bull / Base / Bear competing scenarios board",
        handler="_cmd_scenarios",
    ),
    CommandSpec(
        name="/matrix",
        group="state",
        args_hint="[v]",
        desc_zh="渲染跨期核心指标对齐对比矩阵",
        desc_en="Render cross-period entity and metric alignment matrix",
        handler="_cmd_matrix",
    ),
    # --- model ---
    CommandSpec(
        name="/model",
        group="model",
        args_hint="[role] [#|p:m]",
        aliases=("/models",),
        desc_zh="交互搜索选择模型，或查看编号目录/切换执行器与评审器模型",
        desc_en="Interactive searchable model picker, or list/switch executor & reviewer models",
        handler="_cmd_model",
        arg_completer="model",
    ),
    CommandSpec(
        name="/effort",
        group="model",
        args_hint="[role] [level|default]",
        aliases=("/reasoning", "/thinking"),
        desc_zh="列出并分别选择执行器与评审器模型的推理强度",
        desc_en="List and select reasoning effort for executor and reviewer models",
        handler="_cmd_effort",
        arg_completer="effort",
    ),
    CommandSpec(
        name="/auth",
        group="model",
        args_hint="[op]",
        desc_zh="查看或配置本地 CLI 订阅与 API/Ollama 凭据",
        desc_en="Inspect or configure CLI subscription & API/Ollama auth",
        handler="_cmd_auth",
        arg_options=(
            ArgOption(
                value="status",
                desc_zh="查看全部供应源鉴权状态与端点",
                desc_en="Show auth status for all providers",
            ),
            ArgOption(
                value="key",
                desc_zh="配置 OpenRouter / OpenCode / Cline / Codex / 通用 API 密钥与端点",
                desc_en="Configure API key and base URL (openrouter/opencode/cline/codex/api)",
            ),
            ArgOption(
                value="ollama",
                desc_zh="配置本地 Ollama 端点与默认模型",
                desc_en="Configure local Ollama endpoint and default model",
            ),
            ArgOption(
                value="login",
                desc_zh="引导登录本地订阅 CLI 工具",
                desc_en="Launch login flow for a local CLI provider",
            ),
            ArgOption(
                value="logout",
                desc_zh="移除已保存的 API 或 Ollama 凭据",
                desc_en="Remove saved API or Ollama credentials",
            ),
        ),
    ),
    CommandSpec(
        name="/live",
        group="model",
        args_hint="[on [max]|off]",
        desc_zh="开启或关闭当前会话的真实模型调用开关",
        desc_en="Toggle live LLM execution and session call budget",
        handler="_cmd_live",
        arg_options=(
            ArgOption(
                value="on",
                desc_zh="开启真实大模型调用",
                desc_en="Enable live LLM calls",
            ),
            ArgOption(
                value="off",
                desc_zh="切换回离线安全模式",
                desc_en="Switch back to offline safe mode",
            ),
        ),
    ),
    CommandSpec(
        name="/budget",
        group="model",
        aliases=("/ledger",),
        desc_zh="查看当前进程真实调用预算与调用记录",
        desc_en="Inspect real-call quota and invocation history",
        handler="_cmd_budget",
        takes_args=False,
    ),
    CommandSpec(
        name="/probe",
        group="model",
        desc_zh="零调用探测本地 CLI 与端点可用性",
        desc_en="Probe local CLI binaries and endpoints with 0 LLM calls",
        handler="_cmd_probe",
        takes_args=False,
    ),
    # --- system ---
    CommandSpec(
        name="/ws",
        group="system",
        args_hint="[path]",
        desc_zh="查看或切换当前活动的工作区目录",
        desc_en="Show or switch the active workspace directory",
        handler="_cmd_ws",
    ),
    CommandSpec(
        name="/init",
        group="system",
        args_hint="<path> [mode]",
        desc_zh="初始化新的研究工作区并切换为当前工作区",
        desc_en="Initialize a new workspace and switch to it",
        handler="_cmd_init",
    ),
    CommandSpec(
        name="/domain",
        group="system",
        args_hint="[op]",
        desc_zh="查看内置行业规则包或切换当前工作区规则",
        desc_en="List built-in DomainPacks or switch workspace domain",
        handler="_cmd_domain",
        arg_options=(
            ArgOption(
                value="list",
                desc_zh="列出全部 4 套内置行业规则包",
                desc_en="List all 4 built-in DomainPacks",
            ),
            ArgOption(
                value="show",
                desc_zh="查看当前工作区激活的行业规则详情",
                desc_en="Show active workspace DomainPack details",
            ),
            ArgOption(
                value="switch semiconductor",
                desc_zh="切换为半导体与算力供应链行业包",
                desc_en="Switch to Semiconductor & HBM supply chain",
            ),
            ArgOption(
                value="switch macro-policy",
                desc_zh="切换为宏观经济发布与科技政策合规行业包",
                desc_en="Switch to Macro & Policy compliance",
            ),
            ArgOption(
                value="switch patent-tech-dd",
                desc_zh="切换为专利无效宣告与技术尽职调查行业包",
                desc_en="Switch to Patent invalidity & tech DD",
            ),
            ArgOption(
                value="switch failure-rca-qa",
                desc_zh="切换为硬件与消费电子失效根因分析行业包",
                desc_en="Switch to Hardware 8D failure RCA quality",
            ),
        ),
    ),
    CommandSpec(
        name="/settings",
        group="system",
        args_hint="[op]",
        aliases=("/setting", "/prefs"),
        desc_zh="打开持久化设置页或修改常用偏好配置",
        desc_en="Open persistent settings menu or update saved options",
        handler="_cmd_settings",
        arg_options=(
            ArgOption(
                value="show",
                desc_zh="查看全部持久化设置项",
                desc_en="Show all persistent settings",
            ),
            ArgOption(
                value="lang zh",
                desc_zh="设置默认界面语言为中文",
                desc_en="Persist Chinese UI language",
            ),
            ArgOption(
                value="lang en",
                desc_zh="设置默认界面语言为英文",
                desc_en="Persist English UI language",
            ),
            ArgOption(
                value="live on",
                desc_zh="启动时默认开启真实调用模式",
                desc_en="Enable LIVE mode on startup",
            ),
            ArgOption(
                value="live off",
                desc_zh="启动时默认使用离线安全模式",
                desc_en="Use OFFLINE safe mode on startup",
            ),
            ArgOption(
                value="confirm on",
                desc_zh="默认开启入库前确认提示",
                desc_en="Enable StateDiff confirmation on commit",
            ),
            ArgOption(
                value="confirm off",
                desc_zh="质检通过后自动入库不提示",
                desc_en="Auto-commit after QA pass without prompt",
            ),
        ),
    ),
    CommandSpec(
        name="/lang",
        group="system",
        args_hint="[zh|en]",
        aliases=("/language",),
        desc_zh="切换并保存终端界面中英文显示",
        desc_en="Switch and persist shell UI language",
        handler="_cmd_lang",
        arg_options=(
            ArgOption(
                value="zh",
                desc_zh="切换并保存为中文界面",
                desc_en="Switch and save Chinese UI",
            ),
            ArgOption(
                value="en",
                desc_zh="切换并保存为英文界面",
                desc_en="Switch and save English UI",
            ),
        ),
    ),
    CommandSpec(
        name="/confirm",
        group="system",
        args_hint="[on|off]",
        desc_zh="切换并保存入库前 StateDiff 确认开关",
        desc_en="Toggle StateDiff confirmation before commit",
        handler="_cmd_confirm",
        arg_options=(
            ArgOption(
                value="on",
                desc_zh="入库前弹出 StateDiff 预览确认",
                desc_en="Prompt with StateDiff preview before commit",
            ),
            ArgOption(
                value="off",
                desc_zh="质检通过后自动入库",
                desc_en="Auto-commit after QA pass",
            ),
        ),
    ),
    CommandSpec(
        name="/help",
        group="system",
        args_hint="[all|group|cmd]",
        aliases=("/?", "/h"),
        desc_zh="按分组查看斜杠命令说明与用法",
        desc_en="Show grouped slash commands and usage details",
        handler="_cmd_help",
        arg_completer="help",
    ),
    CommandSpec(
        name="/clear",
        group="system",
        desc_zh="清屏并重新绘制顶部欢迎面板",
        desc_en="Clear terminal screen and redraw welcome banner",
        handler="_cmd_clear",
        takes_args=False,
    ),
    CommandSpec(
        name="/quit",
        group="system",
        aliases=("/exit", "/q"),
        desc_zh="退出交互式研究终端",
        desc_en="Exit the interactive research shell",
        handler="_cmd_quit",
        takes_args=False,
    ),
    # --- ledger (secondary) ---
    CommandSpec(
        name="/forecast",
        group="ledger",
        args_hint="[op]",
        desc_zh="管理预登记预测账本与结果裁决",
        desc_en="Manage forecast ledger and outcome adjudication",
        handler="_cmd_forecast",
        arg_options=(
            ArgOption(
                value="list",
                desc_zh="列出全部预登记预测条目",
                desc_en="List all registered forecasts",
            ),
            ArgOption(
                value="unresolved",
                desc_zh="列出尚未裁决的到期预测",
                desc_en="List unresolved due forecasts",
            ),
            ArgOption(
                value="resolved",
                desc_zh="列出已裁决预测分母记录",
                desc_en="List resolved forecast denominator",
            ),
            ArgOption(
                value="history",
                desc_zh="查看指定预测的版本修订历史",
                desc_en="Show revision history for a forecast ID",
            ),
            ArgOption(
                value="labels",
                desc_zh="查看指定预测的结果标签历史",
                desc_en="Show outcome label history for a forecast ID",
            ),
            ArgOption(
                value="record",
                desc_zh="从 JSON 请求文件录入新预测",
                desc_en="Record a new forecast from JSON request",
            ),
            ArgOption(
                value="adjudicate",
                desc_zh="从 JSON 请求文件裁决预测结果",
                desc_en="Adjudicate a forecast from JSON request",
            ),
        ),
    ),
    CommandSpec(
        name="/failure",
        group="ledger",
        args_hint="[op]",
        desc_zh="管理 6 类失败归因账本与运行记录",
        desc_en="Manage 6-category failure attribution ledger",
        handler="_cmd_failure",
        arg_options=(
            ArgOption(
                value="list",
                desc_zh="列出当前工作区失败归因记录",
                desc_en="List recorded failure attributions",
            ),
            ArgOption(
                value="show",
                desc_zh="查看指定运行 ID 的归因详情",
                desc_en="Show failure attribution for a run ID",
            ),
            ArgOption(
                value="record",
                desc_zh="从 JSON 请求文件录入失败归因",
                desc_en="Record failure attribution from JSON request",
            ),
        ),
    ),
    CommandSpec(
        name="/calibration",
        group="ledger",
        desc_zh="查看预测校准概览与样本成熟门禁状态",
        desc_en="Show calibration overview and sample readiness gate",
        handler="_cmd_calibration",
    ),
    # --- demo (secondary) ---
    CommandSpec(
        name="/showcase",
        group="demo",
        args_hint="[step]",
        desc_zh="运行 3 日旗舰演练与跨行业沙盘演示",
        desc_en="Run 3-day flagship and multi-domain showcase",
        handler="_cmd_showcase",
        arg_options=(
            ArgOption(
                value="day1",
                desc_zh="Day 1: 基准入库与多空情景、财季对齐矩阵",
                desc_en="Day 1: Baseline, fiscal alignment and 3 scenarios",
            ),
            ArgOption(
                value="day2",
                desc_zh="Day 2: 同源去重与 110% 市占率红队拦截",
                desc_en="Day 2: Origin dedup and 110% share interception",
            ),
            ArgOption(
                value="day3",
                desc_zh="Day 3: 砍单证伪触发 Bull 撤回与更正警示",
                desc_en="Day 3: Falsifier triggers Bull retraction and alert",
            ),
            ArgOption(
                value="patent",
                desc_zh="跨行业演练: 专利优先权日 Cutoff 硬拦截",
                desc_en="Cross-domain: Patent priority date cutoff check",
            ),
            ArgOption(
                value="fa",
                desc_zh="跨行业演练: 硬件 8D 失效根因分析与单位换算",
                desc_en="Cross-domain: Hardware 8D failure RCA showcase",
            ),
            ArgOption(
                value="all",
                desc_zh="顺序运行全部 3 日演练与跨行业演示",
                desc_en="Run all flagship and cross-domain showcase steps",
            ),
            ArgOption(
                value="export",
                desc_zh="导出静态全息演示门户与 OpenAPI 描述",
                desc_en="Export static showcase portal and OpenAPI schema",
            ),
        ),
    ),
    CommandSpec(
        name="/cli",
        group="demo",
        args_hint="<args...>",
        desc_zh="在终端内直接透传执行任意原生 irh 子命令",
        desc_en="Run any raw irh CLI subcommand inside the shell",
        handler="_cmd_cli_passthrough",
    ),
)


def _build_command_lookup(
    registry: tuple[CommandSpec, ...],
    groups: dict[str, CommandGroup],
) -> dict[str, CommandSpec]:
    lookup: dict[str, CommandSpec] = {}
    for spec in registry:
        if spec.group not in groups:
            raise ValueError(f"Unknown command group '{spec.group}' for '{spec.name}'")
        for raw_key in (spec.name, *spec.aliases):
            key = raw_key.lower()
            if not key.startswith("/"):
                raise ValueError(f"Command key '{raw_key}' must start with '/'")
            if key in lookup:
                raise ValueError(
                    f"Duplicate command key '{key}' between '{lookup[key].name}' and '{spec.name}'"
                )
            lookup[key] = spec
    return lookup


COMMAND_LOOKUP: dict[str, CommandSpec] = _build_command_lookup(
    COMMAND_REGISTRY, COMMAND_GROUP_BY_ID
)

SLASH_COMMANDS_EN: tuple[tuple[str, str], ...] = tuple(
    (spec.syntax, spec.desc_en) for spec in COMMAND_REGISTRY
)

SLASH_COMMANDS_ZH: tuple[tuple[str, str], ...] = tuple(
    (spec.syntax, spec.desc_zh) for spec in COMMAND_REGISTRY
)

SLASH_COMMANDS: tuple[tuple[str, str], ...] = tuple(
    (spec.syntax, f"{spec.desc_en} ({spec.desc_zh})") for spec in COMMAND_REGISTRY
)

PASSTHROUGH_CLI_GROUPS: frozenset[str] = frozenset(
    {
        "run",
        "relay",
        "qa",
        "state",
        "report",
        "schema",
        "eval",
        "failure",
        "forecast",
        "source",
        "material",
        "automation",
        "policy",
        "config",
        "models",
        "auth",
        "export",
        "ingest",
        "scan",
        "triage",
        "backup",
        "restore",
        "demo",
        "verify",
        "doctor",
    }
)
