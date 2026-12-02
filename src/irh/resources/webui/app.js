import { getJson, postJson, subscribeAskStream, uploadRawFile } from "/static/api.js";

const STAGE_ORDER = [
  { key: "0_AGENT_SEARCH", label: "联网检索" },
  { key: "1_CONTRACT", label: "契约锁定" },
  { key: "2_EXECUTOR", label: "模型抽取" },
  { key: "3_REVIEWER", label: "独立评审" },
  { key: "4_QA_GATE", label: "质检门禁" },
  { key: "5_COMMIT", label: "状态提交" },
];

const STAGE_ALIAS = {
  "3_REVIEWER_BLIND": "3_REVIEWER",
  "3_REVIEWER_COMPARE": "3_REVIEWER",
};

const state = {
  bootstrap: null,
  overview: null,
  catalog: null,
  materials: [],
  depth: "STANDARD",
  activeJobId: null,
  activeSource: null,
  selectedSnapshotId: null,
  activeView: "ask",
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function clearNode(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function formatValidityBadge(validity) {
  const val = String(validity || "active").toLowerCase();
  if (val === "active") return el("span", "badge badge-ok", "有效");
  if (val === "retracted" || val === "invalidated") {
    return el("span", "badge badge-danger", "已撤回");
  }
  return el("span", "badge badge-warn", val);
}

function setFeedback(targetEl, msg, isError = false) {
  targetEl.textContent = msg || "";
  targetEl.classList.toggle("hidden", !msg);
  targetEl.classList.toggle("feedback-error", Boolean(isError));
}

function initTheme() {
  const saved = localStorage.getItem("irh-studio-theme");
  const isDark = saved === "dark";
  document.documentElement.setAttribute("data-theme", isDark ? "dark" : "light");
  const btn = document.getElementById("btn-theme-toggle");
  btn.textContent = isDark ? "亮色纸面" : "深灰";
}

function toggleTheme() {
  const cur = document.documentElement.getAttribute("data-theme") === "dark";
  const next = cur ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  localStorage.setItem("irh-studio-theme", next);
  document.getElementById("btn-theme-toggle").textContent = next === "dark" ? "亮色纸面" : "深灰";
}

function openDrawer(title, subtitle, buildFn) {
  const drawer = document.getElementById("detail-drawer");
  document.getElementById("drawer-title").textContent = title;
  document.getElementById("drawer-subtitle").textContent = subtitle || "";
  const body = document.getElementById("drawer-body");
  clearNode(body);
  buildFn(body);
  drawer.classList.remove("hidden");
  drawer.setAttribute("aria-hidden", "false");
}

function closeDrawer() {
  const drawer = document.getElementById("detail-drawer");
  drawer.classList.add("hidden");
  drawer.setAttribute("aria-hidden", "true");
}

function isTableSeparatorLine(line) {
  const trimmed = line.trim();
  if (!trimmed.startsWith("|")) return false;
  return /^\|[\s:-]+\|/.test(trimmed);
}

function splitMarkdownRow(line) {
  return line
    .trim()
    .replace(/^\|/, "")
    .replace(/\|$/, "")
    .split("|")
    .map((cell) => cell.trim());
}

function appendHighlightedText(container, text, query) {
  if (!query) {
    container.textContent = text;
    return false;
  }
  const idx = text.toLowerCase().indexOf(query.toLowerCase());
  if (idx === -1) {
    container.textContent = text;
    return false;
  }
  container.appendChild(document.createTextNode(text.slice(0, idx)));
  const mark = el("mark", "", text.slice(idx, idx + query.length));
  mark.dataset.citeHit = "1";
  container.appendChild(mark);
  container.appendChild(document.createTextNode(text.slice(idx + query.length)));
  return true;
}

function renderDocumentBody(container, text, highlightLocator, highlightQuote) {
  const lines = String(text || "").split(/\r?\n/);
  let hitElement = null;
  let i = 0;

  while (i < lines.length) {
    if (
      lines[i].trim().startsWith("|") &&
      i + 1 < lines.length &&
      isTableSeparatorLine(lines[i + 1])
    ) {
      const wrap = el("div", "md-table-wrap");
      const table = el("table", "clean-table");
      const thead = el("thead");
      const headTr = el("tr");
      splitMarkdownRow(lines[i]).forEach((cell) => {
        headTr.appendChild(el("th", "", cell));
      });
      thead.appendChild(headTr);
      table.appendChild(thead);

      const tbody = el("tbody");
      i += 2;
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        const tr = el("tr");
        splitMarkdownRow(lines[i]).forEach((cell) => {
          const td = el("td");
          const hit = appendHighlightedText(td, cell, highlightQuote);
          if (hit && !hitElement) hitElement = td;
          tr.appendChild(td);
        });
        tbody.appendChild(tr);
        i += 1;
      }
      table.appendChild(tbody);
      wrap.appendChild(table);
      container.appendChild(wrap);
      continue;
    }

    const chunk = [];
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !(lines[i].trim().startsWith("|") && i + 1 < lines.length && isTableSeparatorLine(lines[i + 1]))
    ) {
      chunk.push(lines[i]);
      i += 1;
    }
    if (chunk.length) {
      const rawBlock = chunk.join("\n");
      const p = el("p", "doc-paragraph");
      let matched = false;
      if (highlightLocator && rawBlock.includes(highlightLocator)) {
        matched = appendHighlightedText(p, rawBlock, highlightLocator);
      }
      if (!matched) {
        matched = appendHighlightedText(p, rawBlock, highlightQuote);
      }
      if (matched && !hitElement) hitElement = p;
      container.appendChild(p);
    }
    while (i < lines.length && lines[i].trim() === "") i += 1;
  }

  return hitElement;
}

