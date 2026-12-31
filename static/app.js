(() => {
  "use strict";

  const state = {
    sessions: [],
    activeSession: null,
    messages: [],
    models: [],
    ollamaOnline: false,
    ollamaHost: "",
    streaming: false,
    abortController: null,
    attachment: null,
    searchQuery: "",
  };

  const els = {
    sidebar: document.getElementById("sidebar"),
    sidebarBackdrop: document.getElementById("sidebar-backdrop"),
    openSidebarBtn: document.getElementById("open-sidebar-btn"),
    closeSidebarBtn: document.getElementById("close-sidebar-btn"),
    newChatBtn: document.getElementById("new-chat-btn"),
    sessionSearch: document.getElementById("session-search"),
    sessionList: document.getElementById("session-list"),
    statusDot: document.getElementById("status-dot"),
    statusText: document.getElementById("status-text"),
    themeToggleBtn: document.getElementById("theme-toggle-btn"),
    sessionTitle: document.getElementById("session-title"),
    renameSessionBtn: document.getElementById("rename-session-btn"),
    modelSelect: document.getElementById("model-select"),
    refreshModelsBtn: document.getElementById("refresh-models-btn"),
    settingsToggleBtn: document.getElementById("settings-toggle-btn"),
    settingsPanel: document.getElementById("settings-panel"),
    systemPromptInput: document.getElementById("system-prompt-input"),
    ctxInput: document.getElementById("ctx-input"),
    saveSettingsBtn: document.getElementById("save-settings-btn"),
    clearHistoryBtn: document.getElementById("clear-history-btn"),
    settingsFeedback: document.getElementById("settings-feedback"),
    errorBanner: document.getElementById("error-banner"),
    errorBannerText: document.getElementById("error-banner-text"),
    dismissErrorBtn: document.getElementById("dismiss-error-btn"),
    messagesContainer: document.getElementById("messages-container"),
    messagesInner: document.getElementById("messages-inner"),
    chatForm: document.getElementById("chat-form"),
    composerBox: document.querySelector(".composer-box"),
    messageInput: document.getElementById("message-input"),
    sendBtn: document.getElementById("send-btn"),
    stopBtn: document.getElementById("stop-btn"),
    fileInput: document.getElementById("file-input"),
    attachFileBtn: document.getElementById("attach-file-btn"),
    attachmentBar: document.getElementById("attachment-bar"),
    attachmentName: document.getElementById("attachment-name"),
    removeAttachmentBtn: document.getElementById("remove-attachment-btn"),
  };

  function escapeHtml(text) {
    return String(text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function renderInlineMarkdown(text) {
    let out = escapeHtml(text);
    out = out.replace(/`([^`\n]+)`/g, "<code>$1</code>");
    out = out.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
    out = out.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
    out = out.replace(
      /\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
      '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>'
    );
    return out;
  }

  function renderMarkdown(raw) {
    const src = String(raw || "").replace(/\r\n/g, "\n");
    const codeBlocks = [];
    const withTokens = src.replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
      const idx = codeBlocks.length;
      const safeLang = escapeHtml(lang || "texto");
      const safeCode = escapeHtml(code.replace(/\n$/, ""));
      codeBlocks.push(
        `<div class="code-block">` +
          `<div class="code-block-header"><span>${safeLang}</span>` +
          `<button type="button" class="copy-code-btn">Copiar</button></div>` +
          `<pre><code>${safeCode}</code></pre></div>`
      );
      return `\u0000CODEBLOCK_${idx}\u0000`;
    });

    const lines = withTokens.split("\n");
    const html = [];
    let inUl = false;
    let inOl = false;
    let paragraph = [];

    const flushParagraph = () => {
      if (paragraph.length) {
        html.push(`<p>${paragraph.map(renderInlineMarkdown).join("<br>")}</p>`);
        paragraph = [];
      }
    };

    const closeLists = () => {
      if (inUl) {
        html.push("</ul>");
        inUl = false;
      }
      if (inOl) {
        html.push("</ol>");
        inOl = false;
      }
    };

    for (const line of lines) {
      const trimmed = line.trim();
      const cbMatch = trimmed.match(/^\u0000CODEBLOCK_(\d+)\u0000$/);
      if (cbMatch) {
        flushParagraph();
        closeLists();
        html.push(codeBlocks[Number(cbMatch[1])]);
        continue;
      }

      if (!trimmed) {
        flushParagraph();
        closeLists();
        continue;
      }

      const heading = line.match(/^(#{1,4})\s+(.+)$/);
      if (heading) {
        flushParagraph();
        closeLists();
        const level = heading[1].length;
        html.push(`<h${level}>${renderInlineMarkdown(heading[2])}</h${level}>`);
        continue;
      }

      const quote = line.match(/^>\s?(.*)$/);
      if (quote) {
        flushParagraph();
        closeLists();
        html.push(`<blockquote>${renderInlineMarkdown(quote[1])}</blockquote>`);
        continue;
      }

      const ulItem = line.match(/^[-*]\s+(.+)$/);
      if (ulItem) {
        flushParagraph();
        if (inOl) {
          html.push("</ol>");
          inOl = false;
        }
        if (!inUl) {
          html.push("<ul>");
          inUl = true;
        }
        html.push(`<li>${renderInlineMarkdown(ulItem[1])}</li>`);
        continue;
      }

      const olItem = line.match(/^\d+\.\s+(.+)$/);
      if (olItem) {
        flushParagraph();
        if (inUl) {
          html.push("</ul>");
          inUl = false;
        }
        if (!inOl) {
          html.push("<ol>");
          inOl = true;
        }
        html.push(`<li>${renderInlineMarkdown(olItem[1])}</li>`);
        continue;
      }

      closeLists();
      paragraph.push(line);
    }

    flushParagraph();
    closeLists();
    return html.join("");
  }

  function showError(message) {
    els.errorBannerText.textContent = message;
    els.errorBanner.hidden = false;
  }

  function clearError() {
    els.errorBanner.hidden = true;
    els.errorBannerText.textContent = "";
  }

  function showSettingsFeedback(message) {
    els.settingsFeedback.textContent = message;
    window.setTimeout(() => {
      if (els.settingsFeedback.textContent === message) {
        els.settingsFeedback.textContent = "";
      }
    }, 2500);
  }

  async function apiFetch(url, options = {}) {
    const resp = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `Error HTTP ${resp.status}`);
    }
    return data;
  }

  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem("ochat_theme", theme);
  }

  function initTheme() {
    const saved = localStorage.getItem("ochat_theme");
    if (saved === "dark" || saved === "light") {
      applyTheme(saved);
    } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
      applyTheme("dark");
    } else {
      applyTheme("light");
    }
  }

  function setSidebarOpen(open) {
    els.sidebar.classList.toggle("open", open);
    els.sidebarBackdrop.hidden = !open;
  }

  function formatDateShort(ts) {
    if (!ts) return "";
    return String(ts).slice(0, 16);
  }

  function sessionLabel(session) {
    if (!session) return "Nueva conversación";
    return session.name ? session.name : `Sesión #${session.id}`;
  }

  function renderModels() {
    const sel = els.modelSelect;
    const currentModel = state.activeSession ? state.activeSession.model : "";
    sel.innerHTML = "";

    const names = state.models.map((m) => m.name).filter(Boolean);
    if (currentModel && !names.includes(currentModel)) {
      names.unshift(currentModel);
    }

    if (!names.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = state.ollamaOnline ? "Sin modelos instalados" : "Ollama desconectado";
      sel.appendChild(opt);
      return;
    }

    for (const name of names) {
      const opt = document.createElement("option");
      opt.value = name;
      opt.textContent = name;
      if (name === currentModel) {
        opt.selected = true;
      }
      sel.appendChild(opt);
    }
  }

  function renderSessions() {
    const list = els.sessionList;
    list.innerHTML = "";
    const query = state.searchQuery.trim().toLowerCase();
    const filtered = state.sessions.filter((s) => {
      if (!query) return true;
      const haystack = `${s.name || ""} ${s.model || ""} #${s.id}`.toLowerCase();
      return haystack.includes(query);
    });

    if (!filtered.length) {
      const empty = document.createElement("div");
      empty.className = "session-empty";
      empty.textContent = query ? "Sin coincidencias." : "Aún no hay sesiones guardadas.";
      list.appendChild(empty);
      return;
    }

    for (const session of filtered) {
      const item = document.createElement("div");
      const isActive = state.activeSession && state.activeSession.id === session.id;
      item.className = `session-item${isActive ? " active" : ""}`;
      item.tabIndex = 0;

      const main = document.createElement("div");
      main.className = "session-item-main";

      const title = document.createElement("div");
      title.className = "session-item-name";
      title.textContent = sessionLabel(session);

      const meta = document.createElement("div");
      meta.className = "session-item-meta";
      const modelTxt = session.model || "sin modelo";
      meta.textContent = `${modelTxt} · ${session.message_count} msgs · ${formatDateShort(session.updated_at)}`;

      main.appendChild(title);
      main.appendChild(meta);

      const actions = document.createElement("div");
      actions.className = "session-item-actions";

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "icon-btn danger";
      delBtn.title = "Borrar sesión";
      delBtn.setAttribute("aria-label", `Borrar ${sessionLabel(session)}`);
      delBtn.innerHTML =
        '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2">' +
        '<polyline points="3 6 5 6 21 6"/>' +
        '<path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/>' +
        '<path d="M10 11v6M14 11v6"/></svg>';
      delBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        deleteSession(session.id);
      });

      actions.appendChild(delBtn);
      item.appendChild(main);
      item.appendChild(actions);

      item.addEventListener("click", () => {
        if (!state.streaming) {
          selectSession(session.id);
          setSidebarOpen(false);
        }
      });
      item.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" && !state.streaming) {
          selectSession(session.id);
          setSidebarOpen(false);
        }
      });

      list.appendChild(item);
    }
  }

  function renderSessionHeader() {
    els.sessionTitle.textContent = sessionLabel(state.activeSession);
    els.systemPromptInput.value = state.activeSession ? state.activeSession.system_prompt || "" : "";
    els.ctxInput.value = state.activeSession ? String(state.activeSession.num_ctx || 8192) : "8192";
    renderModels();
  }

  function scrollToBottom() {
    els.messagesContainer.scrollTop = els.messagesContainer.scrollHeight;
  }

  function createMessageElement(role, content, timestamp, isStreaming = false) {
    const row = document.createElement("article");
    row.className = `message-row ${role}`;

    const meta = document.createElement("div");
    meta.className = "message-meta";
    const who = role === "user" ? "Tú" : (state.activeSession && state.activeSession.model) || "Ollama";
    meta.textContent = timestamp ? `${who} · ${formatDateShort(timestamp)}` : who;

    const bubble = document.createElement("div");
    bubble.className = `message-bubble${role === "assistant" ? " markdown-body" : ""}${isStreaming ? " streaming-cursor" : ""}`;
    if (role === "user") {
      bubble.textContent = content;
    } else {
      bubble.innerHTML = renderMarkdown(content);
    }

    row.appendChild(meta);
    row.appendChild(bubble);
    return { row, bubble };
  }

  function renderMessages() {
    const container = els.messagesInner;
    container.innerHTML = "";

    if (!state.messages.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.innerHTML = `
        <h2>Chatea con tu Ollama local</h2>
        <p>Todas tus conversaciones se guardan en SQLite en este servidor y puedes continuarlas desde cualquier dispositivo de la red <code>10.11.1.0/24</code>.</p>
        <div class="starter-grid">
          <button type="button" class="starter-card" data-prompt="Resume los comandos más útiles de journalctl y systemctl en Fedora para diagnosticar un servicio.">
            <strong>Diagnóstico Fedora</strong>
            <span>Comandos clave de journalctl y systemd</span>
          </button>
          <button type="button" class="starter-card" data-prompt="Explícame cómo configurar reglas seguras en firewalld para permitir acceso solo desde 10.11.1.0/24.">
            <strong>Red y Firewalld</strong>
            <span>Reglas por subred en Fedora</span>
          </button>
          <button type="button" class="starter-card" data-prompt="Ayúdame a escribir un script en Bash limpio y seguro para hacer respaldos diarios comprimidos.">
            <strong>Script de respaldo</strong>
            <span>Automatización práctica en Linux</span>
          </button>
        </div>
      `;
      empty.querySelectorAll(".starter-card").forEach((btn) => {
        btn.addEventListener("click", () => {
          els.messageInput.value = btn.getAttribute("data-prompt") || "";
          autoResizeTextarea();
          els.messageInput.focus();
        });
      });
      container.appendChild(empty);
      return;
    }

    for (const msg of state.messages) {
      const { row } = createMessageElement(msg.role, msg.content, msg.created_at, false);
      container.appendChild(row);
    }
    scrollToBottom();
  }

  async function loadModels() {
    try {
      const data = await apiFetch("/api/models");
      state.ollamaOnline = Boolean(data.online);
      state.ollamaHost = data.host || "";
      state.models = Array.isArray(data.models) ? data.models : [];
      els.statusDot.className = "status-dot online";
      els.statusText.textContent = `Ollama activo (${state.models.length} modelos)`;
      clearError();
    } catch (err) {
      state.ollamaOnline = false;
      state.models = [];
      els.statusDot.className = "status-dot offline";
      els.statusText.textContent = "Ollama sin conexión";
      showError(err.message);
    }
    renderModels();
  }

  async function loadSessions(preferSessionId = null) {
    const data = await apiFetch("/api/sessions");
    state.sessions = data.sessions || [];
    const activeFromServer = data.active_session_id ? Number(data.active_session_id) : null;
    const targetId = preferSessionId || (state.activeSession && state.activeSession.id) || activeFromServer;

    if (!state.sessions.length) {
      const created = await apiFetch("/api/sessions", {
        method: "POST",
        body: JSON.stringify({ model: els.modelSelect.value || "" }),
      });
      state.activeSession = created.session;
      state.messages = [];
      const again = await apiFetch("/api/sessions");
      state.sessions = again.sessions || [];
      renderSessions();
      renderSessionHeader();
      renderMessages();
      return;
    }

    const exists = state.sessions.find((s) => s.id === targetId);
    await selectSession(exists ? exists.id : state.sessions[0].id);
  }

  async function selectSession(sessionId) {
    const data = await apiFetch(`/api/sessions/${sessionId}`);
    state.activeSession = data.session;
    state.messages = data.messages || [];
    renderSessions();
    renderSessionHeader();
    renderMessages();
  }

  async function createNewSession() {
    if (state.streaming) return;
    clearError();
    const currentModel = els.modelSelect.value || (state.models[0] && state.models[0].name) || "";
    const created = await apiFetch("/api/sessions", {
      method: "POST",
      body: JSON.stringify({
        model: currentModel,
        num_ctx: state.activeSession ? state.activeSession.num_ctx : 8192,
      }),
    });
    await loadSessions(created.session.id);
    setSidebarOpen(false);
    els.messageInput.focus();
  }

  async function deleteSession(sessionId) {
    if (state.streaming) return;
    if (!window.confirm("¿Eliminar esta sesión y todo su historial?")) return;
    try {
      await apiFetch(`/api/sessions/${sessionId}`, { method: "DELETE" });
      if (state.activeSession && state.activeSession.id === sessionId) {
        state.activeSession = null;
      }
      await loadSessions();
    } catch (err) {
      showError(err.message);
    }
  }

  async function renameActiveSession() {
    if (!state.activeSession || state.streaming) return;
    const current = state.activeSession.name || "";
    const next = window.prompt("Nuevo nombre para la sesión:", current);
    if (next === null) return;
    const trimmed = next.trim();
    if (!trimmed) return;
    try {
      const data = await apiFetch(`/api/sessions/${state.activeSession.id}`, {
        method: "PATCH",
        body: JSON.stringify({ name: trimmed }),
      });
      state.activeSession = data.session;
      await refreshSessionListOnly();
      renderSessionHeader();
    } catch (err) {
      showError(err.message);
    }
  }

  async function refreshSessionListOnly() {
    const data = await apiFetch("/api/sessions");
    state.sessions = data.sessions || [];
    renderSessions();
  }

  async function saveSessionSettings() {
    if (!state.activeSession || state.streaming) return;
    const ctxVal = Number(els.ctxInput.value);
    if (!Number.isInteger(ctxVal) || ctxVal <= 0) {
      showError("num_ctx debe ser un número entero positivo.");
      return;
    }
    try {
      const data = await apiFetch(`/api/sessions/${state.activeSession.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          system_prompt: els.systemPromptInput.value,
          num_ctx: ctxVal,
        }),
      });
      state.activeSession = data.session;
      clearError();
      showSettingsFeedback("Guardado");
      await refreshSessionListOnly();
    } catch (err) {
      showError(err.message);
    }
  }

  async function clearActiveHistory() {
    if (!state.activeSession || state.streaming) return;
    if (!window.confirm("¿Borrar todos los mensajes de esta sesión? El system prompt se conservará.")) {
      return;
    }
    try {
      await apiFetch(`/api/sessions/${state.activeSession.id}/clear`, { method: "POST" });
      state.messages = [];
      renderMessages();
      await refreshSessionListOnly();
      showSettingsFeedback("Mensajes limpiados");
    } catch (err) {
      showError(err.message);
    }
  }

  function setStreamingUI(isStreaming) {
    state.streaming = isStreaming;
    els.sendBtn.hidden = isStreaming;
    els.stopBtn.hidden = !isStreaming;
    els.messageInput.disabled = isStreaming;
    els.modelSelect.disabled = isStreaming;
  }

  function clearAttachment() {
    state.attachment = null;
    els.fileInput.value = "";
    els.attachmentBar.hidden = true;
    els.attachmentName.textContent = "";
  }

  function readAttachedFile(file) {
    if (!file) return;
    if (file.size > 2 * 1024 * 1024) {
      showError("El archivo adjunto supera el límite de 2 MB.");
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      state.attachment = {
        name: file.name,
        content: String(reader.result || ""),
      };
      els.attachmentName.textContent = `${file.name} (${Math.max(1, Math.round(file.size / 1024))} KB)`;
      els.attachmentBar.hidden = false;
      clearError();
    };
    reader.onerror = () => showError("No se pudo leer el archivo seleccionado.");
    reader.readAsText(file);
  }

  async function sendMessage(ev) {
    ev.preventDefault();
    if (state.streaming || !state.activeSession) return;

    const rawText = els.messageInput.value.trim();
    if (!rawText && !state.attachment) return;

    let combined = rawText;
    if (state.attachment) {
      const header = `[Archivo: ${state.attachment.name}]`;
      combined = rawText
        ? `${rawText}\n\n---\n${header}\n${state.attachment.content}`
        : `${header}\n${state.attachment.content}`;
    }

    clearError();
    els.messageInput.value = "";
    autoResizeTextarea();
    clearAttachment();

    const emptyEl = els.messagesInner.querySelector(".empty-state");
    if (emptyEl) emptyEl.remove();

    const userEl = createMessageElement("user", combined, null, false);
    els.messagesInner.appendChild(userEl.row);

    const assistantEl = createMessageElement("assistant", "", null, true);
    els.messagesInner.appendChild(assistantEl.row);
    scrollToBottom();

    const controller = new AbortController();
    state.abortController = controller;
    setStreamingUI(true);

    let fullReply = "";
    let failed = false;

    try {
      const resp = await fetch(`/api/sessions/${state.activeSession.id}/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          content: combined,
          model: els.modelSelect.value || state.activeSession.model || "",
        }),
        signal: controller.signal,
      });

      const ctype = resp.headers.get("Content-Type") || "";
      if (!resp.ok || !ctype.includes("text/event-stream")) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.error || `Error HTTP ${resp.status}`);
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });

        let splitIndex;
        while ((splitIndex = buffer.indexOf("\n\n")) !== -1) {
          const rawEvent = buffer.slice(0, splitIndex);
          buffer = buffer.slice(splitIndex + 2);

          let eventName = "message";
          let dataLine = "";
          for (const line of rawEvent.split("\n")) {
            if (line.startsWith("event:")) {
              eventName = line.slice(6).trim();
            } else if (line.startsWith("data:")) {
              dataLine += line.slice(5).trim();
            }
          }

          if (!dataLine) continue;
          let payload;
          try {
            payload = JSON.parse(dataLine);
          } catch {
            continue;
          }

          if (eventName === "token" && payload.text) {
            fullReply += payload.text;
            assistantEl.bubble.innerHTML = renderMarkdown(fullReply);
            scrollToBottom();
          } else if (eventName === "error") {
            throw new Error(payload.error || "Error durante el streaming de Ollama");
          } else if (eventName === "done" && payload.session) {
            state.activeSession = payload.session;
          }
        }
      }
    } catch (err) {
      if (err.name === "AbortError") {
        if (!fullReply) {
          assistantEl.bubble.innerHTML = "<em>Generación detenida.</em>";
        }
      } else {
        failed = true;
        assistantEl.row.remove();
        userEl.row.remove();
        if (!state.messages.length) renderMessages();
        showError(err.message);
      }
    } finally {
      assistantEl.bubble.classList.remove("streaming-cursor");
      state.abortController = null;
      setStreamingUI(false);
      els.messageInput.focus();
    }

    if (!failed && fullReply) {
      await selectSession(state.activeSession.id);
      await refreshSessionListOnly();
    }
  }

  function autoResizeTextarea() {
    const ta = els.messageInput;
    ta.style.height = "auto";
    ta.style.height = `${Math.min(ta.scrollHeight, 180)}px`;
  }

  function bindEvents() {
    els.openSidebarBtn.addEventListener("click", () => setSidebarOpen(true));
    els.closeSidebarBtn.addEventListener("click", () => setSidebarOpen(false));
    els.sidebarBackdrop.addEventListener("click", () => setSidebarOpen(false));

    els.newChatBtn.addEventListener("click", createNewSession);
    els.renameSessionBtn.addEventListener("click", renameActiveSession);
    els.refreshModelsBtn.addEventListener("click", loadModels);
    els.dismissErrorBtn.addEventListener("click", clearError);

    els.sessionSearch.addEventListener("input", () => {
      state.searchQuery = els.sessionSearch.value;
      renderSessions();
    });

    els.themeToggleBtn.addEventListener("click", () => {
      const current = document.documentElement.getAttribute("data-theme");
      applyTheme(current === "dark" ? "light" : "dark");
    });

    els.modelSelect.addEventListener("change", async () => {
      if (!state.activeSession || state.streaming) return;
      try {
        const data = await apiFetch(`/api/sessions/${state.activeSession.id}`, {
          method: "PATCH",
          body: JSON.stringify({ model: els.modelSelect.value }),
        });
        state.activeSession = data.session;
        await refreshSessionListOnly();
      } catch (err) {
        showError(err.message);
      }
    });

    els.settingsToggleBtn.addEventListener("click", () => {
      const nextHidden = !els.settingsPanel.hidden;
      els.settingsPanel.hidden = nextHidden;
      els.settingsToggleBtn.setAttribute("aria-expanded", String(!nextHidden));
    });

    document.querySelectorAll(".chip-btn[data-ctx]").forEach((btn) => {
      btn.addEventListener("click", () => {
        els.ctxInput.value = btn.getAttribute("data-ctx") || "8192";
      });
    });

    els.saveSettingsBtn.addEventListener("click", saveSessionSettings);
    els.clearHistoryBtn.addEventListener("click", clearActiveHistory);

    els.chatForm.addEventListener("submit", sendMessage);
    els.stopBtn.addEventListener("click", () => {
      if (state.abortController) {
        state.abortController.abort();
      }
    });

    els.messageInput.addEventListener("input", autoResizeTextarea);
    els.messageInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.shiftKey) {
        ev.preventDefault();
        els.chatForm.requestSubmit();
      }
    });

    els.attachFileBtn.addEventListener("click", () => els.fileInput.click());
    els.fileInput.addEventListener("change", () => {
      if (els.fileInput.files && els.fileInput.files[0]) {
        readAttachedFile(els.fileInput.files[0]);
      }
    });
    els.removeAttachmentBtn.addEventListener("click", clearAttachment);

    els.composerBox.addEventListener("dragover", (ev) => {
      ev.preventDefault();
      els.composerBox.classList.add("drag-over");
    });
    els.composerBox.addEventListener("dragleave", () => {
      els.composerBox.classList.remove("drag-over");
    });
    els.composerBox.addEventListener("drop", (ev) => {
      ev.preventDefault();
      els.composerBox.classList.remove("drag-over");
      if (ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0]) {
        readAttachedFile(ev.dataTransfer.files[0]);
      }
    });

    els.messagesInner.addEventListener("click", async (ev) => {
      const btn = ev.target.closest(".copy-code-btn");
      if (!btn) return;
      const codeEl = btn.closest(".code-block").querySelector("pre code");
      if (!codeEl) return;
      try {
        await navigator.clipboard.writeText(codeEl.textContent || "");
        const prev = btn.textContent;
        btn.textContent = "Copiado";
        window.setTimeout(() => {
          btn.textContent = prev;
        }, 1500);
      } catch {
        btn.textContent = "Error";
      }
    });
  }

  async function init() {
    initTheme();
    bindEvents();
    await loadModels();
    try {
      await loadSessions();
    } catch (err) {
      showError(err.message);
    }
    els.messageInput.focus();
  }

  init();
})();
