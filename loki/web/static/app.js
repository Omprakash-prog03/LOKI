/* ============================================================================
   LOKI interface — vanilla JS, no build step, no third party runtime.
   Everything rendered here comes from the live LOKI API: no mock data, no
   scripted progress.
   ========================================================================== */
(() => {
  "use strict";

  const state = {
    status: null,
    startup: null,
    booted: false,
    view: "chat",
    conversations: [],
    conversationId: null,
    messages: [],
    streaming: false,
    ws: null,
    wsRetry: 0,
    pollTimer: null,
    bootTimer: null,
    approvals: [],
    diagnostics: null,
    memoryQuery: "",
    autoEnterTimer: null,
  };

  const $ = (id) => document.getElementById(id);
  const VIEW_TITLES = {
    chat: "CHAT",
    ai: "AI SYSTEM",
    memory: "MEMORY",
    diagnostics: "DIAGNOSTICS",
    activity: "ACTIVITY",
  };

  /* ------------------------------------------------------------------ utils */
  const escapeHtml = (value) =>
    String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");

  const fmtBytes = (bytes) => {
    if (bytes === null || bytes === undefined) return "—";
    const n = Number(bytes);
    if (!isFinite(n) || n <= 0) return n === 0 ? "0 B" : "—";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let value = n;
    let i = 0;
    while (value >= 1024 && i < units.length - 1) {
      value /= 1024;
      i += 1;
    }
    return `${value.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
  };

  const fmtGb = (bytes) => (bytes ? `${(Number(bytes) / 1024 ** 3).toFixed(1)} GB` : "—");
  const fmtMs = (ms) => (ms === null || ms === undefined ? "—" : ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(1)} s`);

  const statusClass = (status) => {
    switch (String(status || "").toUpperCase()) {
      case "OPERATIONAL": return "ok";
      case "DEGRADED": case "INITIALIZING": case "WARN": return "warn";
      case "OFFLINE": case "FAILED": return "bad";
      default: return "";
    }
  };

  function timeAgo(iso) {
    if (!iso) return "—";
    const then = new Date(iso).getTime();
    if (!isFinite(then)) return String(iso);
    const diff = Math.max(0, Date.now() - then) / 1000;
    if (diff < 60) return `${Math.round(diff)}s ago`;
    if (diff < 3600) return `${Math.round(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.round(diff / 3600)}h ago`;
    return `${Math.round(diff / 86400)}d ago`;
  }

  /* --------------------------------------------------------------------- api */
  async function api(path, options = {}) {
    const { method = "GET", body = null, timeout = 120000 } = options;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
    try {
      const response = await fetch(path, {
        method,
        headers: body ? { "Content-Type": "application/json" } : undefined,
        body: body ? JSON.stringify(body) : undefined,
        signal: controller.signal,
      });
      const text = await response.text();
      let data = {};
      if (text) {
        try {
          data = JSON.parse(text);
        } catch (err) {
          data = { raw: text };
        }
      }
      if (!response.ok) {
        const error = new Error(data.error || data.message || `HTTP ${response.status}`);
        error.payload = data;
        error.status = response.status;
        throw error;
      }
      return data;
    } catch (err) {
      if (err.name === "AbortError") throw new Error("The request timed out");
      throw err;
    } finally {
      clearTimeout(timer);
    }
  }

  /* ------------------------------------------------------------------ toasts */
  function toast(kind, title, body = "", ttl = 5200) {
    const node = document.createElement("div");
    node.className = `toast ${kind || "info"}`;
    node.innerHTML = `<strong>${escapeHtml(title)}</strong>${body ? `<span>${escapeHtml(body)}</span>` : ""}`;
    $("toasts").appendChild(node);
    setTimeout(() => {
      node.style.opacity = "0";
      node.style.transform = "translateY(6px)";
      node.style.transition = "all 0.25s ease";
      setTimeout(() => node.remove(), 300);
    }, ttl);
  }

  /* ------------------------------------------------------------------- boot */
  function openBoot() {
    $("boot").classList.remove("hidden");
    $("shell").classList.add("hidden");
    state.booted = false;
  }

  function setBootMeta(status) {
    const app = (status && status.app) || {};
    const hw = (status && (status.hardware_summary || {})) || {};
    $("boot-version").textContent = app.version ? `v${app.version}` : "—";
    $("boot-os").textContent = hw.os || app.platform || "detecting";
    const tier = hw.tier || "";
    const ram = hw.ram_available && hw.ram ? `${hw.ram_available} free / ${hw.ram}` : hw.ram || "";
    $("boot-tier").textContent = [tier, ram].filter(Boolean).join(" · ") || "—";
    $("brand-version").textContent = app.version ? `v${app.version}` : "v2";
  }

  function renderSteps(steps) {
    const list = $("boot-steps");
    if (!Array.isArray(steps) || steps.length === 0) {
      list.innerHTML = `<li class="step pending"><span class="marker">·</span><span class="label">Waiting for the startup sequence…</span></li>`;
      return;
    }
    list.innerHTML = steps
      .map((step) => {
        const status = step.status || "pending";
        const marker =
          status === "done" ? "✓" : status === "failed" ? "!" : status === "skipped" ? "–" : status === "running" ? "◌" : "·";
        const detail = step.detail ? `<div class="detail">${escapeHtml(step.detail)}</div>` : "";
        const time = step.duration_ms !== null && step.duration_ms !== undefined ? fmtMs(step.duration_ms) : "";
        return `<li class="step ${status}">
            <span class="marker">${marker}</span>
            <span class="label">${escapeHtml(step.label)}</span>
            <span class="time">${escapeHtml(time)}</span>
            ${detail}
          </li>`;
      })
      .join("");
  }

  function setProgress(progress) {
    const pct = Math.max(0, Math.min(100, Math.round((Number(progress) || 0) * 100)));
    $("boot-fill").style.width = `${pct}%`;
    $("boot-percent").textContent = `${pct}%`;
  }

  function setBootStatus(text) {
    $("boot-status").textContent = text;
  }

  function renderBootReport(report) {
    const node = $("boot-report");
    if (!report) {
      node.classList.add("hidden");
      node.innerHTML = "";
      return;
    }
    node.classList.remove("hidden");
    node.innerHTML = `<pre>${escapeHtml(report.text || `SYSTEM STATUS: ${report.system_status}`)}</pre>`;
  }

  function renderBootGuidance(guidance) {
    const node = $("boot-guidance");
    if (!Array.isArray(guidance) || guidance.length === 0) {
      node.classList.add("hidden");
      node.innerHTML = "";
      return;
    }
    node.classList.remove("hidden");
    node.innerHTML =
      `<div class="progress-label" style="margin:14px 0 8px">SETUP OPTIONS</div>` +
      guidance
        .map(
          (item) => `<div class="guidance-card">
            <h4>${escapeHtml(item.title)}</h4>
            <p>${escapeHtml(item.detail || "")}</p>
            <code>${escapeHtml(item.action || "")}</code>
          </div>`
        )
        .join("");
  }

  function showBootActions(show) {
    $("boot-actions").classList.toggle("hidden", !show);
  }

  async function bootstrapInterface() {
    try {
      const status = await api("/api/status");
      applyStatus(status);
      openBoot();
      setBootMeta(status);
      if (status.initializing) {
        setBootStatus("Initialising LOKI — discovering hardware, providers and models…");
        renderSteps(status.startup && status.startup.steps);
        setProgress(status.startup ? status.startup.progress : 0);
        showBootActions(false);
        startBootPolling();
        return;
      }
      finaliseBootScreen(status);
    } catch (err) {
      openBoot();
      setBootStatus(`Cannot reach the LOKI core: ${err.message}`);
      showBootActions(false);
    }
  }

  function startBootPolling() {
    if (state.bootTimer) return;
    state.bootTimer = setInterval(async () => {
      try {
        const status = await api("/api/status", { timeout: 15000 });
        applyStatus(status);
        setBootMeta(status);
        if (status.initializing) {
          renderSteps(status.startup && status.startup.steps);
          setProgress(status.startup ? status.startup.progress : 0);
          const runningStep = (status.startup.steps || []).find((s) => s.status === "running");
          if (runningStep) setBootStatus(`${runningStep.label}${runningStep.detail ? ` — ${runningStep.detail}` : ""}`);
          return;
        }
        clearInterval(state.bootTimer);
        state.bootTimer = null;
        finaliseBootScreen(status);
      } catch (err) {
        setBootStatus(`Waiting for the LOKI core: ${err.message}`);
      }
    }, 1200);
  }

  function finaliseBootScreen(status) {
    const startup = (status && status.startup) || {};
    const report = startup.report;
    const initialization = startup.initialization;
    renderSteps(startup.steps || []);
    setProgress(typeof startup.progress === "number" ? startup.progress : report ? 1 : 0);

    if (report) {
      renderBootReport(report);
      renderBootGuidance(initialization && initialization.guidance);
      setBootStatus(buildSummary(status));
      showBootActions(true);
      const modelReady = report.model_ready;
      const completed = (status.app || {}).first_run_completed;
      if (!state.booted && (modelReady || completed)) {
        window.clearTimeout(state.autoEnterTimer);
        state.autoEnterTimer = window.setTimeout(() => {
          if (!state.booted && state.view !== "ai") finishBoot();
        }, 1600);
      }
    } else {
      renderBootReport(null);
      renderBootGuidance(initialization && initialization.guidance);
      setBootStatus("Startup has not completed yet. Use “Re-run initialization” to run the sequence.");
      showBootActions(true);
    }
    renderShellStatus(status);
  }

  function buildSummary(status) {
    const runtime = (status && status.runtime) || {};
    const active = runtime.active;
    const report = (status && status.startup && status.startup.report) || {};
    if (active) {
      return `Active model: ${active.model}\nProvider: ${active.provider} · ${active.endpoint}\nSystem status: ${report.system_status || status.system_status}`;
    }
    const reason = (state.status && state.status.startup && state.status.startup.initialization && state.status.startup.initialization.reason) || "";
    return `No AI model is active.\n${reason}\nSystem status: ${report.system_status || status.system_status || "DEGRADED"}\n\nLOKI is running and can still search memory, run diagnostics and use tools.`;
  }

  async function runStartupSequence() {
    openBoot();
    showBootActions(false);
    setBootStatus("Re-running the full initialization sequence…");
    try {
      const result = await api("/api/startup/run", {
        method: "POST",
        body: { first_run: true, deep: true, live_inference: true },
        timeout: 600000,
      });
      const status = await api("/api/status");
      applyStatus(status);
      finaliseBootScreen(status);
      toast(
        result.result && result.result.model_ready ? "success" : "warning",
        result.result && result.result.model_ready ? "Initialization complete" : "Initialization finished without a model",
        result.result ? result.result.diagnostics.system_status : ""
      );
    } catch (err) {
      setBootStatus(`Initialization failed: ${err.message}`);
      showBootActions(true);
      toast("error", "Initialization failed", err.message);
    }
  }

  function finishBoot() {
    window.clearTimeout(state.autoEnterTimer);
    $("boot").classList.add("hidden");
    $("shell").classList.remove("hidden");
    state.booted = true;
    if (state.status) {
      renderShellStatus(state.status);
      renderAll(state.status);
    }
    if (!state.pollTimer) {
      state.pollTimer = setInterval(refreshStatus, 5000);
    }
    if (state.view === "chat") loadConversations();
  }

  /* ----------------------------------------------------------------- status */
  function applyStatus(status) {
    state.status = status;
    if (status && status.startup && Array.isArray(status.startup.steps)) state.startup = status.startup;
  }

  function renderShellStatus(status) {
    if (!status) return;
    const report = (status.startup && status.startup.report) || (state.diagnostics && state.diagnostics.report) || null;
    let systemStatus = status.system_status || (report && report.system_status) || "INITIALIZING";
    const runtime = status.runtime || {};
    const active = runtime.active;
    const cls = statusClass(systemStatus);
    $("chip-status").textContent = systemStatus;
    $("chip-status").className = `chip ${cls}`;
    const pill = $("side-status");
    pill.className = `status-pill ${cls}`;
    pill.innerHTML = `<span class="dot"></span><span>${escapeHtml(systemStatus.toLowerCase())}</span>`;
    $("side-model").textContent = active ? `${active.model} · ${active.provider}` : "no active model";
    $("side-endpoint").textContent = active && active.endpoint ? active.endpoint : "—";
    const hw = status.hardware_summary || {};
    $("side-ram").textContent = hw.ram ? `${hw.ram_available || "?"} free / ${hw.ram}` : "—";
    const app = status.app || {};
    $("brand-version").textContent = app.version ? `v${app.version}` : "v2";
    if (app.operating_profile) $("profile-select").value = app.operating_profile;
    const unread = (status.notifications && status.notifications.unread) || 0;
    const badge = $("notif-badge");
    badge.textContent = unread;
    badge.classList.toggle("hidden", unread === 0);
    renderBanners(status);
  }

  function renderBanners(status) {
    const banners = $("banners");
    banners.innerHTML = "";
    const runtime = status.runtime || {};
    const active = runtime.active;
    const report = status.startup && status.startup.report;
    if (!active) {
      const init = status.startup && status.startup.initialization;
      const reason = (init && init.reason) || "No AI model has been initialised.";
      const banner = document.createElement("div");
      banner.className = "banner warn";
      banner.innerHTML = `<span><strong>No AI model active.</strong> ${escapeHtml(reason)}</span><span class="spacer"></span>`;
      const open = document.createElement("button");
      open.className = "btn tiny";
      open.textContent = "Open AI System";
      open.onclick = () => setView("ai");
      banner.appendChild(open);
      if (init && Array.isArray(init.guidance) && init.guidance.length) {
        const guide = document.createElement("button");
        guide.className = "btn tiny ghost";
        guide.textContent = "Setup options";
        guide.onclick = () => {
          setView("ai");
          toast("info", "Setup options", init.guidance.map((g) => `${g.title}: ${g.action}`).join(" • "), 12000);
        };
        banner.appendChild(guide);
      }
      banners.appendChild(banner);
    } else if (report && report.system_status === "DEGRADED") {
      const banner = document.createElement("div");
      banner.className = "banner warn";
      banner.innerHTML = `<span><strong>Degraded mode.</strong> ${escapeHtml((report.failures || []).join(", ") || "Some checks reported warnings.")}</span>`;
      banners.appendChild(banner);
    }
    if (state.approvals.length) {
      const banner = document.createElement("div");
      banner.className = "banner";
      banner.innerHTML = `<span><strong>${state.approvals.length} action(s) awaiting confirmation.</strong> Review them in AI System → Pending approvals.</span>`;
      const btn = document.createElement("button");
      btn.className = "btn tiny";
      btn.textContent = "Review";
      btn.onclick = () => setView("ai");
      banner.appendChild(btn);
      banners.appendChild(banner);
    }
  }

  async function refreshStatus() {
    try {
      const status = await api("/api/status", { timeout: 20000 });
      applyStatus(status);
      if (!state.booted) return;
      renderShellStatus(status);
      renderActive(status);
      renderResources(status);
      if (state.view === "ai") {
        renderProviders(status);
        renderModels(status);
      }
      if (state.view === "diagnostics") renderDiagnostics(status);
      await refreshApprovals();
    } catch (err) {
      /* transient network hiccup: keep the last known state */
    }
  }

  /* ------------------------------------------------------------------- views */
  function setView(view) {
    state.view = view;
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === view);
    });
    document.querySelectorAll(".view").forEach((node) => node.classList.add("hidden"));
    const target = $(`view-${view}`);
    if (target) target.classList.remove("hidden");
    $("crumbs").textContent = VIEW_TITLES[view] || view.toUpperCase();
    if (view === "chat") loadConversations();
    if (view === "ai") loadAiSystem();
    if (view === "memory") loadMemory();
    if (view === "diagnostics") loadDiagnostics();
    if (view === "activity") loadActivity();
  }

  function renderAll(status) {
    renderActive(status);
    renderProfiles(status);
    renderHardware(status);
    renderResources(status);
    renderProviders(status);
    renderModels(status);
    renderCloud(status);
    renderApprovals();
    renderNotifications(status);
    if (status.startup && status.startup.report) {
      state.diagnostics = { report: status.startup.report };
      renderDiagnostics(status);
    }
  }

  /* ------------------------------------------------------------------- chat */
  async function loadConversations() {
    try {
      const data = await api("/api/conversations?limit=60");
      state.conversations = data.conversations || [];
      const select = $("conversation-select");
      select.innerHTML =
        `<option value="">New conversation</option>` +
        state.conversations
          .map((conv) => `<option value="${escapeHtml(conv.id)}">${escapeHtml(conv.title || "Untitled")} · ${conv.message_count || 0}</option>`)
          .join("");
      if (state.conversationId) select.value = state.conversationId;
    } catch (err) {
      /* conversations are optional while initialising */
    }
  }

  async function selectConversation(conversationId) {
    state.conversationId = conversationId || null;
    if (!conversationId) {
      renderMessages([]);
      return;
    }
    try {
      const data = await api(`/api/conversations/${encodeURIComponent(conversationId)}?limit=500`);
      state.messages = (data.messages || []).map((msg) => ({
        role: msg.role,
        content: msg.content,
        meta: msg.metadata || {},
        at: msg.created_at,
      }));
      renderMessages(state.messages);
    } catch (err) {
      toast("error", "Could not load the conversation", err.message);
    }
  }

  function renderMessages(messages) {
    const box = $("messages");
    if (!messages || messages.length === 0) {
      const runtime = (state.status && state.status.runtime) || {};
      const ready = Boolean(runtime.ready);
      box.innerHTML = `<div class="empty-state">
        <div class="orb orb-md"><span class="orb-core"></span><span class="orb-ring"></span></div>
        <h2>${ready ? "LOKI is listening" : "LOKI is running without a model"}</h2>
        <p>${
          ready
            ? "Ask anything. Prompts are sent to the local model you selected — nothing leaves this machine."
            : "Chat needs an AI model. Memory, tools, diagnostics and REA still work — open AI System to finish the setup."
        }</p>
      </div>`;
      return;
    }
    box.innerHTML = messages
      .map((msg) => {
        if (msg.role === "system") return "";
        const isTool = msg.role === "tool";
        const cls = msg.role === "user" ? "user" : isTool ? "tool" : "assistant";
        const avatar = msg.role === "user" ? "YOU" : isTool ? "TL" : "LOKI";
        const metaBits = [];
        if (msg.meta && msg.meta.model) metaBits.push(msg.meta.model);
        if (msg.meta && msg.meta.provider) metaBits.push(msg.meta.provider);
        if (msg.meta && msg.meta.duration_ms) metaBits.push(fmtMs(msg.meta.duration_ms));
        if (msg.meta && msg.meta.degraded) metaBits.push("degraded");
        const meta = metaBits.length ? `<div class="meta">${escapeHtml(metaBits.join(" · "))}</div>` : "";
        return `<div class="msg ${cls}">
            <div class="avatar">${avatar}</div>
            <div><div class="bubble">${escapeHtml(msg.content)}</div>${meta}</div>
          </div>`;
      })
      .join("");
    box.scrollTop = box.scrollHeight;
  }

  function appendMessage(role, content, meta = null) {
    const box = $("messages");
    if (box.querySelector(".empty-state")) box.innerHTML = "";
    const wrapper = document.createElement("div");
    wrapper.className = `msg ${role}`;
    const avatar = role === "user" ? "YOU" : role === "tool" ? "TL" : "LOKI";
    wrapper.innerHTML = `<div class="avatar">${avatar}</div><div><div class="bubble"></div><div class="meta"></div></div>`;
    const bubble = wrapper.querySelector(".bubble");
    bubble.textContent = content;
    if (meta) wrapper.querySelector(".meta").textContent = meta;
    box.appendChild(wrapper);
    box.scrollTop = box.scrollHeight;
    return { wrapper, bubble, meta: wrapper.querySelector(".meta") };
  }

  async function sendMessage() {
    const input = $("composer-input");
    const message = input.value.trim();
    if (!message || state.streaming) return;
    if (!state.status || !(state.status.runtime || {}).ready) {
      toast("warning", "No active model", "Initialise a model in AI System; a degraded reply is still available.");
    }
    input.value = "";
    input.style.height = "auto";
    appendMessage("user", message);
    const target = appendMessage("assistant", "");
    target.bubble.classList.add("streaming");
    state.streaming = true;
    $("btn-send").disabled = true;
    let conversationId = state.conversationId;
    let received = "";

    const finalise = (text, meta) => {
      target.bubble.classList.remove("streaming");
      if (text) target.bubble.textContent = text;
      if (meta) target.meta.textContent = meta;
      state.streaming = false;
      $("btn-send").disabled = false;
    };

    try {
      const url = `/api/chat/stream?message=${encodeURIComponent(message)}${
        conversationId ? `&conversation_id=${encodeURIComponent(conversationId)}` : ""
      }`;
      const response = await fetch(url, { headers: { Accept: "text/event-stream" } });
      if (!response.ok || !response.body) {
        const payload = await response.json().catch(() => ({}));
        throw new Error(payload.error || `HTTP ${response.status}`);
      }
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let done = false;
      while (!done) {
        const chunk = await reader.read();
        if (chunk.done) break;
        buffer += decoder.decode(chunk.value, { stream: true });
        const parts = buffer.split("\n\n");
        buffer = parts.pop() || "";
        for (const part of parts) {
          const line = part.split("\n").find((l) => l.startsWith("data:"));
          if (!line) continue;
          const data = line.slice(5).trim();
          if (!data || data === "[DONE]") {
            done = true;
            continue;
          }
          let event;
          try {
            event = JSON.parse(data);
          } catch (err) {
            continue;
          }
          if (event.type === "delta" && event.text) {
            received += event.text;
            target.bubble.textContent = received;
            $("messages").scrollTop = $("messages").scrollHeight;
          } else if (event.type === "conversation" && event.conversation_id) {
            conversationId = event.conversation_id;
            state.conversationId = conversationId;
          } else if (event.type === "done") {
            const meta = event.message && event.message.metadata ? event.message.metadata : {};
            const bits = [meta.model, meta.provider, meta.degraded ? "degraded" : ""].filter(Boolean);
            finalise(received, bits.join(" · "));
            done = true;
          } else if (event.type === "error") {
            throw new Error(event.error || "stream error");
          }
        }
      }
      if (state.streaming) finalise(received, "");
      await loadConversations();
    } catch (err) {
      // Fall back to the blocking endpoint if streaming is unavailable.
      try {
        const data = await api("/api/chat", {
          method: "POST",
          body: { message, conversation_id: state.conversationId },
          timeout: 300000,
        });
        state.conversationId = data.conversation_id || state.conversationId;
        const meta = data.message && data.message.metadata ? data.message.metadata : {};
        const bits = [meta.model, meta.provider, data.degraded ? "degraded" : ""].filter(Boolean);
        finalise(data.reply || "", bits.join(" · "));
        await loadConversations();
      } catch (fallbackErr) {
        finalise(`Error: ${fallbackErr.message}`, "failed");
        toast("error", "Message failed", fallbackErr.message);
      }
    } finally {
      state.streaming = false;
      $("btn-send").disabled = false;
      if (conversationId) {
        const select = $("conversation-select");
        if (select) select.value = conversationId;
      }
      refreshStatus();
    }
  }

  /* --------------------------------------------------------------- AI SYSTEM */
  async function loadAiSystem() {
    try {
      const [status, selection, approvals] = await Promise.all([
        api("/api/status"),
        api("/api/models/selection").catch(() => null),
        api("/api/approvals").catch(() => ({ pending: [] })),
      ]);
      applyStatus(status);
      state.approvals = approvals.pending || [];
      renderActive(status);
      renderProfiles(status);
      renderHardware(status);
      renderResources(status);
      renderProviders(status);
      renderModels(status, selection);
      renderCloud(status);
      renderApprovals();
    } catch (err) {
      toast("error", "AI System unavailable", err.message);
    }
  }

  function renderActive(status) {
    const runtime = status.runtime || {};
    const active = runtime.active;
    const body = $("active-body");
    const chip = $("active-state");
    if (!active) {
      chip.textContent = "NO MODEL";
      chip.className = "chip tiny warn";
      const init = status.startup && status.startup.initialization;
      body.innerHTML = `<p class="dim">No model is loaded.</p>${
        init ? `<p class="hint">Last attempt: ${escapeHtml(init.reason || "unknown")}</p>` : ""
      }<button class="btn tiny" onclick="window.LOKI.openAI()">Choose a model</button>`;
      return;
    }
    const caps = active.capabilities || {};
    const tags = [
      caps.supports_tools ? '<span class="tag ok">tools</span>' : "",
      caps.supports_vision ? '<span class="tag ok">vision</span>' : "",
      caps.supports_embeddings ? '<span class="tag ok">embeddings</span>' : "",
      caps.supports_streaming ? '<span class="tag info">streaming</span>' : "",
      caps.is_cloud ? '<span class="tag warn">cloud</span>' : '<span class="tag ok">local</span>',
    ].join("");
    chip.textContent = "ACTIVE";
    chip.className = "chip tiny ok";
    const pressure = runtime.resources ? runtime.resources.pressure : "unknown";
    body.innerHTML = `
      <div class="row-between" style="display:flex;justify-content:space-between;gap:12px;align-items:flex-start">
        <div>
          <div style="font-size:16px;font-weight:600">${escapeHtml(active.model)}</div>
          <div class="provider-detail">${escapeHtml(active.provider)} · ${escapeHtml(active.endpoint || "")}</div>
        </div>
        <div>${tags}</div>
      </div>
      <dl class="kv" style="margin-top:12px">
        <dt>since</dt><dd>${escapeHtml(timeAgo(active.started_at))}</dd>
        <dt>test latency</dt><dd>${escapeHtml(fmtMs(active.inference_latency_ms))}</dd>
        <dt>requests in flight</dt><dd>${runtime.in_use || 0}</dd>
        <dt>memory pressure</dt><dd>${escapeHtml(pressure)}</dd>
      </dl>
      <div class="row" style="margin-top:12px">
        <button class="btn tiny" onclick="window.LOKI.unloadModel()">Unload</button>
        <button class="btn tiny" onclick="window.LOKI.refreshDiscovery()">Refresh discovery</button>
      </div>`;
  }

  function renderProfiles(status) {
    const current = (status.app && status.app.operating_profile) || "balanced";
    const profiles = [
      ["lightweight", "Lightweight", "Small, fast models for low-resource machines."],
      ["balanced", "Balanced", "Everyday assistant use with headroom."],
      ["performance", "Performance", "Largest model that fits comfortably."],
    ];
    $("profile-cards").innerHTML = `<div class="profile-grid">${profiles
      .map(
        ([key, label, description]) => `<div class="profile-option ${key === current ? "active" : ""}" data-profile="${key}">
          <strong>${label}</strong>
          <span>${description}</span>
          ${key === current ? '<div class="pick">SELECTED</div>' : ""}
        </div>`
      )
      .join("")}</div>`;
    $("profile-cards").querySelectorAll(".profile-option").forEach((node) => {
      node.onclick = () => setProfile(node.dataset.profile);
    });
  }

  async function setProfile(profile) {
    try {
      await api("/api/settings", { method: "POST", body: { operating_profile: profile } });
      toast("success", "Profile updated", `Operating profile: ${profile}`);
      await refreshStatus();
      loadAiSystem();
    } catch (err) {
      toast("error", "Could not change the profile", err.message);
    }
  }

  function renderHardware(status) {
    const hw = status.hardware || {};
    if (!hw.cpu) {
      $("hardware-body").innerHTML = `<p class="dim">Hardware profile unavailable.</p>`;
      return;
    }
    const gpus = (hw.gpus || []).map((gpu) => `${gpu.name}${gpu.vram_total_gb ? ` · ${gpu.vram_total_gb} GB` : ""}`);
    $("hardware-body").innerHTML = `<dl class="kv">
      <dt>system</dt><dd>${escapeHtml(hw.os_name || "—")} · ${escapeHtml(hw.arch || "")}</dd>
      <dt>cpu</dt><dd>${escapeHtml(hw.cpu ? hw.cpu.model : "—")} · ${hw.cpu ? hw.cpu.threads : "?"} threads</dd>
      <dt>memory</dt><dd>${fmtGb(hw.memory ? hw.memory.total_bytes : 0)} · ${fmtGb(hw.memory ? hw.memory.available_bytes : 0)} free</dd>
      <dt>gpu</dt><dd>${gpus.length ? escapeHtml(gpus.join(" | ")) : "none detected"}</dd>
      <dt>acceleration</dt><dd>${escapeHtml((hw.acceleration || []).join(", "))}</dd>
      <dt>inference budget</dt><dd>${escapeHtml(fmtGb(hw.memory ? hw.memory.inference_budget_bytes : 0))}</dd>
      <dt>tier</dt><dd>${escapeHtml(hw.tier || "—")}</dd>
    </dl>`;
  }

  function renderResources(status) {
    const runtime = status.runtime || {};
    const resources = runtime.resources || {};
    const hw = status.hardware || {};
    const total = hw.memory ? hw.memory.total_bytes : 0;
    const available = resources.ram_available_bytes || (hw.memory ? hw.memory.available_bytes : 0);
    const usedPct = total ? Math.max(0, Math.min(100, ((total - available) / total) * 100)) : 0;
    const pressure = resources.pressure || "unknown";
    const chip = $("pressure");
    if (chip) {
      chip.textContent = pressure.toUpperCase();
      chip.className = `chip tiny ${pressure === "low" ? "ok" : pressure === "critical" ? "bad" : "warn"}`;
    }
    $("resources-body").innerHTML = `
      <div class="row-between" style="display:flex;justify-content:space-between">
        <span class="dim">System memory in use</span><span class="mono">${usedPct.toFixed(0)}%</span>
      </div>
      <div class="meter"><span style="width:${usedPct}%"></span></div>
      <dl class="kv" style="margin-top:10px">
        <dt>available</dt><dd>${escapeHtml(resources.ram_available_human || fmtGb(available))}</dd>
        <dt>total</dt><dd>${escapeHtml(resources.ram_total_human || fmtGb(total))}</dd>
        <dt>free vram</dt><dd>${escapeHtml(resources.vram_human || "—")}</dd>
        <dt>runtime rss</dt><dd>${escapeHtml(resources.process_rss_bytes ? fmtBytes(resources.process_rss_bytes) : "—")}</dd>
      </dl>
      <div class="hint">RAM available includes model headroom; LOKI refuses loads that would exhaust memory.</div>`;
  }

  function renderProviders(status) {
    const data = (status.discovery && status.discovery.providers) || [];
    const body = $("providers-body");
    if (!data.length) {
      body.innerHTML = `<p class="dim">No providers discovered yet. Use “Refresh discovery”.</p>`;
      return;
    }
    body.innerHTML = data
      .map((provider) => {
        const disabled = !!(provider.metadata && provider.metadata.disabled);
        const state = disabled ? "warn" : provider.reachable ? "ok" : provider.installed ? "warn" : "bad";
        const stateLabel = disabled
          ? "DISABLED"
          : provider.reachable
          ? "RUNNING"
          : provider.installed
          ? "STOPPED"
          : "MISSING";
        const caps = provider.capabilities || {};
        const canStart = caps.can_start_runtime;
        const managed = provider.managed_by_loki;
        const canStop = caps.can_stop_runtime && managed;
        const version = provider.version ? `v${provider.version}` : "";
        const hint = provider.metadata && provider.metadata.hint ? provider.metadata.hint : provider.error || "";
        return `<div class="provider-row">
          <div>
            <div class="provider-name">${escapeHtml(provider.display_name)}
              <span class="tag ${state}">${stateLabel}</span>
              ${managed ? '<span class="tag info">managed</span>' : ""}
            </div>
            <div class="provider-detail">${escapeHtml(provider.endpoint || "")} ${version ? `· ${escapeHtml(version)}` : ""}</div>
          </div>
          <div class="mono">${provider.model_count || 0} model(s)</div>
          <div class="provider-detail">${escapeHtml(hint || (provider.executable ? provider.executable : "no executable found"))}</div>
          <div class="provider-actions">
            ${canStart && !provider.reachable ? `<button class="btn tiny" onclick="window.LOKI.startProvider('${escapeHtml(provider.provider)}')">Start</button>` : ""}
            ${canStop ? `<button class="btn tiny danger-ghost" onclick="window.LOKI.stopProvider('${escapeHtml(provider.provider)}')">Stop</button>` : ""}
            <button class="btn tiny ghost" onclick="window.LOKI.discoverProvider('${escapeHtml(provider.provider)}')">Probe</button>
            <button class="btn tiny ${disabled ? "" : "danger-ghost"}" onclick="window.LOKI.setProviderEnabled('${escapeHtml(provider.provider)}', ${disabled ? "true" : "false"})">${disabled ? "Enable" : "Disable"}</button>
          </div>
        </div>`;
      })
      .join("");
  }

  function renderModels(status, selection) {
    const models = (status.models && status.models.items) || [];
    $("model-count").textContent = `${models.length}`;
    const body = $("models-body");
    if (!models.length) {
      body.innerHTML = `<p class="dim" style="padding:14px">No models discovered. Install a model in a local engine (for example <span class="mono">ollama pull llama3.2:3b</span>), then refresh.</p>`;
      return;
    }
    const profile = (status.app && status.app.operating_profile) || "balanced";
    const scored = new Map();
    if (selection && selection.preview && selection.preview[profile]) {
      (selection.preview[profile].top || []).forEach((candidate) => scored.set(candidate.key, candidate));
    }
    const rows = models
      .slice()
      .sort((a, b) => (b.loaded ? 1 : 0) - (a.loaded ? 1 : 0) || (b.parameter_count || 0) - (a.parameter_count || 0))
      .map((model) => {
        const candidate = scored.get(model.key);
        const compat = (model.metadata && model.metadata.compatibility) || {};
        const stateTag = model.loaded
          ? '<span class="tag ok">loaded</span>'
          : model.state === "incompatible"
          ? '<span class="tag bad">too large</span>'
          : model.state === "api"
          ? '<span class="tag info">cloud</span>'
          : model.available
          ? '<span class="tag">installed</span>'
          : '<span class="tag warn">unavailable</span>';
        const caps = [
          model.tools ? '<span class="tag ok">tools</span>' : "",
          model.vision ? '<span class="tag ok">vision</span>' : "",
          model.embeddings ? '<span class="tag">embed</span>' : "",
        ].join("");
        const mem = model.memory_required_bytes ? fmtGb(model.memory_required_bytes) : "—";
        const ctx = model.context_window ? `${Math.round(model.context_window / 1024)}k ctx` : "";
        const score = candidate ? `<span class="mono">${(candidate.score * 100).toFixed(0)}</span>` : "—";
        return `<tr>
          <td>
            <div>${escapeHtml(model.name)} ${stateTag}</div>
            <div class="provider-detail">${escapeHtml(model.provider)} · ${escapeHtml(model.parameter_size || "size n/a")} ${escapeHtml(model.quantization || "")} ${escapeHtml(ctx)}</div>
            <div>${caps}</div>
          </td>
          <td class="mono">${escapeHtml(mem)}</td>
          <td class="mono">${score}</td>
          <td class="provider-detail">${escapeHtml(compat.reason || model.state)}</td>
          <td class="actions">
            ${
              model.loaded
                ? `<button class="btn tiny danger-ghost" onclick="window.LOKI.unloadModel()">Unload</button>`
                : `<button class="btn tiny" onclick="window.LOKI.selectModel('${escapeHtml(model.key).replace(/'/g, "\\'")}')">Use</button>`
            }
          </td>
        </tr>`;
      })
      .join("");
    body.innerHTML = `<table class="data">
      <thead><tr><th>Model</th><th>Memory</th><th>Score</th><th>Compatibility</th><th></th></tr></thead>
      <tbody>${rows}</tbody>
    </table>`;
  }

  function renderCloud(status) {
    const enabled = Boolean(status.settings && status.settings.cloud_enabled);
    $("cloud-body").innerHTML = `
      <p class="hint" style="margin-bottom:10px">Cloud endpoints stay blocked until you grant permission. LOKI never switches to a remote model on its own.</p>
      <label class="row" style="gap:10px;cursor:pointer">
        <input type="checkbox" id="cloud-toggle" ${enabled ? "checked" : ""} />
        <span>${enabled ? "Cloud inference permitted" : "Local inference only"}</span>
      </label>
      <div class="hint" style="margin-top:8px">Changing this updates Guardian policy immediately.</div>`;
    const toggle = $("cloud-toggle");
    if (toggle) {
      toggle.onchange = async () => {
        try {
          await api("/api/cloud/consent", { method: "POST", body: { allowed: toggle.checked } });
          toast("success", "Cloud permission updated", toggle.checked ? "Remote endpoints are allowed" : "Remote endpoints are blocked");
          refreshStatus();
          loadAiSystem();
        } catch (err) {
          toast("error", "Could not update cloud permission", err.message);
        }
      };
    }
  }

  function renderApprovals() {
    const body = $("approvals-body");
    if (!state.approvals.length) {
      body.innerHTML = `<p class="dim">No pending approvals.</p>`;
      return;
    }
    body.innerHTML = state.approvals
      .map(
        (approval) => `<div class="list-item">
          <div class="row-between">
            <strong>${escapeHtml(approval.action)}</strong>
            <span class="time">${escapeHtml(timeAgo(approval.created_at))}</span>
          </div>
          <p>${escapeHtml(JSON.stringify(approval.details && approval.details.arguments ? approval.details.arguments : {}))}</p>
          <div class="row" style="margin-top:8px">
            <button class="btn tiny primary" onclick="window.LOKI.decideApproval('${escapeHtml(approval.id)}', true)">Approve</button>
            <button class="btn tiny danger-ghost" onclick="window.LOKI.decideApproval('${escapeHtml(approval.id)}', false)">Deny</button>
          </div>
        </div>`
      )
      .join("");
  }

  async function refreshApprovals() {
    try {
      const data = await api("/api/approvals");
      const pending = data.pending || [];
      const changed = pending.length !== state.approvals.length;
      state.approvals = pending;
      if (changed) {
        renderApprovals();
        if (state.status) renderBanners(state.status);
      }
    } catch (err) {
      /* ignore */
    }
  }

  /* ----------------------------------------------------------------- memory */
  async function loadMemory(query) {
    const term = query !== undefined ? query : state.memoryQuery;
    state.memoryQuery = term;
    try {
      const data = await api(`/api/memory?limit=40${term ? `&query=${encodeURIComponent(term)}` : ""}`);
      $("memory-count").textContent = `${(data.stats && data.stats.items) || 0} items`;
      const items = data.items || [];
      $("memory-list").innerHTML = items.length
        ? items
            .map(
              (item) => `<div class="list-item">
                <div class="row-between">
                  <strong>${escapeHtml(item.kind)}</strong>
                  <span class="time">${escapeHtml(timeAgo(item.created_at))} · score ${Number(item.score || 0).toFixed(2)}</span>
                </div>
                <p>${escapeHtml(item.content)}</p>
                <div class="row" style="margin-top:6px">
                  <span class="tag">importance ${Number(item.importance || 0).toFixed(2)}</span>
                  ${item.tags && item.tags.length ? item.tags.map((t) => `<span class="tag">${escapeHtml(t)}</span>`).join("") : ""}
                  <button class="btn tiny danger-ghost" onclick="window.LOKI.deleteMemory('${escapeHtml(item.id)}')">Forget</button>
                </div>
              </div>`
            )
            .join("")
        : `<p class="dim">${term ? "No memories matched that search." : "Memory is empty — LOKI will store what you ask it to remember."}</p>`;
    } catch (err) {
      $("memory-list").innerHTML = `<p class="dim">${escapeHtml(err.message)}</p>`;
    }
  }

  /* ------------------------------------------------------------- diagnostics */
  async function loadDiagnostics() {
    try {
      const data = await api("/api/diagnostics");
      if (data.report) {
        state.diagnostics = data;
        renderDiagnostics(state.status);
      }
      if (state.status) renderLifecycle(state.status);
    } catch (err) {
      $("diagnostic-text").textContent = `Diagnostics unavailable: ${err.message}`;
    }
  }

  function renderDiagnostics(status) {
    const report = (state.diagnostics && state.diagnostics.report) || (status && status.startup && status.startup.report);
    if (!report) {
      $("diagnostic-text").textContent = "No diagnostic report yet.";
      return;
    }
    $("diagnostic-text").textContent = report.text || `SYSTEM STATUS: ${report.system_status}`;
    $("diagnostic-checks").innerHTML = (report.checks || [])
      .map(
        (check) => `<div class="check-row">
          <div>${escapeHtml(check.name)}</div>
          <div class="status ${escapeHtml(check.status)}">${escapeHtml(check.status)}</div>
          <div class="detail">${escapeHtml(check.detail || "")} ${check.duration_ms ? `· ${fmtMs(check.duration_ms)}` : ""}</div>
        </div>`
      )
      .join("");
    if (status) renderLifecycle(status);
  }

  function renderLifecycle(status) {
    const runtime = (status && status.runtime) || {};
    const lifecycle = runtime.lifecycle;
    if (!lifecycle) {
      $("lifecycle-body").innerHTML = `<p class="dim">No initialization attempted.</p>`;
      return;
    }
    const order = [
      "DISCOVERING", "DISCOVERED", "VALIDATING", "RUNTIME_STARTING", "RUNTIME_READY",
      "MODEL_LOADING", "MODEL_READY", "INFERENCE_TESTING", "ACTIVE",
    ];
    const seen = new Set((lifecycle.events || []).map((event) => event.state));
    $("lifecycle-body").innerHTML = `<div class="lifecycle">${order
      .map((stateName) => {
        const done = seen.has(stateName);
        const active = lifecycle.state === stateName;
        return `<span class="node ${active ? "active" : done ? "done" : ""}">${stateName}</span>`;
      })
      .join("")}</div>
      <div class="hint" style="margin-top:10px">Model: ${escapeHtml(lifecycle.model || "—")} · current state ${escapeHtml(lifecycle.state)}</div>
      <div class="list" style="margin-top:10px">${(lifecycle.events || [])
        .slice(-12)
        .map(
          (event) => `<div class="list-item">
            <div class="row-between"><strong>${escapeHtml(event.state)}</strong><span class="time">+${fmtMs(event.elapsed_ms)}</span></div>
            <p>${escapeHtml(event.detail || event.error || "")}</p>
          </div>`
        )
        .join("")}</div>`;
  }

  /* ---------------------------------------------------------------- activity */
  async function loadActivity() {
    try {
      const [notifications, audit, events, processes] = await Promise.all([
        api("/api/notifications?limit=30"),
        api("/api/audit?limit=40"),
        api("/api/events?limit=60"),
        api("/api/processes"),
      ]);
      renderNotifications({ notifications }, notifications.unread);
      $("audit-chain").textContent = audit.chain && audit.chain.ok ? `chain verified · ${audit.stats.entries}` : "chain broken";
      $("audit-chain").className = `chip tiny ${audit.chain && audit.chain.ok ? "ok" : "bad"}`;
      $("audit-body").innerHTML = (audit.entries || [])
        .map(
          (entry) => `<div class="list-item">
            <div class="row-between"><strong>${escapeHtml(entry.action)}</strong><span class="time">${escapeHtml(timeAgo(entry.at))}</span></div>
            <p>${escapeHtml(entry.actor)} → ${escapeHtml(entry.target || "—")} · ${escapeHtml(entry.outcome)}${
            entry.details && Object.keys(entry.details).length ? ` · ${escapeHtml(JSON.stringify(entry.details).slice(0, 220))}` : ""
          }</p>
          </div>`
        )
        .join("") || `<p class="dim">No audit entries yet.</p>`;
      $("events-body").innerHTML = (events.events || [])
        .slice()
        .reverse()
        .map(
          (event) => `<div class="list-item">
            <div class="row-between"><strong class="mono">${escapeHtml(event.topic)}</strong><span class="time">${escapeHtml(timeAgo(event.at))}</span></div>
            <p>${escapeHtml(JSON.stringify(event.payload).slice(0, 260))}</p>
          </div>`
        )
        .join("") || `<p class="dim">No events recorded yet.</p>`;
      $("processes-body").innerHTML = (processes.processes || [])
        .map(
          (proc) => `<div class="list-item">
            <div class="row-between"><strong>${escapeHtml(proc.display_name || proc.name)}</strong><span class="time">pid ${proc.pid}</span></div>
            <p class="mono">${escapeHtml((proc.command || []).join(" "))}</p>
            <p>${proc.alive ? "alive" : "exited"} · ${proc.healthy === null ? "unprobed" : proc.healthy ? "healthy" : "unhealthy"} · restarts ${proc.restarts}</p>
          </div>`
        )
        .join("") || `<p class="dim">LOKI has not started any runtime processes.</p>`;
    } catch (err) {
      toast("error", "Could not load activity", err.message);
    }
  }

  function renderNotifications(status, unread) {
    const items = (status && status.notifications && status.notifications.recent) || [];
    const body = $("notifications-body");
    if (!body) return;
    body.innerHTML = items.length
      ? items
          .map(
            (item) => `<div class="list-item">
              <div class="row-between"><strong>${escapeHtml(item.title)}</strong><span class="time">${escapeHtml(timeAgo(item.at))}</span></div>
              <p>${escapeHtml(item.body || "")}</p>
              <span class="tag ${item.level === "error" ? "bad" : item.level === "warning" ? "warn" : "ok"}">${escapeHtml(item.level)}</span>
            </div>`
          )
          .join("")
      : `<p class="dim">No notifications yet.</p>`;
    if (typeof unread === "number") {
      const badge = $("notif-badge");
      badge.textContent = unread;
      badge.classList.toggle("hidden", unread === 0);
    }
  }

  /* ------------------------------------------------------------------ actions */
  const actions = {
    async selectModel(key) {
      toast("info", "Initializing model", "Starting runtime, loading weights and testing inference…", 8000);
      try {
        const data = await api("/api/models/select", { method: "POST", body: { key }, timeout: 600000 });
        if (data.ok) {
          toast("success", "Model active", data.outcome ? `${data.outcome.model} via ${data.outcome.provider}` : "");
        } else {
          const attempts = (data.outcome && data.outcome.attempts) || [];
          const reason = attempts.length ? attempts[attempts.length - 1].error : data.outcome && data.outcome.reason;
          toast("error", "Could not activate this model", reason || "Unknown error");
        }
        await refreshStatus();
        loadAiSystem();
      } catch (err) {
        toast("error", "Model activation failed", err.message);
      }
    },
    async unloadModel() {
      try {
        const data = await api("/api/models/unload", { method: "POST", body: {} });
        toast(data.ok ? "success" : "warning", data.ok ? "Model unloaded" : "Model not unloaded", (data.result && data.result.reason) || "");
        await refreshStatus();
        loadAiSystem();
      } catch (err) {
        toast("error", "Unload failed", err.message);
      }
    },
    async startProvider(provider) {
      toast("info", `Starting ${provider}`, "Waiting for the service to become healthy…", 8000);
      try {
        await api(`/api/providers/${encodeURIComponent(provider)}/start`, { method: "POST", body: {}, timeout: 180000 });
        toast("success", `${provider} running`);
      } catch (err) {
        toast("error", `Could not start ${provider}`, err.message);
      }
      refreshStatus();
      loadAiSystem();
    },
    async stopProvider(provider) {
      try {
        await api(`/api/providers/${encodeURIComponent(provider)}/stop`, { method: "POST", body: {}, timeout: 60000 });
        toast("success", `${provider} stopped`);
      } catch (err) {
        toast("error", `Could not stop ${provider}`, err.message);
      }
      refreshStatus();
      loadAiSystem();
    },
    async setProviderEnabled(provider, enabled) {
      try {
        await api(`/api/providers/${encodeURIComponent(provider)}/enable`, {
          method: "POST",
          body: { enabled },
          timeout: 60000,
        });
        toast("success", `${provider} ${enabled ? "enabled" : "disabled"}`);
      } catch (err) {
        toast("error", `Could not ${enabled ? "enable" : "disable"} ${provider}`, err.message);
      }
      refreshStatus();
      loadAiSystem();
    },
    async discoverProvider(provider) {
      try {
        const data = await api(`/api/providers/${encodeURIComponent(provider)}/discover`, { method: "POST", body: {}, timeout: 60000 });
        const status = data.provider || {};
        toast(status.reachable ? "success" : "warning", `${status.display_name || provider} probed`, status.reachable ? `${status.model_count} model(s)` : status.error || "not reachable");
      } catch (err) {
        toast("error", "Probe failed", err.message);
      }
      refreshStatus();
    },
    async refreshDiscovery() {
      toast("info", "Refreshing discovery", "Probing every provider and model catalogue…", 6000);
      try {
        const data = await api("/api/discovery/refresh", { method: "POST", body: { deep: true }, timeout: 300000 });
        const summary = data.summary || {};
        toast("success", "Discovery complete", `${summary.models_total || 0} model(s) across ${summary.providers_total || 0} provider(s)`);
      } catch (err) {
        toast("error", "Discovery failed", err.message);
      }
      refreshStatus();
      loadAiSystem();
    },
    async decideApproval(id, approve) {
      try {
        await api(`/api/approvals/${encodeURIComponent(id)}/${approve ? "approve" : "deny"}`, {
          method: "POST",
          body: {},
        });
        toast("success", approve ? "Approved" : "Denied");
        await refreshApprovals();
        refreshStatus();
      } catch (err) {
        toast("error", "Approval failed", err.message);
      }
    },
    async deleteMemory(id) {
      try {
        await api(`/api/memory/${encodeURIComponent(id)}`, { method: "DELETE" });
        toast("success", "Memory forgotten");
        loadMemory();
      } catch (err) {
        toast("error", "Could not delete memory", err.message);
      }
    },
    openAI() {
      finishBoot();
      setView("ai");
    },
  };
  window.LOKI = actions;

  /* -------------------------------------------------------------------- init */
  function bindHandlers() {
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => setView(btn.dataset.view));
    });
    $("boot-continue").addEventListener("click", finishBoot);
    $("boot-settings").addEventListener("click", () => {
      finishBoot();
      setView("ai");
    });
    $("boot-retry").addEventListener("click", runStartupSequence);
    $("btn-refresh").addEventListener("click", () => {
      refreshStatus();
      if (state.view === "ai") loadAiSystem();
      if (state.view === "diagnostics") loadDiagnostics();
      if (state.view === "activity") loadActivity();
      toast("info", "Refreshed");
    });
    $("btn-refresh-discovery").addEventListener("click", actions.refreshDiscovery);
    $("btn-run-diagnostics").addEventListener("click", async () => {
      const btn = $("btn-run-diagnostics");
      btn.disabled = true;
      btn.textContent = "Running…";
      try {
        const data = await api("/api/diagnostics/run", {
          method: "POST",
          body: { live_inference: true },
          timeout: 180000,
        });
        state.diagnostics = data;
        renderDiagnostics(state.status);
        toast(data.report.system_status === "OPERATIONAL" ? "success" : "warning", `Diagnostics: ${data.report.system_status}`);
      } catch (err) {
        toast("error", "Diagnostics failed", err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = "Run with live inference";
      }
    });
    $("btn-mark-read").addEventListener("click", async () => {
      try {
        await api("/api/notifications/read", { method: "POST", body: { all: true } });
        const data = await api("/api/notifications?limit=30");
        renderNotifications({ notifications: data }, data.unread);
      } catch (err) {
        toast("error", "Could not update notifications", err.message);
      }
    });

    $("profile-select").addEventListener("change", (event) => setProfile(event.target.value));

    $("composer").addEventListener("submit", (event) => {
      event.preventDefault();
      sendMessage();
    });
    const input = $("composer-input");
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        sendMessage();
      }
    });
    input.addEventListener("input", () => {
      input.style.height = "auto";
      input.style.height = `${Math.min(180, input.scrollHeight)}px`;
    });

    $("conversation-select").addEventListener("change", (event) => selectConversation(event.target.value || null));
    $("btn-new-chat").addEventListener("click", () => {
      state.conversationId = null;
      $("conversation-select").value = "";
      state.messages = [];
      renderMessages([]);
      $("composer-input").focus();
    });
    $("btn-delete-chat").addEventListener("click", async () => {
      if (!state.conversationId) return;
      try {
        await api(`/api/conversations/${encodeURIComponent(state.conversationId)}`, { method: "DELETE" });
        state.conversationId = null;
        renderMessages([]);
        await loadConversations();
        toast("success", "Conversation deleted");
      } catch (err) {
        toast("error", "Could not delete the conversation", err.message);
      }
    });

    $("memory-search").addEventListener("submit", (event) => {
      event.preventDefault();
      loadMemory($("memory-query").value.trim());
    });
    $("memory-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = new FormData(event.target);
      try {
        await api("/api/memory", {
          method: "POST",
          body: {
            content: form.get("content"),
            kind: form.get("kind"),
            importance: Number(form.get("importance")),
          },
        });
        event.target.reset();
        $("importance-value").textContent = "0.60";
        toast("success", "Memory stored");
        loadMemory();
      } catch (err) {
        toast("error", "Could not store memory", err.message);
      }
    });
    $("memory-form")
      .querySelector('input[name="importance"]')
      .addEventListener("input", (event) => {
        $("importance-value").textContent = Number(event.target.value).toFixed(2);
      });

    $("endpoint-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = new FormData(event.target);
      const endpoint = String(form.get("endpoint") || "").trim();
      if (!endpoint) return;
      try {
        const data = await api("/api/providers/custom", {
          method: "POST",
          body: {
            label: form.get("label") || "Custom endpoint",
            endpoint,
            api_key: form.get("api_key") || undefined,
          },
        });
        toast(
          data.status && data.status.reachable ? "success" : "warning",
          "Endpoint saved",
          data.status && data.status.reachable ? `${(data.status.models || []).length} model(s) found` : "Endpoint not reachable yet"
        );
        event.target.reset();
        refreshStatus();
        loadAiSystem();
      } catch (err) {
        toast("error", "Could not add the endpoint", err.message);
      }
    });

    $("btn-shutdown").addEventListener("click", async () => {
      if (!window.confirm("Shut down LOKI? The interface will stop.")) return;
      try {
        await api("/api/app/shutdown", { method: "POST", body: {} });
        toast("info", "LOKI is shutting down", "You can close this window.");
      } catch (err) {
        toast("error", "Shutdown failed", err.message);
      }
    });
  }

  /* ---------------------------------------------------------------- websocket */
  function connectWebSocket() {
    const protocol = window.location.protocol === "https:" ? "wss" : "ws";
    const url = `${protocol}://${window.location.host}/ws`;
    try {
      const socket = new WebSocket(url);
      state.ws = socket;
      socket.onopen = () => {
        state.wsRetry = 0;
      };
      socket.onmessage = (event) => {
        let payload;
        try {
          payload = JSON.parse(event.data);
        } catch (err) {
          return;
        }
        handleSocketMessage(payload);
      };
      socket.onclose = () => {
        state.ws = null;
        state.wsRetry = Math.min(state.wsRetry + 1, 8);
        const delay = Math.min(8000, 700 * state.wsRetry);
        setTimeout(connectWebSocket, delay);
      };
      socket.onerror = () => {
        try {
          socket.close();
        } catch (err) {
          /* ignore */
        }
      };
    } catch (err) {
      setTimeout(connectWebSocket, 4000);
    }
  }

  function handleSocketMessage(payload) {
    const type = payload.type;
    if (type === "event") {
      const topic = payload.topic || "";
      const data = payload.payload || {};
      if (topic.startsWith("startup.") && !state.booted) {
        if (data.steps) {
          renderSteps(data.steps);
          setProgress(data.progress);
          const running = (data.steps || []).find((step) => step.status === "running");
          if (running) setBootStatus(`${running.label}${running.detail ? ` — ${running.detail}` : ""}`);
        }
        if (topic === "startup.complete") {
          refreshStatus();
          setTimeout(async () => {
            const status = await api("/api/status").catch(() => null);
            if (status && !status.initializing) finaliseBootScreen(status);
          }, 800);
        }
      }
      if (topic === "model.lifecycle" && !state.booted) {
        setBootStatus(`${data.state}: ${data.detail || ""}`);
      }
      if (topic === "runtime.ready") {
        toast("success", "Model ready", `${data.model} via ${data.provider}`);
      }
      if (topic === "runtime.failed") {
        toast("warning", "No model initialised", data.reason || "");
      }
      if (topic === "background.job_failed") {
        toast("warning", "Background job failed", `${data.job}: ${data.error}`);
      }
      if (state.view === "activity" && (topic.startsWith("runtime.") || topic.startsWith("model."))) {
        loadActivity();
      }
    } else if (type === "notification") {
      const notification = payload.notification || {};
      toast(notification.level === "error" ? "error" : notification.level === "warning" ? "warning" : "success", notification.title || "Notification", notification.body || "");
      refreshApprovals();
    } else if (type === "welcome") {
      refreshApprovals();
    }
  }

  /* -------------------------------------------------------------------- start */
  async function init() {
    bindHandlers();
    connectWebSocket();
    await bootstrapInterface();
    if (state.status && !state.status.initializing) {
      renderShellStatus(state.status);
      if (state.status.notifications) {
        state.approvals = [];
        refreshApprovals();
      }
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
