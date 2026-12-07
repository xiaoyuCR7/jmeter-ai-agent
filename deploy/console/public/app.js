(() => {
  "use strict";

  // Keep read-only token strictly in closure memory (never persisted to browser storage).
  let mcpToken = "";
  let pendingDecision = null;
  // Incremented on lock so in-flight responses from a locked session are discarded.
  let sessionGen = 0;

  const els = {
    tokenInput: document.getElementById("mcpTokenInput"),
    connectBtn: document.getElementById("connectBtn"),
    lockBtn: document.getElementById("lockBtn"),
    banner: document.getElementById("statusBanner"),
    serviceMeta: document.getElementById("serviceMeta"),
    execCount: document.getElementById("execCount"),
    execBody: document.getElementById("execTableBody"),
    factBadge: document.getElementById("factBadge"),
    detail: document.getElementById("detailContainer"),
    approvalsCount: document.getElementById("approvalsCount"),
    approvalsList: document.getElementById("approvalsList"),
    hypCount: document.getElementById("hypCount"),
    hypList: document.getElementById("hypList"),
    goalsCount: document.getElementById("goalsCount"),
    goalsList: document.getElementById("goalsList"),
    dialog: document.getElementById("approvalDialog"),
    form: document.getElementById("approvalForm"),
    modalTitle: document.getElementById("approvalModalTitle"),
    modalMeta: document.getElementById("approvalModalMeta"),
    approvalTokenInput: document.getElementById("approvalTokenInput"),
    cancelDecisionBtn: document.getElementById("cancelDecisionBtn"),
  };

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function makeEl(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function setBanner(text, kind) {
    els.banner.className = "banner " + (kind || "info");
    els.banner.textContent = text;
  }

  function fmtNum(val, unit) {
    if (typeof val !== "number" || !Number.isFinite(val)) return "N/A";
    const s = Number.isInteger(val) ? String(val) : val.toFixed(2).replace(/\.?0+$/, "");
    return unit ? s + unit : s;
  }

  function statusClass(status) {
    const s = String(status || "").toLowerCase();
    if (s === "pass" || s === "ok" || s === "completed" || s === "confirmed" || s === "active") return "pass";
    if (s === "fail" || s === "failed" || s === "refuted" || s === "error") return "fail";
    return "warn";
  }

  async function apiGet(path) {
    const headers = { Accept: "application/json" };
    if (mcpToken) {
      headers.Authorization = "Bearer " + mcpToken;
    }
    const resp = await fetch(path, { method: "GET", headers, credentials: "omit" });
    if (!resp.ok) {
      let detail = "HTTP " + resp.status;
      try {
        const body = await resp.json();
        if (body && body.detail) detail = String(body.detail);
      } catch (_err) {
        // ignore JSON parse failure
      }
      throw new Error(detail);
    }
    return resp.json();
  }

  function renderServiceMeta(service) {
    clearNode(els.serviceMeta);
    if (!service) {
      els.serviceMeta.classList.add("hidden");
      return;
    }
    els.serviceMeta.classList.remove("hidden");
    const items = [
      "Mode: " + (service.deploy_mode || "unknown"),
      "Version: " + (service.version || "n/a"),
      "GoalRuntime: " + (service.goal_runtime_enabled ? "enabled" : "disabled"),
      "IM Channels: " + ((service.configured_im_channels || []).join(", ") || "none"),
    ];
    for (const label of items) {
      els.serviceMeta.appendChild(makeEl("span", "pill", label));
    }
  }

  function renderExecutions(executions) {
    clearNode(els.execBody);
    els.execCount.textContent = String(executions.length);
    if (!executions.length) {
      const tr = document.createElement("tr");
      const td = makeEl("td", "muted", "No executions found yet.");
      td.colSpan = 6;
      tr.appendChild(td);
      els.execBody.appendChild(tr);
      return;
    }
    for (const exe of executions) {
      const tr = document.createElement("tr");

      const tdName = document.createElement("td");
      const selectBtn = makeEl("button", "btn ghost", exe.test_plan_name || exe.id);
      selectBtn.type = "button";
      selectBtn.setAttribute("aria-label", "Inspect evidence for execution " + exe.id);
      selectBtn.addEventListener("click", () => loadExecutionDetail(exe.id));
      tdName.appendChild(selectBtn);
      tdName.appendChild(makeEl("div", "muted", exe.id + " · " + (exe.project_id || "default")));
      tr.appendChild(tdName);

      tr.appendChild(makeEl("td", "", exe.engine || "jmeter"));

      const tdStatus = document.createElement("td");
      tdStatus.appendChild(makeEl("span", "pill " + statusClass(exe.gate_status || exe.status), exe.gate_status || exe.status));
      tr.appendChild(tdStatus);

      const sum = exe.summary || {};
      const sm = sum.streaming_metrics || null;
      const latTxt = sm && sm.ttft_p95_ms !== undefined && sm.ttft_p95_ms !== null
        ? fmtNum(sum.p95_response_time, "ms") + " / TTFT " + fmtNum(sm.ttft_p95_ms, "ms")
        : fmtNum(sum.p95_response_time, "ms");
      tr.appendChild(makeEl("td", "", latTxt));

      const errTxt = sm && sm.stream_interruption_rate !== undefined && sm.stream_interruption_rate !== null
        ? fmtNum(sum.error_rate, "%") + " / Int " + fmtNum(sm.stream_interruption_rate, "%")
        : fmtNum(sum.error_rate, "%");
      tr.appendChild(makeEl("td", "", errTxt));

      const tpsTxt = sm && sm.tokens_per_sec !== undefined && sm.tokens_per_sec !== null
        ? fmtNum(sum.throughput) + " / " + fmtNum(sm.tokens_per_sec, " tok/s")
        : fmtNum(sum.throughput);
      tr.appendChild(makeEl("td", "", tpsTxt));

      els.execBody.appendChild(tr);
    }
  }

  function renderDetail(data) {
    clearNode(els.detail);
    const exe = data.execution || {};
    const fc = data.fact_check || null;
    if (fc) {
      els.factBadge.className = "pill " + (fc.valid ? "pass" : "fail");
      els.factBadge.textContent = fc.valid
        ? "FactValidator: PASS (0 mismatches)"
        : "FactValidator: FAIL (" + (fc.mismatches || []).length + " mismatches)";
    } else {
      els.factBadge.className = "pill";
      els.factBadge.textContent = exe.status || "loaded";
    }

    const head = makeEl("div", "item-card");
    head.appendChild(makeEl("strong", "", (exe.test_plan_name || exe.id) + " (" + exe.id + ")"));
    head.appendChild(makeEl("div", "muted", "Project: " + (exe.project_id || "default") + " · Engine: " + (exe.engine || "jmeter")));
    els.detail.appendChild(head);

    if (data.requirements_verdict) {
      const rv = data.requirements_verdict;
      const box = makeEl("div", "item-card");
      const srcSuffix = rv.evaluation_source === "current_requirements_reevaluation" ? " (reevaluated)" : "";
      box.appendChild(makeEl("strong", "", "Requirements Verdict: " + String(rv.verdict || "none").toUpperCase() + srcSuffix));
      box.appendChild(
        makeEl("div", "muted", "Passed: " + (rv.passed || 0) + " · Failed: " + (rv.failed || 0) + " · Missing: " + (rv.missing || 0))
      );
      els.detail.appendChild(box);
    }

    if (data.pr_comment_markdown) {
      els.detail.appendChild(makeEl("h4", "", "PR Evidence Report (Markdown)"));
      els.detail.appendChild(makeEl("pre", "code-block", data.pr_comment_markdown));
    } else {
      els.detail.appendChild(makeEl("p", "muted", "No PR report available for this execution yet."));
    }
  }

  async function loadExecutionDetail(executionId) {
    const gen = sessionGen;
    try {
      setBanner("Loading evidence for " + executionId + "...", "info");
      const data = await apiGet("/api/v1/console/executions/" + encodeURIComponent(executionId));
      if (gen !== sessionGen) return;
      renderDetail(data);
      setBanner("Loaded read-only evidence for " + executionId, "ok");
    } catch (err) {
      if (gen !== sessionGen) return;
      setBanner("Failed to load execution detail: " + err.message, "error");
    }
  }

  function openApprovalDialog(ticket, approved) {
    pendingDecision = { ticketId: ticket.ticket_id, approved };
    els.modalTitle.textContent = (approved ? "Approve" : "Reject") + " Ticket " + ticket.ticket_id;
    els.modalMeta.textContent = "Tool: " + ticket.tool_name + " · Reason: " + (ticket.reason || "policy requires approval");
    els.approvalTokenInput.value = "";
    els.dialog.showModal();
  }

  function renderApprovals(tickets) {
    clearNode(els.approvalsList);
    els.approvalsCount.textContent = String(tickets.length);
    if (!tickets.length) {
      els.approvalsList.appendChild(makeEl("p", "muted", "No pending approval tickets."));
      return;
    }
    for (const ticket of tickets) {
      const card = makeEl("div", "item-card");
      const head = makeEl("div", "item-card-head");
      head.appendChild(makeEl("strong", "", ticket.tool_name + " (" + ticket.ticket_id + ")"));
      head.appendChild(makeEl("span", "pill warn", ticket.status || "pending"));
      card.appendChild(head);
      card.appendChild(makeEl("div", "muted", "Reason: " + (ticket.reason || "Policy check")));
      card.appendChild(makeEl("pre", "code-block", JSON.stringify(ticket.arguments || {}, null, 2)));

      const actions = makeEl("div", "item-actions");
      const approveBtn = makeEl("button", "btn primary", "Approve");
      approveBtn.type = "button";
      approveBtn.addEventListener("click", () => openApprovalDialog(ticket, true));
      const rejectBtn = makeEl("button", "btn danger", "Reject");
      rejectBtn.type = "button";
      rejectBtn.addEventListener("click", () => openApprovalDialog(ticket, false));
      actions.appendChild(approveBtn);
      actions.appendChild(rejectBtn);
      card.appendChild(actions);

      els.approvalsList.appendChild(card);
    }
  }

  function renderHypotheses(items) {
    clearNode(els.hypList);
    els.hypCount.textContent = String(items.length);
    if (!items.length) {
      els.hypList.appendChild(makeEl("p", "muted", "No white-box hypotheses recorded yet."));
      return;
    }
    for (const hyp of items) {
      const card = makeEl("div", "item-card");
      const head = makeEl("div", "item-card-head");
      head.appendChild(makeEl("strong", "", hyp.module || "module"));
      head.appendChild(makeEl("span", "pill " + statusClass(hyp.status), hyp.status));
      card.appendChild(head);
      card.appendChild(makeEl("div", "", hyp.statement));
      card.appendChild(makeEl("div", "muted", "Source: " + hyp.source_execution_id + " · Confidence: " + fmtNum(hyp.confidence)));
      els.hypList.appendChild(card);
    }
  }

  function renderGoals(goals) {
    clearNode(els.goalsList);
    els.goalsCount.textContent = String(goals.length);
    if (!goals.length) {
      els.goalsList.appendChild(makeEl("p", "muted", "No read-only watch goals configured."));
      return;
    }
    for (const g of goals) {
      const card = makeEl("div", "item-card");
      const head = makeEl("div", "item-card-head");
      head.appendChild(makeEl("strong", "", g.name));
      head.appendChild(makeEl("span", "pill " + statusClass(g.status), g.status));
      card.appendChild(head);
      const cp = g.checkpoint || {};
      card.appendChild(
        makeEl(
          "div",
          "muted",
          "Project: " + g.project_id +
            " · Last Seen: " + (cp.last_seen_execution_id || "none") +
            " · Callback Host: " + (g.callback_host || "none")
        )
      );
      els.goalsList.appendChild(card);
    }
  }

  async function refreshOverview() {
    const gen = sessionGen;
    try {
      setBanner("Fetching read-only console overview...", "info");
      const data = await apiGet("/api/v1/console/overview");
      if (gen !== sessionGen) return;
      renderServiceMeta(data.service);
      renderExecutions(data.executions || []);
      renderApprovals(data.pending_approvals || []);
      renderHypotheses(data.recent_hypotheses || []);
      renderGoals(data.watch_goals || []);
      setBanner("Connected (read-only). Token stays in JS memory only.", "ok");
    } catch (err) {
      if (gen !== sessionGen) return;
      setBanner("Could not load overview: " + err.message, "error");
    }
  }

  function clearAndLock() {
    sessionGen += 1;
    mcpToken = "";
    pendingDecision = null;
    els.tokenInput.value = "";
    els.approvalTokenInput.value = "";
    renderServiceMeta(null);
    renderExecutions([]);
    renderApprovals([]);
    renderHypotheses([]);
    renderGoals([]);
    clearNode(els.detail);
    els.detail.appendChild(makeEl("p", "muted", "Session locked. Token cleared from memory."));
    els.factBadge.className = "pill";
    els.factBadge.textContent = "Locked";
    setBanner("Token cleared from memory.", "info");
  }

  els.connectBtn.addEventListener("click", () => {
    const entered = els.tokenInput.value.trim();
    if (entered) {
      mcpToken = entered;
      els.tokenInput.value = "";
    }
    refreshOverview();
  });

  els.lockBtn.addEventListener("click", clearAndLock);

  els.cancelDecisionBtn.addEventListener("click", () => {
    pendingDecision = null;
    els.approvalTokenInput.value = "";
    els.dialog.close();
  });

  els.form.addEventListener("submit", async (evt) => {
    evt.preventDefault();
    if (!pendingDecision) return;
    const gen = sessionGen;
    const { ticketId, approved } = pendingDecision;
    let approvalToken = els.approvalTokenInput.value.trim();
    els.approvalTokenInput.value = "";
    els.dialog.close();
    pendingDecision = null;
    if (!approvalToken) {
      setBanner("APPROVAL_API_TOKEN is required to submit a decision.", "error");
      return;
    }
    try {
      const resp = await fetch("/api/v1/approvals/" + encodeURIComponent(ticketId) + "/decide", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: "Bearer " + approvalToken,
        },
        credentials: "omit",
        body: JSON.stringify({ approved }),
      });
      if (!resp.ok) {
        let detail = "HTTP " + resp.status;
        try {
          const body = await resp.json();
          if (body && body.detail) detail = String(body.detail);
        } catch (_err) {
          // ignore
        }
        throw new Error(detail);
      }
      if (gen !== sessionGen) return;
      setBanner("Ticket " + ticketId + (approved ? " approved." : " rejected."), "ok");
      await refreshOverview();
    } catch (err) {
      if (gen !== sessionGen) return;
      setBanner("Approval decision failed: " + err.message, "error");
    } finally {
      approvalToken = "";
    }
  });
})();