async function openSnapshotInDrawer(snapshotId, locator = "", quote = "") {
  openDrawer("资料原文", snapshotId, (body) => {
    body.appendChild(el("p", "subtle-note", "正在加载原文快照..."));
  });
  try {
    const data = await getJson(`/api/materials/show?snapshot_id=${encodeURIComponent(snapshotId)}`);
    const item = (data.items || [])[0];
    if (!item) {
      openDrawer("资料原文", snapshotId, (body) => {
        body.appendChild(el("p", "feedback-error", "未找到对应资料快照。"));
      });
      return;
    }
    openDrawer(item.publisher || "资料原文", item.canonical_locator || snapshotId, (body) => {
      const meta = el("details", "meta-details");
      meta.appendChild(el("summary", "", "来源元数据"));
      const metaList = el("div", "mt-sm");
      metaList.appendChild(el("div", "", `快照标识: ${item.snapshot_id}`));
      metaList.appendChild(el("div", "", `发布时间: ${item.published_at || "-"}`));
      metaList.appendChild(el("div", "", `状态: ${item.body_status || "-"}`));
      meta.appendChild(metaList);
      body.appendChild(meta);

      const contentWrap = el("div", "mt-sm");
      const hitEl = renderDocumentBody(
        contentWrap,
        item.body || "(当前快照暂无可阅读正文)",
        locator,
        quote
      );
      if ((locator || quote) && !hitEl) {
        body.appendChild(
          el("p", "subtle-note", "未在正文中精确匹配到引文片段，已展示快照顶部。")
        );
      }
      body.appendChild(contentWrap);
      if (hitEl) {
        requestAnimationFrame(() => {
          const target = hitEl.querySelector("[data-cite-hit]") || hitEl;
          target.scrollIntoView({ block: "center" });
        });
      }
    });
  } catch (err) {
    openDrawer("资料原文", snapshotId, (body) => {
      body.appendChild(el("p", "feedback-error", err.message));
    });
  }
}

function openObjectInDrawer(objectId) {
  const histories = (state.overview && state.overview.object_histories) || {};
  const hist = histories[objectId];
  if (!hist || !hist.length) {
    openSnapshotInDrawer(objectId);
    return;
  }
  const latest = hist[hist.length - 1];
  openDrawer("对象溯源", `${latest.kind || "object"} · v${latest.state_version}`, (body) => {
    body.appendChild(el("p", "result-statement", latest.summary || objectId));
    const badgeRow = el("div", "cite-row");
    badgeRow.appendChild(formatValidityBadge(latest.validity));
    badgeRow.appendChild(el("span", "badge badge-neutral", `置信度: ${latest.confidence || "unknown"}`));
    body.appendChild(badgeRow);

    if (latest.retraction_reason) {
      const ret = el("div", "alert-card alert-danger");
      ret.textContent = `撤回说明: ${latest.retraction_reason}`;
      body.appendChild(ret);
    }

    const payload = latest.payload || {};
    if (payload.snapshot_id) {
      const btn = el("button", "cite-chip mt-sm", `打开来源快照 (${payload.locator || "原文"})`);
      btn.type = "button";
      btn.addEventListener("click", () => {
        openSnapshotInDrawer(payload.snapshot_id, payload.locator || "", payload.extracted_text || "");
      });
      body.appendChild(btn);
    }

    const revDetails = el("details", "meta-details");
    revDetails.appendChild(el("summary", "", `修订历史 (${hist.length} 次)`));
    hist.forEach((rev) => {
      const row = el("div", "panel-card mt-sm");
      row.appendChild(
        el("div", "subtle-note", `r${rev.revision} · 状态 v${rev.state_version} · ${rev.validity}`)
      );
      row.appendChild(el("div", "", rev.summary || ""));
      revDetails.appendChild(row);
    });
    body.appendChild(revDetails);

    const techDetails = el("details", "meta-details");
    techDetails.appendChild(el("summary", "", "技术标识与原始载荷"));
    techDetails.appendChild(el("div", "", `object_id: ${objectId}`));
    techDetails.appendChild(el("div", "", `commit_id: ${latest.commit_id || "-"}`));
    const pre = el("pre", "pre-diff", JSON.stringify(payload, null, 2));
    techDetails.appendChild(pre);
    body.appendChild(techDetails);
  });
}

function renderTopbarAndFooter() {
  const boot = state.bootstrap;
  if (!boot) return;
  document.getElementById("ws-title").textContent = boot.workspace.topic_id || boot.workspace.workspace_id;

  const domainSel = document.getElementById("domain-select");
  clearNode(domainSel);
  (boot.available_domains || []).forEach((dom) => {
    const opt = el("option", "", dom.name || dom.domain_id);
    opt.value = dom.domain_id;
    if (dom.domain_id === boot.active_domain.domain_id) opt.selected = true;
    domainSel.appendChild(opt);
  });

  const ledger = boot.call_ledger || {};
  document.getElementById("quota-pill").textContent = `调用 ${ledger.calls_count ?? 0} / ${ledger.max_calls ?? 0}`;

  const modeBadge = document.getElementById("mode-badge");
  modeBadge.textContent = boot.real_execution_enabled ? "实时模式" : "离线模式";
  modeBadge.className = boot.real_execution_enabled ? "pill pill-live" : "pill pill-muted";

  const urlBtn = document.getElementById("btn-add-url");
  const urlInput = document.getElementById("url-input");
  if (!boot.web_fetch_enabled) {
    urlBtn.title = "当前处于离线模式，需开启 IRH_REAL_EXECUTION=1 或 IRH_ALLOW_WEB_FETCH=1";
    urlInput.placeholder = "离线模式禁用外部抓取";
  } else {
    urlBtn.title = "抓取公开网页入库";
    urlInput.placeholder = "输入公开网页 URL 抓取...";
  }

  const notice = (state.overview && state.overview.governance_notice) || {};
  if (notice.scope_statement) {
    document.getElementById("footer-scope").textContent =
      `研究工具输出不构成任何投资或交易建议 · ${notice.scope_statement}`;
  }
}

