(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const els = {
    messages: $("messages"),
    emptyState: $("emptyState"),
    input: $("input"),
    sendBtn: $("sendBtn"),
    stopBtn: $("stopBtn"),
    attachBtn: $("attachBtn"),
    voiceBtn: $("voiceBtn"),
    fileInput: $("fileInput"),
    attachChips: $("attachChips"),
    sessionSelect: $("sessionSelect"),
    newSessionBtn: $("newSessionBtn"),
    modelSelect: $("modelSelect"),
    ctxLabel: $("ctxLabel"),
    conn: $("conn"),
    settingsBtn: $("settingsBtn"),
    settingsOverlay: $("settingsOverlay"),
    apiKeyInput: $("apiKeyInput"),
    baseUrlInput: $("baseUrlInput"),
    modelInput: $("modelInput"),
    saveKeyBtn: $("saveKeyBtn"),
    keyStatus: $("keyStatus"),
    serverUrlInput: $("serverUrlInput"),
    yoloToggle: $("yoloToggle"),
    settingsSave: $("settingsSave"),
    settingsClose: $("settingsClose"),
    confirmOverlay: $("confirmOverlay"),
    confirmTitle: $("confirmTitle"),
    confirmDetail: $("confirmDetail"),
    confirmAllow: $("confirmAllow"),
    confirmDeny: $("confirmDeny"),
    toast: $("toast"),
  };

  const state = {
    base: "",
    sessionId: null,
    sessions: [],
    models: [],
    busy: false,
    attachments: [],
    entries: new Map(),
    pendingConfirm: null,
    recognition: null,
    recording: false,
    stickBottom: true,
  };

  let toastTimer = null;
  let events = null;

  function toast(message, ms = 3400) {
    els.toast.textContent = message;
    els.toast.hidden = false;
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => {
      els.toast.hidden = true;
    }, ms);
  }

  function setConn(mode, label) {
    els.conn.classList.toggle("is-on", mode === "on");
    els.conn.classList.toggle("is-wait", mode === "wait");
    els.conn.querySelector(".conn-label").textContent = label;
  }

  // ── API ───────────────────────────────────────────────────────────────────
  function apiFetch(path, options = {}) {
    return fetch(state.base + path, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
  }

  async function apiJson(path, options = {}) {
    const response = await apiFetch(path, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.error || `HTTP ${response.status}`);
    }
    return data;
  }

  async function probeHealth(base) {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 1800);
    try {
      const response = await fetch(base + "/api/health", { signal: controller.signal });
      return response.ok;
    } catch {
      return false;
    } finally {
      window.clearTimeout(timer);
    }
  }

  async function pickBase() {
    const stored = (localStorage.getItem("markiz_server_url") || "").replace(/\/+$/, "");
    const candidates = [];
    for (const candidate of [stored, "", "http://localhost:8765", "http://127.0.0.1:8765"]) {
      if (!candidates.includes(candidate)) candidates.push(candidate);
    }
    for (const candidate of candidates) {
      if (await probeHealth(candidate)) return candidate;
    }
    return stored || "";
  }

  // ── rendering ─────────────────────────────────────────────────────────────
  function fmtTokens(value) {
    const n = Number(value || 0);
    if (!Number.isFinite(n)) return "0";
    if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
    if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
    return String(Math.round(n));
  }

  function updateContext(ctx) {
    if (!ctx || !ctx.limit) {
      els.ctxLabel.textContent = "";
      return;
    }
    const pct = ctx.percent != null ? Number(ctx.percent) : (ctx.used / ctx.limit) * 100;
    els.ctxLabel.textContent = `ctx ${fmtTokens(ctx.used)}/${fmtTokens(ctx.limit)} · ${pct.toFixed(0)}%`;
  }

  function metaLine(entry) {
    const meta = entry.meta || {};
    const bits = [];
    if (meta.duration) bits.push(`${Number(meta.duration).toFixed(1)}s`);
    const tokens = meta.tokens || meta.completion_tokens;
    if (tokens) {
      bits.push(`${fmtTokens(tokens)} tok`);
      if (meta.duration > 0) bits.push(`${Math.round(Number(tokens) / Number(meta.duration))} tok/s`);
    }
    if (meta.cost) bits.push(`$${Number(meta.cost).toFixed(5)}`);
    return bits.join(" · ");
  }

  function buildEntry(entry) {
    const root = document.createElement("div");
    root.dataset.id = entry.id;

    if (entry.kind === "user") {
      root.className = "msg msg-user";
      const bubble = document.createElement("div");
      bubble.className = "bubble-user";
      bubble.textContent = entry.text || "";
      root.appendChild(bubble);
      const atts = entry.attachments || [];
      if (atts.length) {
        const list = document.createElement("div");
        list.className = "attach-list";
        for (const att of atts) {
          const chip = document.createElement("span");
          chip.className = "attach-chip";
          chip.textContent = `${att.name} · ${att.kind || ""}`;
          list.appendChild(chip);
        }
        root.appendChild(list);
      }
    } else if (entry.kind === "assistant") {
      root.className = "msg msg-assistant";
      const head = document.createElement("div");
      head.className = "msg-meta-head";
      const model = document.createElement("span");
      model.className = "msg-model";
      model.dataset.role = "model";
      const time = document.createElement("span");
      time.textContent = entry.time || "";
      head.append(model, time);
      const body = document.createElement("div");
      body.className = "msg-body";
      body.dataset.role = "body";
      const stats = document.createElement("div");
      stats.className = "msg-stats";
      stats.dataset.role = "stats";
      root.append(head, body, stats);
    } else if (entry.kind === "tool") {
      root.className = "msg msg-tool";
      const card = document.createElement("details");
      card.className = "tool-card";
      const summary = document.createElement("summary");
      const name = document.createElement("span");
      name.dataset.role = "tool-name";
      const status = document.createElement("span");
      status.className = "tool-status";
      status.dataset.role = "tool-status";
      summary.append(name, status);
      const detail = document.createElement("div");
      detail.className = "tool-detail";
      detail.dataset.role = "tool-detail";
      card.append(summary, detail);
      root.appendChild(card);
    } else {
      root.className = "msg msg-notice";
      if (entry.style === "accent") root.classList.add("is-accent");
      if (entry.style === "error") root.classList.add("is-error");
      root.textContent = entry.text || "";
    }
    return root;
  }

  function paintEntry(root, entry) {
    if (entry.kind === "assistant") {
      root.classList.toggle("is-streaming", Boolean(entry.streaming));
      const model = root.querySelector('[data-role="model"]');
      const body = root.querySelector('[data-role="body"]');
      const stats = root.querySelector('[data-role="stats"]');
      if (model) model.textContent = entry.model || "";
      if (body) body.textContent = entry.text || "";
      if (stats) stats.textContent = metaLine(entry);
    } else if (entry.kind === "tool") {
      const tool = entry.tool || {};
      const name = root.querySelector('[data-role="tool-name"]');
      const status = root.querySelector('[data-role="tool-status"]');
      const detail = root.querySelector('[data-role="tool-detail"]');
      if (name) name.textContent = `tool · ${tool.name || ""}`;
      if (status) {
        if (tool.ok === null || tool.ok === undefined) {
          status.textContent = "running…";
          status.className = "tool-status run";
        } else if (tool.ok) {
          status.textContent = "ok";
          status.className = "tool-status ok";
        } else {
          status.textContent = "failed";
          status.className = "tool-status fail";
        }
      }
      if (detail) {
        const parts = [];
        if (tool.args) parts.push(`args: ${tool.args}`);
        if (tool.result) parts.push(String(tool.result));
        detail.textContent = parts.join("\n");
        detail.hidden = !parts.length;
      }
    }
    return root;
  }

  function upsertEntry(entry) {
    if (!entry || !entry.id) return;
    let root = state.entries.get(entry.id);
    if (!root) {
      root = buildEntry(entry);
      state.entries.set(entry.id, root);
      els.emptyState.hidden = true;
      els.messages.appendChild(root);
    }
    paintEntry(root, entry);
    if (state.stickBottom) scrollToBottom(false);
  }

  function scrollToBottom(smooth = true) {
    const el = els.messages;
    el.scrollTo({ top: el.scrollHeight, behavior: smooth ? "smooth" : "auto" });
  }

  function clearMessages() {
    for (const root of state.entries.values()) root.remove();
    state.entries.clear();
    els.emptyState.hidden = false;
  }

  // ── busy / composer ───────────────────────────────────────────────────────
  function setBusy(busy) {
    state.busy = Boolean(busy);
    els.sendBtn.hidden = state.busy;
    els.stopBtn.hidden = !state.busy;
    els.input.placeholder = state.busy ? "Working…" : "Message MarkizAgent…";
  }

  function autogrow() {
    const el = els.input;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 150)}px`;
  }

  async function send() {
    const text = els.input.value;
    if (state.busy) return;
    if (!text.trim() && !state.attachments.length) return;
    const attachments = state.attachments.map((a) => ({
      name: a.name,
      data_url: a.data_url,
    }));
    els.input.value = "";
    autogrow();
    state.attachments = [];
    renderAttachChips();
    setBusy(true);
    try {
      await apiJson("/api/chat", {
        method: "POST",
        body: JSON.stringify({ session_id: state.sessionId, text: text.trim(), attachments }),
      });
    } catch (err) {
      setBusy(false);
      if (err.message.includes("previous request")) {
        toast("Still working on the previous request.");
      } else {
        toast(`Send failed: ${err.message}`);
        els.input.value = text;
        autogrow();
      }
    }
  }

  async function stop() {
    try {
      await apiJson("/api/stop", {
        method: "POST",
        body: JSON.stringify({ session_id: state.sessionId }),
      });
    } catch (err) {
      toast(`Stop failed: ${err.message}`);
    }
  }

  // ── attachments ───────────────────────────────────────────────────────────
  function renderAttachChips() {
    els.attachChips.innerHTML = "";
    els.attachChips.hidden = !state.attachments.length;
    state.attachments.forEach((att, index) => {
      const chip = document.createElement("span");
      chip.className = "attach-chip-pending";
      if (att.isImage && att.data_url) {
        const img = document.createElement("img");
        img.src = att.data_url;
        img.alt = "";
        chip.appendChild(img);
      }
      const label = document.createElement("span");
      label.textContent = att.name;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "attach-remove";
      remove.textContent = "×";
      remove.title = "Remove";
      remove.addEventListener("click", () => {
        state.attachments.splice(index, 1);
        renderAttachChips();
      });
      chip.append(label, remove);
      els.attachChips.appendChild(chip);
    });
  }

  function readFile(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.onerror = () => reject(reader.error);
      reader.readAsDataURL(file);
    });
  }

  async function handleFiles(files) {
    const list = [...files].slice(0, 10 - state.attachments.length);
    for (const file of list) {
      if (file.size > 20 * 1024 * 1024) {
        toast(`"${file.name}" is too large (max 20 MB).`);
        continue;
      }
      try {
        const data_url = await readFile(file);
        state.attachments.push({
          name: file.name,
          data_url,
          isImage: file.type.startsWith("image/"),
        });
      } catch {
        toast(`Could not read "${file.name}".`);
      }
    }
    renderAttachChips();
  }

  // ── voice (browser SpeechRecognition) ─────────────────────────────────────
  const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  let voiceBase = "";
  let voiceFinal = "";

  function setRecording(on) {
    state.recording = on;
    els.voiceBtn.classList.toggle("is-recording", on);
    els.voiceBtn.title = on ? "Stop voice input" : "Voice input";
  }

  function toggleVoice() {
    if (!SpeechRecognition) return;
    if (state.recording) {
      state.recognition?.stop();
      return;
    }
    const rec = new SpeechRecognition();
    rec.continuous = true;
    rec.interimResults = true;
    rec.lang = navigator.language || "en-US";
    voiceBase = els.input.value;
    if (voiceBase && !voiceBase.endsWith(" ")) voiceBase += " ";
    voiceFinal = "";
    rec.onresult = (event) => {
      let interim = "";
      for (let i = event.resultIndex; i < event.results.length; i++) {
        const result = event.results[i];
        const transcript = result[0].transcript;
        if (result.isFinal) voiceFinal += transcript;
        else interim += transcript;
      }
      els.input.value = voiceBase + voiceFinal + interim;
      autogrow();
    };
    rec.onerror = (event) => {
      if (event.error !== "aborted") toast(`Voice error: ${event.error}`);
    };
    rec.onend = () => {
      state.recognition = null;
      setRecording(false);
      els.input.focus();
    };
    state.recognition = rec;
    try {
      rec.start();
      setRecording(true);
    } catch {
      toast("Voice input could not start.");
    }
  }

  // ── sessions & models ─────────────────────────────────────────────────────
  async function loadSessions() {
    const data = await apiJson("/api/sessions");
    state.sessions = data.sessions || [];
    if (!state.sessions.length) {
      const created = await apiJson("/api/sessions", { method: "POST", body: "{}" });
      state.sessions = [created.session];
    }
    const stored = localStorage.getItem("markiz_session_id");
    const exists = state.sessions.some((s) => s.id === stored);
    state.sessionId = exists ? stored : state.sessions[0].id;
    renderSessionOptions();
  }

  function renderSessionOptions() {
    els.sessionSelect.innerHTML = "";
    for (const s of state.sessions) {
      const opt = document.createElement("option");
      opt.value = s.id;
      opt.textContent = s.busy ? `${s.title} · working` : s.title;
      opt.selected = s.id === state.sessionId;
      els.sessionSelect.appendChild(opt);
    }
    const current = state.sessions.find((s) => s.id === state.sessionId);
    els.yoloToggle.checked = Boolean(current?.yolo);
  }

  async function loadModels() {
    try {
      const data = await apiJson(`/api/models?session_id=${encodeURIComponent(state.sessionId || "")}`);
      state.models = data.models || [];
      renderModelOptions(data.current || "");
    } catch (err) {
      els.modelSelect.innerHTML = "";
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "models unavailable";
      els.modelSelect.appendChild(opt);
      toast(`Could not load models: ${err.message}`);
    }
  }

  function renderModelOptions(current) {
    const order = ["Free models", "OpenCode", "Saved providers", "Providers", "Endpoint", "Manual"];
    const groups = new Map();
    state.models.forEach((m, index) => {
      const g = m.group || "Manual";
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push({ ...m, index });
    });
    const names = [
      ...order.filter((g) => groups.has(g)),
      ...[...groups.keys()].filter((g) => !order.includes(g)),
    ];
    els.modelSelect.innerHTML = "";
    let selectedSet = false;
    for (const name of names) {
      const group = document.createElement("optgroup");
      group.label = name;
      for (const m of groups.get(name)) {
        const opt = document.createElement("option");
        opt.value = String(m.index);
        opt.textContent = m.label || m.model;
        if (current && m.model === current && !selectedSet) {
          opt.selected = true;
          selectedSet = true;
        }
        group.appendChild(opt);
      }
      els.modelSelect.appendChild(group);
    }
    if (!state.models.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "no models found — add a key in Settings/.env";
      els.modelSelect.appendChild(opt);
    }
  }

  async function setModel(index) {
    const choice = state.models[Number(index)];
    if (!choice) return;
    try {
      await apiJson("/api/model", {
        method: "POST",
        body: JSON.stringify({
          session_id: state.sessionId,
          model: choice.model,
          provider: choice.provider_id || choice.provider || "",
          source: choice.source || "",
        }),
      });
      toast(`Model: ${choice.label || choice.model}`);
    } catch (err) {
      toast(`Could not switch model: ${err.message}`);
      loadModels();
    }
  }

  // ── events ────────────────────────────────────────────────────────────────
  function connectEvents() {
    events?.close();
    const url = `${state.base}/api/events?session_id=${encodeURIComponent(state.sessionId || "")}`;
    events = new EventSource(url);
    events.onopen = () => setConn("on", "connected");
    events.onerror = () => setConn("wait", "reconnecting");
    events.onmessage = (event) => {
      let data;
      try {
        data = JSON.parse(event.data);
      } catch {
        return;
      }
      if (data.session_id && data.session_id !== state.sessionId) return;
      switch (data.type) {
        case "hello":
          setBusy(Boolean(data.busy));
          updateContext(data.context || {});
          break;
        case "entry":
          upsertEntry(data.entry);
          if (data.entry?.kind === "assistant" && data.entry?.meta) {
            updateContext(data.entry.meta.context || {});
          }
          break;
        case "context":
          updateContext(data.context || {});
          break;
        case "busy":
          setBusy(Boolean(data.busy));
          break;
        case "model_changed":
          loadModels();
          break;
        case "confirm_request":
          state.pendingConfirm = data.id;
          els.confirmTitle.textContent = data.title || "Allow this action?";
          els.confirmDetail.textContent = data.detail || "";
          els.confirmOverlay.hidden = false;
          break;
        case "confirm_resolved":
          if (state.pendingConfirm === data.id) {
            state.pendingConfirm = null;
            els.confirmOverlay.hidden = true;
          }
          break;
      }
    };
  }

  async function resolveConfirm(allow) {
    const id = state.pendingConfirm;
    if (!id) return;
    state.pendingConfirm = null;
    els.confirmOverlay.hidden = true;
    try {
      await apiJson("/api/confirm", {
        method: "POST",
        body: JSON.stringify({ session_id: state.sessionId, id, allow }),
      });
    } catch (err) {
      toast(`Could not answer confirmation: ${err.message}`);
    }
  }

  async function selectSession(sessionId, { focusInput = true } = {}) {
    state.sessionId = sessionId;
    localStorage.setItem("markiz_session_id", sessionId);
    renderSessionOptions();
    clearMessages();
    setBusy(false);
    try {
      const data = await apiJson(`/api/sessions/${encodeURIComponent(sessionId)}`);
      for (const entry of data.entries || []) upsertEntry(entry);
      updateContext(data.context || {});
      state.stickBottom = true;
      scrollToBottom(false);
    } catch (err) {
      toast(`Could not open chat: ${err.message}`);
    }
    connectEvents();
    loadModels();
    if (focusInput) els.input.focus();
  }

  // ── wiring ────────────────────────────────────────────────────────────────
  function syncPlaceholder() {
    els.input.placeholder = window.innerWidth < 480 ? "Message…" : "Message MarkizAgent…";
  }
  window.addEventListener("resize", syncPlaceholder);
  syncPlaceholder();

  els.input.addEventListener("input", autogrow);
  els.input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      send();
    }
  });
  els.sendBtn.addEventListener("click", send);
  els.stopBtn.addEventListener("click", stop);
  els.attachBtn.addEventListener("click", () => els.fileInput.click());
  els.fileInput.addEventListener("change", () => {
    handleFiles(els.fileInput.files || []);
    els.fileInput.value = "";
  });
  els.voiceBtn.addEventListener("click", toggleVoice);
  els.sessionSelect.addEventListener("change", () => selectSession(els.sessionSelect.value, { focusInput: false }));
  els.newSessionBtn.addEventListener("click", async () => {
    try {
      const created = await apiJson("/api/sessions", { method: "POST", body: "{}" });
      state.sessions.push(created.session);
      await selectSession(created.session.id);
      els.input.focus();
    } catch (err) {
      toast(`Could not create chat: ${err.message}`);
    }
  });
  els.modelSelect.addEventListener("change", () => setModel(els.modelSelect.value));
  els.messages.addEventListener("scroll", () => {
    const el = els.messages;
    state.stickBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 140;
  });
  document.querySelectorAll(".suggestion").forEach((btn) => {
    btn.addEventListener("click", () => {
      els.input.value = btn.textContent.trim();
      autogrow();
      els.input.focus();
    });
  });
  els.confirmAllow.addEventListener("click", () => resolveConfirm(true));
  els.confirmDeny.addEventListener("click", () => resolveConfirm(false));
  async function loadKeyInfo() {
    try {
      const info = await apiJson(`/api/keyinfo?session_id=${encodeURIComponent(state.sessionId || "")}`);
      if (info.configured) {
        const where = info.host || info.base_url || "saved provider";
        els.keyStatus.textContent = `Key saved (${info.source}) ${info.key_hint} · ${where}`;
      } else {
        els.keyStatus.textContent = "No API key configured. Paste one below — or start the server with MARKIZ_API_KEY / OpenCode signed in.";
      }
      els.baseUrlInput.value = info.base_url || "";
      els.modelInput.value = info.model || "";
    } catch {
      els.keyStatus.textContent = "Server unreachable — key status unavailable.";
    }
  }

  els.saveKeyBtn.addEventListener("click", async () => {
    try {
      const data = await apiJson("/api/key", {
        method: "POST",
        body: JSON.stringify({
          session_id: state.sessionId,
          api_key: els.apiKeyInput.value.trim(),
          base_url: els.baseUrlInput.value.trim(),
          model: els.modelInput.value.trim(),
          name: "",
        }),
      });
      els.apiKeyInput.value = "";
      toast(`Provider saved: ${data.model}`);
      await loadKeyInfo();
      loadModels();
    } catch (err) {
      toast(`Could not save key: ${err.message}`);
    }
  });

  els.settingsBtn.addEventListener("click", async () => {
    els.serverUrlInput.value = state.base || "";
    els.settingsOverlay.hidden = false;
    loadKeyInfo();
  });
  els.settingsClose.addEventListener("click", () => {
    els.settingsOverlay.hidden = true;
  });
  els.settingsSave.addEventListener("click", () => {
    const value = els.serverUrlInput.value.trim().replace(/\/+$/, "");
    if (value) localStorage.setItem("markiz_server_url", value);
    else localStorage.removeItem("markiz_server_url");
    window.location.reload();
  });
  els.yoloToggle.addEventListener("change", async () => {
    try {
      const data = await apiJson("/api/yolo", {
        method: "POST",
        body: JSON.stringify({ session_id: state.sessionId, enabled: els.yoloToggle.checked }),
      });
      toast(data.yolo ? "Confirmations off (--yolo)" : "Confirmations on");
    } catch (err) {
      toast(`Could not change mode: ${err.message}`);
      els.yoloToggle.checked = !els.yoloToggle.checked;
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (!els.confirmOverlay.hidden) resolveConfirm(false);
    else if (!els.settingsOverlay.hidden) els.settingsOverlay.hidden = true;
  });

  // ── boot ──────────────────────────────────────────────────────────────────
  (async () => {
    if (SpeechRecognition) els.voiceBtn.hidden = false;
    setConn("wait", "connecting");
    state.base = await pickBase();
    try {
      await loadSessions();
    } catch (err) {
      setConn("wait", "offline");
      toast(`Cannot reach the MarkizAgent server. Start it with: markizagent --serve (${err.message})`, 6000);
      els.input.focus();
      return;
    }
    await selectSession(state.sessionId, { focusInput: false });
    autogrow();
    els.input.focus();
  })();
})();
