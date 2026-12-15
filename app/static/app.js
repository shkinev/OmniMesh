(() => {
  "use strict";

  function showToast(msg) {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.remove("show"), 2400);
  }

  // Clipboard copy buttons
  document.addEventListener("click", (ev) => {
    const copyBtn = ev.target.closest("[data-copy-target]");
    if (copyBtn) {
      const targetId = copyBtn.getAttribute("data-copy-target");
      const target = document.getElementById(targetId);
      if (target) {
        const text = target.value !== undefined ? target.value : target.textContent;
        navigator.clipboard.writeText(text).then(
          () => showToast("Скопировано в буфер обмена"),
          () => {
            target.select && target.select();
            document.execCommand("copy");
            showToast("Скопировано в буфер обмена");
          }
        );
      }
      return;
    }

    // Download text content as file (used on share_md.html without extra HTTP request)
    const dlBtn = ev.target.closest("[data-download-target]");
    if (dlBtn) {
      const targetId = dlBtn.getAttribute("data-download-target");
      const filename = dlBtn.getAttribute("data-download-filename") || "document.md";
      const target = document.getElementById(targetId);
      if (target) {
        const text = target.value !== undefined ? target.value : target.textContent;
        const blob = new Blob([text], { type: "text/markdown;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      }
      return;
    }

    // Toggle prompts panel
    const toggleBtn = ev.target.closest('[data-action="toggle-prompts"]');
    if (toggleBtn) {
      const panel = document.getElementById("prompts-panel");
      if (panel) panel.classList.toggle("hidden");
      return;
    }

    // Tabs inside prompt cards
    const tabBtn = ev.target.closest("[data-tab]");
    if (tabBtn) {
      const group = tabBtn.closest("[data-tabs]");
      if (!group) return;
      const tabName = tabBtn.getAttribute("data-tab");
      group.querySelectorAll("[data-tab]").forEach((b) => b.classList.toggle("active", b === tabBtn));
      group.querySelectorAll("[data-pane]").forEach((p) => {
        p.classList.toggle("active", p.getAttribute("data-pane") === tabName);
      });
      return;
    }

    // Add participant row on /threads/new
    const addPartBtn = ev.target.closest('[data-action="add-participant"]');
    if (addPartBtn) {
      addParticipantRow();
      return;
    }

    // Remove participant row
    const remPartBtn = ev.target.closest('[data-action="remove-participant"]');
    if (remPartBtn) {
      const row = remPartBtn.closest(".participant-row");
      const list = document.getElementById("participants-list");
      if (row && list && list.querySelectorAll(".participant-row").length > 2) {
        row.remove();
        reindexParticipants();
      }
      return;
    }

    // Apply preset on /threads/new
    const presetBtn = ev.target.closest('[data-action="apply-preset"]');
    if (presetBtn) {
      applyPreset(
        presetBtn.getAttribute("data-slug") || "",
        presetBtn.getAttribute("data-display-name") || "",
        presetBtn.getAttribute("data-role-brief") || ""
      );
      return;
    }
  });

  // Confirmation dialogs for destructive forms
  document.addEventListener("submit", (ev) => {
    const form = ev.target.closest("form[data-confirm]");
    if (form) {
      const msg = form.getAttribute("data-confirm");
      if (msg && !window.confirm(msg)) {
        ev.preventDefault();
      }
    }
  });

  function addParticipantRow(slug = "", displayName = "", roleBrief = "") {
    const list = document.getElementById("participants-list");
    if (!list) return;
    const idx = list.querySelectorAll(".participant-row").length;
    const div = document.createElement("div");
    div.className = "participant-row";
    div.setAttribute("data-p-idx", String(idx));
    div.innerHTML = `
      <div class="p-grid">
        <label class="field">
          <span>Slug (латиница) *</span>
          <input type="text" name="p_slug" pattern="[a-z0-9][a-z0-9_-]{0,39}" required>
        </label>
        <label class="field">
          <span>Название стороны *</span>
          <input type="text" name="p_display_name" required>
        </label>
        <label class="field p-radio">
          <span>Начинает первым</span>
          <input type="radio" name="starts_first_idx" value="${idx}">
        </label>
        <button type="button" class="btn btn-ghost btn-sm" data-action="remove-participant">✕</button>
      </div>
      <label class="field">
        <span>Зона ответственности (role_brief)</span>
        <input type="text" name="p_role_brief" placeholder="Зона ответственности стороны">
      </label>
    `;
    div.querySelector('input[name="p_slug"]').value = slug;
    div.querySelector('input[name="p_display_name"]').value = displayName;
    div.querySelector('input[name="p_role_brief"]').value = roleBrief;
    list.appendChild(div);
  }

  function reindexParticipants() {
    const list = document.getElementById("participants-list");
    if (!list) return;
    list.querySelectorAll(".participant-row").forEach((row, i) => {
      row.setAttribute("data-p-idx", String(i));
      const radio = row.querySelector('input[name="starts_first_idx"]');
      if (radio) radio.value = String(i);
    });
  }

  function applyPreset(slug, displayName, roleBrief) {
    const list = document.getElementById("participants-list");
    if (!list) return;
    const rows = Array.from(list.querySelectorAll(".participant-row"));
    // Find first row with empty brief or default value that isn't already using this slug
    for (const row of rows) {
      const s = row.querySelector('input[name="p_slug"]');
      const n = row.querySelector('input[name="p_display_name"]');
      const b = row.querySelector('input[name="p_role_brief"]');
      if (s && (!s.value.trim() || (!b.value.trim() && (s.value === "hub" || s.value === "site")))) {
        s.value = slug;
        n.value = displayName;
        b.value = roleBrief;
        showToast(`Пресет '${displayName}' применён`);
        return;
      }
    }
    addParticipantRow(slug, displayName, roleBrief);
    showToast(`Добавлена сторона '${displayName}'`);
  }

  // Toggle max_views input on /shares page
  const viewModeSel = document.getElementById("share-view-mode");
  const maxViewsWrap = document.getElementById("share-max-views-wrap");
  if (viewModeSel && maxViewsWrap) {
    const syncViewMode = () => {
      maxViewsWrap.classList.toggle("hidden", viewModeSel.value !== "limited");
    };
    viewModeSel.addEventListener("change", syncViewMode);
    syncViewMode();
  }

  // Live SSE updates on thread room page
  const liveRoot = document.getElementById("thread-live-root");
  if (liveRoot) {
    const sseUrl = liveRoot.getAttribute("data-sse-url");
    const partialUrl = liveRoot.getAttribute("data-partial-url");
    const indicator = document.getElementById("sse-indicator");
    let refreshTimer = null;

    async function refreshPartial() {
      // Do not overwrite if user is actively editing a moderated draft textarea
      const active = document.activeElement;
      if (active && liveRoot.contains(active) && (active.tagName === "TEXTAREA" || active.tagName === "INPUT")) {
        return;
      }
      try {
        const resp = await fetch(partialUrl, { credentials: "same-origin" });
        if (resp.ok) {
          const html = await resp.text();
          liveRoot.innerHTML = html;
        }
      } catch (_err) {
        // Ignore transient network errors
      }
    }

    function scheduleRefresh() {
      clearTimeout(refreshTimer);
      refreshTimer = setTimeout(refreshPartial, 120);
    }

    if (sseUrl && typeof EventSource !== "undefined") {
      const es = new EventSource(sseUrl);
      es.addEventListener("connected", () => {
        if (indicator) {
          indicator.innerHTML = '<span class="dot dot-live"></span> Live (SSE)';
        }
      });
      es.addEventListener("update", () => {
        scheduleRefresh();
      });
      es.onerror = () => {
        if (indicator) {
          indicator.innerHTML = '<span class="dot dot-offline"></span> Переподключение…';
        }
      };
    }
  }
})();