function renderMaterialsList(items) {
  const list = document.getElementById("materials-list");
  clearNode(list);
  if (!items.length) {
    list.appendChild(el("li", "subtle-note", "暂无入库资料，拖入文件即可开始。"));
    return;
  }
  items.forEach((item) => {
    const li = el("li", "material-item");
    if (item.snapshot_id === state.selectedSnapshotId) li.classList.add("active");

    const titleText = item.title || item.canonical_locator || item.publisher || item.snapshot_id;
    li.appendChild(el("div", "material-title", titleText));

    const meta = el("div", "material-meta");
    meta.appendChild(el("span", "", item.published_at || item.acquired_at?.slice(0, 10) || ""));
    meta.appendChild(el("span", "badge badge-neutral", item.source_type || item.publisher || "文档"));
    li.appendChild(meta);

    li.addEventListener("click", () => {
      state.selectedSnapshotId = item.snapshot_id;
      renderMaterialsList(items);
      openSnapshotInDrawer(item.snapshot_id);
    });
    list.appendChild(li);
  });
}

async function refreshMaterials(query = "") {
  const url = query
    ? `/api/materials/search?query=${encodeURIComponent(query)}&limit=50`
    : "/api/materials?limit=50";
  const data = await getJson(url);
  state.materials = data.items || [];
  renderMaterialsList(state.materials);
}

function populateVersionSelectors() {
  const ov = state.overview;
  if (!ov) return;
  const maxVer = Number(ov.workspace?.current_state_version || 0);
  const selectors = [
    document.getElementById("scenarios-ver-select"),
    document.getElementById("graph-ver-select"),
    document.getElementById("diff-from-select"),
    document.getElementById("diff-to-select"),
  ];
  selectors.forEach((sel) => clearNode(sel));
  for (let v = 0; v <= maxVer; v += 1) {
    selectors.forEach((sel) => {
      const opt = el("option", "", `v${v}`);
      opt.value = String(v);
      sel.appendChild(opt);
    });
  }
  document.getElementById("scenarios-ver-select").value = String(maxVer);
  document.getElementById("graph-ver-select").value = String(maxVer);
  document.getElementById("diff-from-select").value = String(Math.max(0, maxVer - 1));
  document.getElementById("diff-to-select").value = String(maxVer);
}

function renderScenariosAndMatrix(payload) {
  const scenGrid = document.getElementById("scenarios-grid");
  clearNode(scenGrid);
  const scen = (payload && payload.competing_scenarios) || { branches: [] };
  const branches = scen.branches || [];
  if (!branches.length) {
    scenGrid.appendChild(el("div", "panel-card", "当前版本暂无多空情景分支。"));
  } else {
    branches.forEach((b) => {
      const card = el("div", "scenario-card");
      const head = el("div", "row-between");
      head.appendChild(el("strong", "", b.branch_role || "情景"));
      head.appendChild(formatValidityBadge(b.validity));
      card.appendChild(head);
      card.appendChild(el("div", "", b.statement || ""));
      const score = el(
        "div",
        "subtle-note",
        `净支持得分 ${b.net_support_score >= 0 ? "+" : ""}${b.net_support_score}（支持 ${b.supports_count} / 反驳 ${b.contradicts_count}）`
      );
      card.appendChild(score);
      card.addEventListener("click", () => openObjectInDrawer(b.object_id));
      scenGrid.appendChild(card);
    });
  }

  const thead = document.getElementById("matrix-thead");
  const tbody = document.getElementById("matrix-tbody");
  clearNode(thead);
  clearNode(tbody);
  const mat = (payload && payload.metric_matrix) || { periods: [], rows: [] };
  const periods = mat.periods || [];
  const headRow = el("tr");
  ["主体", "指标", "单位", ...periods, "最新变动"].forEach((col) => {
    headRow.appendChild(el("th", "", col));
  });
  thead.appendChild(headRow);

  const rows = mat.rows || [];
  if (!rows.length) {
    const tr = el("tr");
    const td = el("td", "subtle-note", "当前版本暂无结构化跨期指标。");
    td.colSpan = 4 + periods.length;
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }

  rows.forEach((r) => {
    const tr = el("tr");
    tr.appendChild(el("td", "", r.entity));
    tr.appendChild(el("td", "", r.metric));
    tr.appendChild(el("td", "", r.currency ? `${r.unit} (${r.currency})` : r.unit));
    periods.forEach((p) => {
      const cell = (r.cells_by_period || {})[p];
      const td = el("td");
      if (cell) {
        td.textContent = cell.has_conflict ? `${cell.value} !` : cell.value;
        td.addEventListener("click", (ev) => {
          ev.stopPropagation();
          openObjectInDrawer(cell.object_id);
        });
      } else {
        td.textContent = "-";
      }
      tr.appendChild(td);
    });
    const delta = r.delta_pct !== null && r.delta_pct !== undefined ? `${r.delta_pct}%` : "-";
    tr.appendChild(el("td", "", delta));
    tbody.appendChild(tr);
  });
}

function renderEvidenceGraph(ver) {
  const container = document.getElementById("graph-canvas");
  clearNode(container);
  const snap = state.overview && state.overview.version_snapshots && state.overview.version_snapshots[String(ver)];
  const graph = snap && snap.graph;
  if (!graph || !graph.nodes || !graph.nodes.length) {
    container.appendChild(el("p", "subtle-note", `版本 v${ver} 暂无证据关系节点。`));
    return;
  }

  const NS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", "0 0 920 500");
  svg.setAttribute("width", "100%");
  svg.setAttribute("height", "440");

  const nodeMap = {};
  graph.nodes.forEach((n) => {
    nodeMap[n.node_id] = n;
  });

  const edgeEls = [];
  graph.edges.forEach((e) => {
    const src = nodeMap[e.owner_id];
    const tgt = nodeMap[e.target_id];
    if (!src || !tgt) return;
    const x1 = src.x;
    const y1 = src.y + 22;
    const x2 = tgt.x;
    const y2 = tgt.y - 24;
    const midY = (y1 + y2) / 2;

    const path = document.createElementNS(NS, "path");
    path.setAttribute("d", `M ${x1} ${y1} C ${x1} ${midY}, ${x2} ${midY}, ${x2} ${y2}`);
    path.setAttribute("fill", "none");
    path.setAttribute(
      "stroke",
      e.relation === "contradicts" ? "var(--danger)" : e.is_provenance ? "var(--subtle)" : "var(--ok)"
    );
    path.setAttribute("stroke-width", "1.7");
    if (e.relation === "contradicts") path.setAttribute("stroke-dasharray", "5 4");
    else if (e.is_provenance) path.setAttribute("stroke-dasharray", "3 3");
    svg.appendChild(path);
    edgeEls.push({ owner: e.owner_id, target: e.target_id, el: path });
  });

  const nodeEls = {};
  graph.nodes.forEach((n) => {
    const g = document.createElementNS(NS, "g");
    g.style.cursor = "pointer";
    const w = 176;
    const h = 44;
    const rx = n.x - w / 2;
    const ry = n.y - h / 2;

    let stroke = "#3B6E8C";
    let fill = "var(--surface)";
    if (n.validity === "retracted") {
      stroke = "var(--danger)";
      fill = "var(--danger-soft)";
    } else if (n.kind === "thesis") {
      stroke = "var(--accent)";
    } else if (n.kind === "evidence") {
      stroke = "var(--ok)";
    } else if (n.kind === "source_snapshot" || n.kind === "source") {
      stroke = "var(--warn)";
    }

    const rect = document.createElementNS(NS, "rect");
    rect.setAttribute("x", String(rx));
    rect.setAttribute("y", String(ry));
    rect.setAttribute("width", String(w));
    rect.setAttribute("height", String(h));
    rect.setAttribute("rx", "7");
    rect.setAttribute("fill", fill);
    rect.setAttribute("stroke", stroke);
    rect.setAttribute("stroke-width", "1.8");
    g.appendChild(rect);

    const shortSum = n.summary && n.summary.length > 18 ? `${n.summary.slice(0, 17)}…` : n.summary || n.label;
    const txt = document.createElementNS(NS, "text");
    txt.setAttribute("x", String(n.x));
    txt.setAttribute("y", String(ry + 26));
    txt.setAttribute("fill", "var(--fg)");
    txt.setAttribute("font-size", "11.5");
    txt.setAttribute("text-anchor", "middle");
    txt.textContent = shortSum;
    g.appendChild(txt);

    g.addEventListener("click", () => {
      const related = new Set([n.node_id]);
      edgeEls.forEach((edge) => {
        const hit = edge.owner === n.node_id || edge.target === n.node_id;
        edge.el.setAttribute("opacity", hit ? "1" : "0.18");
        edge.el.setAttribute("stroke-width", hit ? "2.6" : "1.4");
        if (hit) {
          related.add(edge.owner);
          related.add(edge.target);
        }
      });
      Object.entries(nodeEls).forEach(([nid, nodeGroup]) => {
        nodeGroup.setAttribute("opacity", related.has(nid) ? "1" : "0.35");
      });
      openObjectInDrawer(n.node_id);
    });

    svg.appendChild(g);
    nodeEls[n.node_id] = g;
  });

  container.appendChild(svg);
}

async function runStateDiff() {
  const fromVer = document.getElementById("diff-from-select").value;
  const toVer = document.getElementById("diff-to-select").value;
  const sumEl = document.getElementById("diff-summary");
  const listEl = document.getElementById("diff-list");
  clearNode(sumEl);
  clearNode(listEl);

  const data = await getJson(
    `/api/state/diff?from_version=${encodeURIComponent(fromVer)}&to_version=${encodeURIComponent(toVer)}`
  );
  const s = data.summary || {};
  sumEl.textContent = `v${fromVer} → v${toVer}：新增 ${s.added_count ?? 0} · 更新 ${s.updated_count ?? 0} · 撤回 ${s.retracted_count ?? 0} · 替代 ${s.superseded_count ?? 0}`;

  const changes = data.object_changes || [];
  if (!changes.length) {
    listEl.appendChild(el("div", "panel-card", "所选版本区间无变更。"));
    return;
  }
  changes.forEach((c) => {
    const card = el("div", "result-card");
    const head = el("div", "result-head");
    head.appendChild(el("strong", "", c.primary_change || "变更"));
    head.appendChild(formatValidityBadge(c.to?.validity));
    card.appendChild(head);
    card.appendChild(el("p", "result-statement", c.to?.summary || c.object_id));
    card.addEventListener("click", () => openObjectInDrawer(c.object_id));
    listEl.appendChild(card);
  });
}

async function renderQaAndFailures() {
  const data = await getJson("/api/failures");
  const countsRow = document.getElementById("failure-counts-row");
  clearNode(countsRow);
  const counts = data.failure_counts_by_category || {};
  const labels = {
    retrieval: "检索",
    contract: "契约",
    executor: "执行器",
    qa: "质检",
    state: "状态",
    policy: "策略",
  };
  Object.entries(labels).forEach(([k, label]) => {
    const tile = el("div", "kpi-tile");
    tile.appendChild(el("div", "kpi-name", label));
    tile.appendChild(el("div", "kpi-num", String(counts[k] ?? 0)));
    countsRow.appendChild(tile);
  });

  const qaList = document.getElementById("qa-reports-list");
  clearNode(qaList);
  const reps = data.qa_reports || [];
  if (!reps.length) {
    qaList.appendChild(el("p", "subtle-note", "暂无质检报告记录。"));
  } else {
    reps.slice(-8).reverse().forEach((q) => {
      const row = el("div", "row-between");
      row.appendChild(el("span", "", `运行 ${q.run_id?.slice(0, 10) || "-"} (${q.stage_count || 0} 项)`));
      row.appendChild(el("span", q.passed ? "badge badge-ok" : "badge badge-danger", q.passed ? "通过" : "拦截"));
      qaList.appendChild(row);
    });
  }

  const failList = document.getElementById("failure-records-list");
  clearNode(failList);
  const recs = data.failure_records || [];
  if (!recs.length) {
    failList.appendChild(el("p", "subtle-note", "暂无故障归因记录。"));
  } else {
    recs.forEach((f) => {
      const card = el("div", "panel-card");
      card.appendChild(el("div", "badge badge-warn", labels[f.category] || f.category || "未知"));
      card.appendChild(el("p", "mt-sm", f.summary || ""));
      failList.appendChild(card);
    });
  }
}

function renderProgressSteps(activeKey, completedSet, terminalState = null) {
  const wrap = document.getElementById("progress-steps");
  clearNode(wrap);
  STAGE_ORDER.forEach((step) => {
    const pill = el("span", "step-pill", step.label);
    if (completedSet.has(step.key)) {
      pill.classList.add("done");
    } else if (activeKey === step.key) {
      if (terminalState === "cancelled") pill.classList.add("cancelled");
      else if (terminalState === "blocked") pill.classList.add("blocked");
      else pill.classList.add("running");
    }
    wrap.appendChild(pill);
  });
}

function renderAskResults(res) {
  const container = document.getElementById("ask-results");
  clearNode(container);

  const theses = res.proposed_theses || [];
  const claims = res.proposed_claims || [];
  if (!theses.length && !claims.length) {
    container.appendChild(el("div", "panel-card", `运行完成（${res.resolution || res.stage || "DONE"}），本次未新增观点或判断。`));
    return;
  }

  theses.forEach((t) => {
    const card = el("article", "result-card");
    const head = el("div", "result-head");
    head.appendChild(el("strong", "", t.title || "核心观点"));
    head.appendChild(el("span", "badge badge-neutral", `观点 · ${t.confidence || "unknown"}`));
    card.appendChild(head);
    card.appendChild(el("p", "result-statement", t.statement || ""));
    container.appendChild(card);
  });

  claims.forEach((c) => {
    const card = el("article", "result-card");
    const head = el("div", "result-head");
    head.appendChild(el("strong", "", c.subject || "研究判断"));
    head.appendChild(el("span", "badge badge-ok", `置信度: ${c.confidence || "unknown"}`));
    card.appendChild(head);
    card.appendChild(el("p", "result-statement", c.statement || ""));

    const cits = c.citations || [];
    if (cits.length) {
      const citRow = el("div", "cite-row");
      cits.forEach((cit, idx) => {
        const chip = el("button", "cite-chip", `[${idx + 1}]`);
        chip.type = "button";
        chip.title = cit.locator || cit.snapshot_id || "查看原文";
        chip.addEventListener("click", () => {
          openSnapshotInDrawer(cit.snapshot_id, cit.locator || "", cit.quote || "");
        });
        citRow.appendChild(chip);
      });
      card.appendChild(citRow);
    }

    const tech = el("details", "meta-details");
    tech.appendChild(el("summary", "", "技术信息"));
    tech.appendChild(el("div", "", `claim_id: ${c.claim_id || "-"} · 状态版本 v${res.resulting_state_version ?? "-"}`));
    card.appendChild(tech);
    container.appendChild(card);
  });
}

function setAskRunning(running) {
  document.getElementById("btn-start-ask").disabled = running;
  document.getElementById("btn-stop-ask").classList.toggle("hidden", !running);
}

async function handleAskSubmit(ev) {
  ev.preventDefault();
  const q = document.getElementById("ask-input").value.trim();
  if (!q) return;

  const alertEl = document.getElementById("ask-alert");
  alertEl.classList.add("hidden");
  clearNode(document.getElementById("ask-results"));

  const progressCard = document.getElementById("progress-card");
  progressCard.classList.remove("hidden");
  const logList = document.getElementById("stage-log-list");
  clearNode(logList);

  const completed = new Set();
  let lastCanonical = "1_CONTRACT";
  renderProgressSteps(lastCanonical, completed);
  document.getElementById("progress-summary").textContent = "正在提交研究任务...";
  setAskRunning(true);

  try {
    const started = await postJson("/api/ask/start", {
      question: q,
      depth: state.depth,
      auto_search: document.getElementById("auto-search-toggle").checked,
    });
    state.activeJobId = started.job_id;

    state.activeSource = subscribeAskStream(started.job_id, {
      onStage(payload) {
        const raw = payload.stage || "";
        const canonical = STAGE_ALIAS[raw] || payload.canonical_stage || raw;
        if (lastCanonical && lastCanonical !== canonical) {
          completed.add(lastCanonical);
        }
        lastCanonical = canonical;
        renderProgressSteps(canonical, completed);
        document.getElementById("progress-summary").textContent = payload.detail || canonical;
        logList.appendChild(el("li", "", `${raw}: ${payload.detail || ""}`));
      },
      async onResult(res) {
        setAskRunning(false);
        state.activeJobId = null;
        if (lastCanonical) completed.add(lastCanonical);
        const stepsDone = new Set(res.steps_completed || []);
        if (stepsDone.has("5_STATE_COMMITTED")) {
          STAGE_ORDER.slice(1).forEach((s) => completed.add(s.key));
        }
        renderProgressSteps(null, completed);
        document.getElementById("progress-summary").textContent =
          `已完成 · 当前状态 v${res.resulting_state_version ?? "-"}`;
        renderAskResults(res);
        await reloadWorkspaceData();
      },
      onScopeBlocked(payload) {
        setAskRunning(false);
        state.activeJobId = null;
        renderProgressSteps(lastCanonical, completed, "blocked");
        document.getElementById("progress-summary").textContent = "请求被安全门禁拦截";
        alertEl.className = "alert-card alert-danger";
        alertEl.textContent = `安全门禁拦截 (${payload.verdict || "BLOCKED"}): ${payload.reason || "不符合工作区研究范围"}`;
        alertEl.classList.remove("hidden");
      },
      onCancelled(payload) {
        setAskRunning(false);
        state.activeJobId = null;
        renderProgressSteps(lastCanonical, completed, "cancelled");
        document.getElementById("progress-summary").textContent = payload.reason || "任务已手动停止";
      },
      onError(payload) {
        setAskRunning(false);
        state.activeJobId = null;
        renderProgressSteps(lastCanonical, completed, "blocked");
        document.getElementById("progress-summary").textContent = "任务执行失败";
        alertEl.className = "alert-card alert-danger";
        alertEl.textContent = payload.error || "执行失败";
        alertEl.classList.remove("hidden");
      },
    });
  } catch (err) {
    setAskRunning(false);
    alertEl.className = "alert-card alert-danger";
    alertEl.textContent = err.message;
    alertEl.classList.remove("hidden");
  }
}

async function handleCancelAsk() {
  if (!state.activeJobId) return;
  try {
    await postJson("/api/ask/cancel", { job_id: state.activeJobId });
  } catch (err) {
    document.getElementById("progress-summary").textContent = `停止失败: ${err.message}`;
  }
}

async function handleUploadFiles(files) {
  const fb = document.getElementById("ingest-feedback");
  if (!files || !files.length) return;
  setFeedback(fb, `正在入库 ${files.length} 个文件...`);
  try {
    for (const file of files) {
      await uploadRawFile(file);
    }
    setFeedback(fb, `已成功入库 ${files.length} 个文件。`);
    await reloadWorkspaceData();
  } catch (err) {
    setFeedback(fb, `上传失败: ${err.message}`, true);
  }
}

function populateRoleControls(prefix, roleCfg, cat) {
  const provSel = document.getElementById(`cfg-${prefix}-provider`);
  const filterInput = document.getElementById(`cfg-${prefix}-filter`);
  const modSel = document.getElementById(`cfg-${prefix}-model`);
  const effSel = document.getElementById(`cfg-${prefix}-effort`);

  const fillEfforts = (effortVal) => {
    const prov = provSel.value;
    const pInfo = (cat.providers || {})[prov] || { efforts_by_model: {} };
    clearNode(effSel);
    const defOpt = el("option", "", "默认");
    defOpt.value = "";
    effSel.appendChild(defOpt);
    const efforts = (pInfo.efforts_by_model || {})[modSel.value] || [];
    efforts.forEach((ef) => {
      const o = el("option", "", ef);
      o.value = ef;
      if (ef === effortVal) o.selected = true;
      effSel.appendChild(o);
    });
  };

  const renderModels = (selectedModel, selectedEffort) => {
    const prov = provSel.value;
    const pInfo = (cat.providers || {})[prov] || { models: [], entries: [], efforts_by_model: {} };
    const query = (filterInput.value || "").trim().toLowerCase();
    const rawEntries = Array.isArray(pInfo.entries) && pInfo.entries.length
      ? pInfo.entries.map((item) => ({ model: item.model, tier: item.tier }))
      : (pInfo.models || []).map((m) => ({ model: m, tier: "paid" }));

    if (selectedModel && !rawEntries.some((item) => item.model === selectedModel)) {
      rawEntries.unshift({ model: selectedModel, tier: "custom" });
    }

    const filtered = query
      ? rawEntries.filter((item) => item.model.toLowerCase().includes(query))
      : rawEntries;

    clearNode(modSel);
    if (!filtered.length) {
      const emptyOpt = el("option", "", "无匹配模型");
      emptyOpt.value = selectedModel || "";
      modSel.appendChild(emptyOpt);
    } else {
      filtered.forEach((item) => {
        const suffix = item.tier === "free" ? " (免费)" : "";
        const o = el("option", "", `${item.model}${suffix}`);
        o.value = item.model;
        if (item.model === selectedModel) o.selected = true;
        modSel.appendChild(o);
      });
    }
    fillEfforts(selectedEffort || "");
  };

  clearNode(provSel);
  Object.keys(cat.providers || {}).forEach((p) => {
    const pInfo = cat.providers[p] || {};
    const label = pInfo.is_live ? p : `${p} (内置)`;
    const o = el("option", "", label);
    o.value = p;
    if (p === roleCfg.provider) o.selected = true;
    provSel.appendChild(o);
  });

  filterInput.value = "";
  provSel.onchange = () => {
    filterInput.value = "";
    renderModels("", "");
  };
  filterInput.oninput = () => renderModels(modSel.value, effSel.value);
  modSel.onchange = () => fillEfforts("");
  renderModels(roleCfg.model, roleCfg.reasoning_effort);
}

async function loadSettingsCatalog({ forceRefresh = false, preserveSelection = false } = {}) {
  const statusEl = document.getElementById("settings-status");
  const refreshBtn = document.getElementById("btn-refresh-catalog");
  refreshBtn.disabled = true;
  setFeedback(statusEl, "正在同步实时模型目录...");

  const prevExec = preserveSelection
    ? {
        provider: document.getElementById("cfg-exec-provider").value,
        model: document.getElementById("cfg-exec-model").value,
        reasoning_effort: document.getElementById("cfg-exec-effort").value || null,
      }
    : null;
  const prevRev = preserveSelection
    ? {
        provider: document.getElementById("cfg-rev-provider").value,
        model: document.getElementById("cfg-rev-model").value,
        reasoning_effort: document.getElementById("cfg-rev-effort").value || null,
      }
    : null;

  try {
    const catUrl = forceRefresh ? "/api/settings/catalog?refresh=1" : "/api/settings/catalog";
    const [boot, cat] = await Promise.all([
      getJson("/api/studio/bootstrap"),
      getJson(catUrl),
    ]);
    state.bootstrap = boot;
    state.catalog = cat;

    populateRoleControls("exec", prevExec && prevExec.provider ? prevExec : boot.config.executor, cat);
    populateRoleControls("rev", prevRev && prevRev.provider ? prevRev : boot.config.reviewer, cat);
    if (!preserveSelection) {
      document.getElementById("cfg-max-calls").value = String(
        boot.config.tui.default_max_calls || 12
      );
    }

    const sum = cat.summary || {};
    const failed = sum.failed_providers || [];
    if ((sum.live_total || 0) > 0) {
      let msg = `已同步实时模型：免费 ${sum.free_count ?? 0} 个 · 付费 ${sum.paid_count ?? 0} 个`;
      if (failed.length) msg += `（以下源拉取失败，已回退内置：${failed.join(", ")}）`;
      setFeedback(statusEl, msg);
    } else {
      setFeedback(statusEl, "未获取到远端实时模型，当前显示内置候选列表。");
    }
  } catch (err) {
    setFeedback(statusEl, err.message, true);
  } finally {
    refreshBtn.disabled = false;
  }
}

async function openSettingsModal() {
  const modal = document.getElementById("settings-modal");
  modal.classList.remove("hidden");
  await loadSettingsCatalog({ forceRefresh: true, preserveSelection: false });
}

async function handleSaveSettings(ev) {
  ev.preventDefault();
  const statusEl = document.getElementById("settings-status");
  setFeedback(statusEl, "正在保存...");
  try {
    await postJson("/api/settings/update", {
      executor_provider: document.getElementById("cfg-exec-provider").value,
      executor_model: document.getElementById("cfg-exec-model").value,
      executor_reasoning_effort: document.getElementById("cfg-exec-effort").value || null,
      reviewer_provider: document.getElementById("cfg-rev-provider").value,
      reviewer_model: document.getElementById("cfg-rev-model").value,
      reviewer_reasoning_effort: document.getElementById("cfg-rev-effort").value || null,
      default_max_calls: Number(document.getElementById("cfg-max-calls").value),
    });
    document.getElementById("settings-modal").classList.add("hidden");
    await reloadWorkspaceData();
  } catch (err) {
    setFeedback(statusEl, `保存失败: ${err.message}`, true);
  }
}

function openMaterialDiffModal() {
  const modal = document.getElementById("mat-diff-modal");
  const oldSel = document.getElementById("mat-diff-old");
  const newSel = document.getElementById("mat-diff-new");
  clearNode(oldSel);
  clearNode(newSel);
  clearNode(document.getElementById("mat-diff-output"));
  const snaps = (state.overview && state.overview.materials && state.overview.materials.snapshots) || [];
  snaps.forEach((s, idx) => {
    const label = `${s.publisher || "文档"} · ${s.published_at || s.snapshot_id}`;
    const o1 = el("option", "", label);
    o1.value = s.snapshot_id;
    const o2 = el("option", "", label);
    o2.value = s.snapshot_id;
    if (idx === 1) o2.selected = true;
    oldSel.appendChild(o1);
    newSel.appendChild(o2);
  });
  modal.classList.remove("hidden");
}

async function runMaterialDiff() {
  const out = document.getElementById("mat-diff-output");
  clearNode(out);
  const fromId = document.getElementById("mat-diff-old").value;
  const toId = document.getElementById("mat-diff-new").value;
  if (!fromId || !toId) return;
  try {
    const res = await getJson(
      `/api/materials/diff?from_snapshot_id=${encodeURIComponent(fromId)}&to_snapshot_id=${encodeURIComponent(toId)}`
    );
    const bodyDiff = (res.components && res.components.body) || {};
    out.appendChild(el("pre", "pre-diff", bodyDiff.unified_diff || "两份快照正文无差异。"));
  } catch (err) {
    out.appendChild(el("p", "feedback-error", err.message));
  }
}

function switchView(viewName) {
  state.activeView = viewName;
  document.querySelectorAll(".view-tab").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === viewName);
  });
  document.querySelectorAll(".view-pane").forEach((pane) => {
    pane.classList.toggle("hidden", pane.id !== `view-${viewName}`);
  });
  if (viewName === "scenarios") {
    const ver = document.getElementById("scenarios-ver-select").value;
    getJson(`/api/scenarios-matrix?state_version=${encodeURIComponent(ver)}`).then(
      renderScenariosAndMatrix
    );
  } else if (viewName === "graph") {
    renderEvidenceGraph(document.getElementById("graph-ver-select").value);
  } else if (viewName === "diff") {
    runStateDiff();
  } else if (viewName === "qa") {
    renderQaAndFailures();
  }
}

async function reloadWorkspaceData() {
  const [boot, overview] = await Promise.all([
    getJson("/api/studio/bootstrap"),
    getJson("/api/overview"),
  ]);
  state.bootstrap = boot;
  state.overview = overview;
  renderTopbarAndFooter();
  populateVersionSelectors();
  await refreshMaterials(document.getElementById("material-search").value.trim());
  if (state.activeView === "scenarios") {
    renderScenariosAndMatrix(overview);
  } else if (state.activeView === "graph") {
    renderEvidenceGraph(document.getElementById("graph-ver-select").value);
  } else if (state.activeView === "diff") {
    await runStateDiff();
  } else if (state.activeView === "qa") {
    await renderQaAndFailures();
  }
}

function wireEvents() {
  document.getElementById("btn-toggle-sidebar").addEventListener("click", () => {
    document.getElementById("workspace-body").classList.toggle("sidebar-collapsed");
  });
  document.getElementById("btn-theme-toggle").addEventListener("click", toggleTheme);
  document.getElementById("btn-close-drawer").addEventListener("click", closeDrawer);

  document.getElementById("domain-select").addEventListener("change", async (ev) => {
    await postJson("/api/domain/switch", { domain_id: ev.target.value });
    await reloadWorkspaceData();
  });

  document.getElementById("btn-export-html").addEventListener("click", async () => {
    const fb = document.getElementById("ingest-feedback");
    try {
      const res = await postJson("/api/export/html", {});
      setFeedback(fb, `已导出至 ${res.output_path}`);
      if (res.download_url) {
        window.open(res.download_url, "_blank", "noopener");
      }
    } catch (err) {
      setFeedback(fb, `导出失败: ${err.message}`, true);
    }
  });

  const dropZone = document.getElementById("drop-zone");
  const fileInput = document.getElementById("file-input");
  dropZone.addEventListener("click", () => fileInput.click());
  dropZone.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" || ev.key === " ") {
      ev.preventDefault();
      fileInput.click();
    }
  });
  dropZone.addEventListener("dragover", (ev) => {
    ev.preventDefault();
    dropZone.classList.add("drag-over");
  });
  dropZone.addEventListener("dragleave", () => dropZone.classList.remove("drag-over"));
  dropZone.addEventListener("drop", (ev) => {
    ev.preventDefault();
    dropZone.classList.remove("drag-over");
    handleUploadFiles(ev.dataTransfer.files);
  });
  fileInput.addEventListener("change", () => {
    handleUploadFiles(fileInput.files);
    fileInput.value = "";
  });

  document.getElementById("url-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const input = document.getElementById("url-input");
    const url = input.value.trim();
    const fb = document.getElementById("ingest-feedback");
    if (!url) return;
    setFeedback(fb, "正在抓取...");
    try {
      await postJson("/api/materials/add-url", { url });
      input.value = "";
      setFeedback(fb, "网页已抓取并入库。");
      await reloadWorkspaceData();
    } catch (err) {
      setFeedback(fb, err.message, true);
    }
  });

  let searchTimer = null;
  document.getElementById("material-search").addEventListener("input", (ev) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => refreshMaterials(ev.target.value.trim()), 200);
  });

  document.querySelectorAll(".view-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });

  document.querySelectorAll(".seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.depth = btn.dataset.depth || "STANDARD";
      document.querySelectorAll(".seg-btn").forEach((b) => {
        b.classList.toggle("active", b === btn);
      });
    });
  });

  document.getElementById("ask-form").addEventListener("submit", handleAskSubmit);
  document.getElementById("btn-stop-ask").addEventListener("click", handleCancelAsk);

  document.getElementById("scenarios-ver-select").addEventListener("change", async (ev) => {
    const data = await getJson(`/api/scenarios-matrix?state_version=${encodeURIComponent(ev.target.value)}`);
    renderScenariosAndMatrix(data);
  });
  document.getElementById("graph-ver-select").addEventListener("change", (ev) => {
    renderEvidenceGraph(ev.target.value);
  });
  document.getElementById("btn-run-diff").addEventListener("click", runStateDiff);

  document.getElementById("btn-open-settings").addEventListener("click", openSettingsModal);
  document.getElementById("btn-refresh-catalog").addEventListener("click", () => {
    loadSettingsCatalog({ forceRefresh: true, preserveSelection: true });
  });
  document.getElementById("btn-close-settings").addEventListener("click", () => {
    document.getElementById("settings-modal").classList.add("hidden");
  });
  document.getElementById("btn-cancel-settings").addEventListener("click", () => {
    document.getElementById("settings-modal").classList.add("hidden");
  });
  document.getElementById("settings-form").addEventListener("submit", handleSaveSettings);

  document.getElementById("btn-open-mat-diff").addEventListener("click", openMaterialDiffModal);
  document.getElementById("btn-close-mat-diff").addEventListener("click", () => {
    document.getElementById("mat-diff-modal").classList.add("hidden");
  });
  document.getElementById("btn-run-mat-diff").addEventListener("click", runMaterialDiff);
}

initTheme();
wireEvents();
reloadWorkspaceData().catch((err) => {
  const fb = document.getElementById("ingest-feedback");
  setFeedback(fb, `初始化失败: ${err.message}`, true);
});
