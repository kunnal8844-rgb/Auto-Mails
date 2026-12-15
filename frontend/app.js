(() => {
  "use strict";

  const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
  const EMAIL_IN_LINE_RE = /[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9.-]+\.[A-Z]{2,}/i;
  const STATUS_OPTIONS = [
    "TEST_SENT",
    "SENT",
    "DELIVERED",
    "OPENED",
    "REPLIED",
    "FAILED",
    "DRAFTED",
  ];

  const state = {
    activeSlot: 1,
    senders: [],
    pendingPasswords: {}, // slot -> unsaved app password typed in current session
    poolSentToday: 0,
    activeReadyCount: 0,
    logs: [],
    selectedLogIds: new Set(),
    archiveRecords: [],
    archiveUnlocked: false,
    activeJobId: null,
    pollTimer: null,
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function showBanner(msg, type = "info") {
    const el = $("#global-banner");
    el.textContent = msg;
    el.className = `banner is-${type}`;
    el.hidden = false;
  }

  function summarizeSendFailures(results) {
    const failed = (results || []).filter((result) => result.status === "FAILED");
    if (!failed.length) return "";
    const examples = failed.slice(0, 2).map((result) => {
      const sender = result.sender_slot ? `Sender #${result.sender_slot}: ` : "";
      return `${sender}${result.error || "No additional error details."}`;
    });
    const remaining = failed.length - examples.length;
    return ` Failure details: ${examples.join("; ")}${remaining ? `; and ${remaining} more` : ""}`;
  }

  async function apiFetch(url, options = {}) {
    const res = await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `Request failed (${res.status})`);
    }
    return data;
  }

  // -------------------------------------------------------------------------
  // Accessible validation sync (:user-invalid + aria-invalid + live region)
  // -------------------------------------------------------------------------
  function setupAriaValidation() {
    const announcer = $("#aria-announcer");
    const flagged = new WeakSet();
    const announced = new WeakSet();
    let timer;

    const linkError = (el, shown) => {
      const errorId = el.dataset.error;
      if (!errorId) return;
      const ids = (el.getAttribute("aria-describedby") || "")
        .split(/\s+/)
        .filter((id) => id && id !== errorId);
      if (shown) ids.push(errorId);
      if (ids.length) el.setAttribute("aria-describedby", ids.join(" "));
      else el.removeAttribute("aria-describedby");
    };

    const syncField = (el, shouldAnnounce = false) => {
      if (!el.matches?.("input, select, textarea")) return;
      const invalid = el.matches(":user-invalid") || el.classList.contains("user-invalid-fallback");
      if (invalid) {
        if (shouldAnnounce && !announced.has(el) && el.dataset.error) {
          const errNode = document.getElementById(el.dataset.error);
          if (errNode) {
            clearTimeout(timer);
            timer = setTimeout(() => {
              announcer.textContent = errNode.textContent.trim();
            }, 350);
          }
          announced.add(el);
        }
        el.setAttribute("aria-invalid", "true");
        linkError(el, true);
        flagged.add(el);
      } else if (flagged.has(el) || el.getAttribute("aria-invalid") !== "true") {
        el.setAttribute("aria-invalid", "false");
        linkError(el, false);
        flagged.delete(el);
        announced.delete(el);
      }
    };

    $$("input, select, textarea").forEach((el) => syncField(el));
    document.addEventListener("blur", (e) => syncField(e.target, true), true);
    document.addEventListener("input", (e) => {
      if (e.target.hasAttribute("aria-invalid")) syncField(e.target);
    });
    document.addEventListener(
      "invalid",
      (e) => {
        announced.add(e.target);
        syncField(e.target);
      },
      true
    );
  }

  // -------------------------------------------------------------------------
  // Recipient parsing (stacked lines, deduped, blank lines ignored)
  // -------------------------------------------------------------------------
  function parseRecipients() {
    const raw = $("#recipients-input").value || "";
    const lines = raw.split(/\r?\n/);
    const valid = [];
    const seen = new Set();
    let duplicates = 0;
    let invalid = 0;

    for (const line of lines) {
      const trimmed = line.trim();
      if (!trimmed) continue;
      const match = trimmed.match(EMAIL_IN_LINE_RE);
      const email = match ? match[0] : "";
      if (!EMAIL_RE.test(email)) {
        invalid += 1;
        continue;
      }
      const key = email.toLowerCase();
      if (seen.has(key)) {
        duplicates += 1;
        continue;
      }
      seen.add(key);
      const explicitName = match
        ? trimmed.slice(0, match.index).trim().replace(/[,<\s"'`]+$/g, "")
        : "";
      const name = /^[\p{L}][\p{L}\s.'-]*$/u.test(explicitName) ? explicitName : "";
      valid.push({ email, name });
    }

    return { valid, duplicates, invalid };
  }

  function updateRecipientCounter() {
    const { valid, duplicates, invalid } = parseRecipients();
    const badge = $("#recipient-count-badge");
    badge.textContent = `${valid.length} valid recipient${valid.length === 1 ? "" : "s"}`;
    badge.className = `meta-pill ${valid.length > 0 ? "meta-pill-ok" : "meta-pill-neutral"}`;

    const parts = [`${valid.length} unique valid`];
    if (duplicates) parts.push(`${duplicates} duplicate${duplicates === 1 ? "" : "s"} ignored`);
    if (invalid) parts.push(`${invalid} invalid line${invalid === 1 ? "" : "s"} skipped`);
    $("#recipient-parse-meta").textContent = parts.join(" · ");
  }

  // -------------------------------------------------------------------------
  // Sender Pool (1-5 accounts) & Per-Sender Composer
  // -------------------------------------------------------------------------
  function getActiveSender() {
    return state.senders.find((s) => s.slot === state.activeSlot);
  }

  function syncFormIntoActiveSlot() {
    const sender = getActiveSender();
    if (!sender) return;

    sender.enabled = $("#sender-enabled").checked;
    sender.display_name = $("#sender-name").value.trim();
    sender.gmail_user = $("#sender-email").value.trim();
    sender.subject = $("#sender-subject").value;
    sender.body = $("#sender-body").value;

    const typedPw = $("#sender-password").value.trim();
    if (typedPw) {
      state.pendingPasswords[sender.slot] = typedPw;
    }
  }

  function renderSenderTabs() {
    const container = $("#sender-tabs");
    container.innerHTML = "";

    state.senders.forEach((sender) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.role = "tab";
      btn.className = `sender-tab ${sender.slot === state.activeSlot ? "is-active" : ""}`;
      btn.setAttribute("aria-selected", String(sender.slot === state.activeSlot));

      const top = document.createElement("div");
      top.className = "sender-tab-top";

      const label = document.createElement("span");
      label.textContent = `Sender ${sender.slot}`;

      const hasPw = sender.has_app_password || Boolean(state.pendingPasswords[sender.slot]);
      const hasEmail = EMAIL_RE.test(sender.gmail_user || "");
      const hasMsg = Boolean((sender.subject || "").trim() && (sender.body || "").trim());

      const dot = document.createElement("span");
      dot.className = "dot";
      if (sender.enabled && hasPw && hasEmail && hasMsg) {
        dot.classList.add("is-ready");
        dot.title = "Ready to send";
      } else if (sender.enabled) {
        dot.classList.add("is-partial");
        dot.title = "Enabled — complete Gmail, App Password, Subject, and Body";
      } else {
        dot.title = "Disabled";
      }

      top.append(label, dot);

      const sub = document.createElement("div");
      sub.className = "sender-tab-sub";
      sub.textContent = sender.enabled
        ? `${sender.sent_today} sent today · ${sender.gmail_user || "Not set"}`
        : "Disabled";

      btn.append(top, sub);
      btn.addEventListener("click", () => {
        syncFormIntoActiveSlot();
        state.activeSlot = sender.slot;
        renderSenderTabs();
        renderActiveSenderForm();
      });

      container.appendChild(btn);
    });
  }

  function renderActiveSenderForm() {
    const sender = getActiveSender();
    if (!sender) return;

    $("#active-slot-label").textContent = `Sender #${sender.slot}`;
    $("#composer-slot-name").textContent = `Sender #${sender.slot}`;
    $("#slot-quota-chip").textContent = `${sender.sent_today} sent today`;

    $("#sender-enabled").checked = Boolean(sender.enabled);
    $("#sender-name").value = sender.display_name || "";
    $("#sender-email").value = sender.gmail_user || "";
    $("#sender-subject").value = sender.subject || "";
    $("#sender-body").value = sender.body || "";

    const pendingPw = state.pendingPasswords[sender.slot] || "";
    $("#sender-password").value = pendingPw;
    $("#sender-password").type = "password";
    $("#toggle-sender-pw").setAttribute("aria-pressed", "false");
    $("#toggle-sender-pw").textContent = "Show";

    if (pendingPw) {
      $("#sender-pw-status").textContent = "Unsaved App Password entered — click Save or Send.";
    } else if (sender.has_app_password) {
      $("#sender-pw-status").textContent = "16-char App Password saved on backend; never returned to browser.";
    } else {
      $("#sender-pw-status").textContent = "No App Password saved yet for this slot.";
    }
  }

  function syncPoolMetrics() {
    const enabledSenders = state.senders.filter((s) => s.enabled);
    const totalSent = state.poolSentToday;
    const readyCount = enabledSenders.filter(
      (s) =>
        EMAIL_RE.test(s.gmail_user || "") &&
        (s.has_app_password || Boolean(state.pendingPasswords[s.slot]))
    ).length;

    state.poolSentToday = totalSent;
    state.activeReadyCount = readyCount;

    $("#header-sent-count").textContent = String(totalSent);
    $("#pool-quota-text").textContent = `${totalSent} sent today`;
    $("#pool-capacity-badge").textContent = `${enabledSenders.length} active sender${enabledSenders.length === 1 ? "" : "s"}`;

    const healthPill = $("#health-pill");
    if (readyCount > 0) {
      healthPill.textContent = `${readyCount} Sender${readyCount === 1 ? "" : "s"} Ready`;
      healthPill.className = "meta-pill meta-pill-ok status-guide-trigger";
    } else {
      healthPill.textContent = "Configure Sender #1";
      healthPill.className = "meta-pill meta-pill-neutral status-guide-trigger";
    }
  }

  function buildSenderUpdatesPayload() {
    syncFormIntoActiveSlot();
    return state.senders.map((s) => {
      const item = {
        slot: s.slot,
        enabled: Boolean(s.enabled),
        display_name: s.display_name || "",
        gmail_user: s.gmail_user || "",
        subject: s.subject || "",
        body: s.body || "",
      };
      if (state.pendingPasswords[s.slot]) {
        item.app_password = state.pendingPasswords[s.slot];
      }
      return item;
    });
  }

  async function saveSenderPool(quiet = false) {
    const senderUpdates = buildSenderUpdatesPayload();

    const data = await apiFetch("/api/senders", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        senders: senderUpdates,
      }),
    });

    state.pendingPasswords = {};
    state.senders = data.senders || [];
    renderSenderTabs();
    renderActiveSenderForm();
    syncPoolMetrics();
    if (!quiet) {
      showBanner("Sender pool & message templates saved.", "success");
    }
    return data;
  }

  // -------------------------------------------------------------------------
  // Mode & Lag UI
  // -------------------------------------------------------------------------
  function getSelectedPhase() {
    return $('input[name="outreach_phase"]:checked')?.value || "test";
  }

  function syncModeUI() {
    const phase = getSelectedPhase();
    const isLive = phase === "live";
    $("#live-mode-panel").hidden = !isLive;

    const pill = $("#phase-pill");
    const btn = $("#send-action-btn");
    if (isLive) {
      const lag = $("#lag-preset-select").value;
      pill.textContent = `LIVE MODE · ${lag}s`;
      pill.className = "meta-pill meta-pill-live";
      btn.textContent = `Launch Live Send (${lag}s lag)`;
    } else {
      pill.textContent = "TEST MODE · 0s";
      pill.className = "meta-pill meta-pill-test";
      btn.textContent = "Send Test Emails (Instant)";
    }
  }

  // -------------------------------------------------------------------------
  // Outreach Tracker Table
  // -------------------------------------------------------------------------
  function getSelectedLogIds() {
    return Array.from(state.selectedLogIds, Number);
  }

  function syncLogSelectionControls() {
    const visibleIds = state.logs.map((log) => String(log.id));
    state.selectedLogIds = new Set(
      Array.from(state.selectedLogIds).filter((id) => visibleIds.includes(id))
    );
    const selectedCount = state.selectedLogIds.size;
    $("#delete-selected-btn").disabled = selectedCount === 0;
    $("#archive-selected-btn").disabled = selectedCount === 0;

    const selectAll = $("#select-all-logs");
    selectAll.checked = visibleIds.length > 0 && visibleIds.every((id) => state.selectedLogIds.has(id));
    selectAll.indeterminate = selectedCount > 0 && selectedCount < visibleIds.length;
  }

  function renderLogs() {
    const tbody = $("#tracker-tbody");
    tbody.innerHTML = "";
    if (!state.logs.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 8;
      td.className = "empty-cell";
      td.textContent = "No outreach emails logged yet.";
      tr.appendChild(td);
      tbody.appendChild(tr);
      syncLogSelectionControls();
      return;
    }

    state.logs.forEach((log) => {
      const tr = document.createElement("tr");

      const tdSelect = document.createElement("td");
      tdSelect.className = "selection-cell";
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.className = "log-row-select";
      checkbox.checked = state.selectedLogIds.has(String(log.id));
      checkbox.setAttribute("aria-label", `Select outreach log for ${log.recruiter_email || log.recipient_email}`);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) state.selectedLogIds.add(String(log.id));
        else state.selectedLogIds.delete(String(log.id));
        syncLogSelectionControls();
      });
      tdSelect.appendChild(checkbox);

      const tdTarget = document.createElement("td");
      const targetStrong = document.createElement("strong");
      targetStrong.textContent = log.recruiter_email || log.recipient_email;
      tdTarget.appendChild(targetStrong);
      if (log.phase === "test" && log.recipient_email && log.recipient_email !== log.recruiter_email) {
        const sub = document.createElement("div");
        sub.className = "hint";
        sub.textContent = `Routed -> ${log.recipient_email}`;
        tdTarget.appendChild(sub);
      }

      const tdSender = document.createElement("td");
      tdSender.textContent = log.sender_email
        ? `#${log.sender_slot || 1} · ${log.sender_email}`
        : `Slot #${log.sender_slot || 1}`;

      const tdPhase = document.createElement("td");
      const phaseSpan = document.createElement("span");
      phaseSpan.className = `meta-pill ${log.phase === "live" ? "meta-pill-live" : "meta-pill-test"}`;
      phaseSpan.textContent = log.phase;
      tdPhase.appendChild(phaseSpan);

      const tdSubject = document.createElement("td");
      tdSubject.textContent = log.subject;

      const tdStatus = document.createElement("td");
      const badge = document.createElement("span");
      badge.className = `status-badge badge-${String(log.status || "DRAFTED").toLowerCase()}`;
      badge.textContent = log.status;
      if (log.error_message) badge.title = log.error_message;
      tdStatus.appendChild(badge);

      const tdAction = document.createElement("td");
      const select = document.createElement("select");
      select.setAttribute("aria-label", `Update status for ${log.recruiter_email}`);
      STATUS_OPTIONS.forEach((st) => {
        const opt = document.createElement("option");
        opt.value = st;
        opt.textContent = st;
        if (st === log.status) opt.selected = true;
        select.appendChild(opt);
      });
      select.addEventListener("change", async () => {
        try {
          await apiFetch(`/api/logs/${log.id}/status`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ status: select.value }),
          });
          await Promise.all([loadLogs(), loadSendersOnly()]);
        } catch (err) {
          showBanner(err.message, "error");
        }
      });
      tdAction.appendChild(select);

      const tdTime = document.createElement("td");
      tdTime.textContent = (log.created_at || "").replace("T", " ");

      tr.append(tdSelect, tdTarget, tdSender, tdPhase, tdSubject, tdStatus, tdAction, tdTime);
      tbody.appendChild(tr);
    });
    syncLogSelectionControls();
  }

  function renderArchive() {
    const tbody = $("#archive-tbody");
    tbody.innerHTML = "";
    $("#archive-count").textContent = `${state.archiveRecords.length} archived`;

    if (!state.archiveRecords.length) {
      const row = document.createElement("tr");
      const cell = document.createElement("td");
      cell.colSpan = 6;
      cell.className = "empty-cell";
      cell.textContent = "No archived outreach records.";
      row.appendChild(cell);
      tbody.appendChild(row);
      return;
    }

    state.archiveRecords.forEach((log) => {
      const row = document.createElement("tr");
      const values = [
        log.recruiter_email || log.recipient_email || "",
        log.sender_email ? `#${log.sender_slot || 1} · ${log.sender_email}` : `Slot #${log.sender_slot || 1}`,
        log.phase || "",
        log.subject || "",
        log.status || "",
        log.archived_at || "",
      ];
      values.forEach((value, index) => {
        const cell = document.createElement("td");
        cell.textContent = index === 5 ? String(value).replace("T", " ") : String(value);
        row.appendChild(cell);
      });
      tbody.appendChild(row);
    });
  }

  function lockArchive() {
    state.archiveUnlocked = false;
    state.archiveRecords = [];
    $("#archive-unlocked-panel").hidden = true;
    $("#archive-locked-panel").hidden = false;
    $("#archive-count").textContent = "Locked";
    $("#archive-tbody").replaceChildren();
    $("#archive-password").value = "";
    $("#archive-current-password").value = "";
    $("#archive-new-password").value = "";
  }

  async function unlockArchive() {
    const passwordInput = $("#archive-password");
    const passwordError = $("#archive-password-error");
    passwordError.hidden = true;
    passwordError.textContent = "";
    passwordInput.removeAttribute("aria-invalid");
    const password = passwordInput.value;
    if (!password) {
      passwordError.textContent = "Enter the archive password.";
      passwordError.hidden = false;
      passwordInput.setAttribute("aria-invalid", "true");
      passwordInput.focus();
      return;
    }

    try {
      const data = await apiFetch("/api/archive/unlock", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password }),
      });
      state.archiveRecords = data.records || [];
      state.archiveUnlocked = true;
      $("#archive-locked-panel").hidden = true;
      $("#archive-unlocked-panel").hidden = false;
      passwordInput.value = "";
      renderArchive();
      showBanner(`Archive unlocked: ${state.archiveRecords.length} record(s).`, "success");
    } catch (err) {
      passwordInput.value = "";
      passwordError.textContent = err.message;
      passwordError.hidden = false;
      passwordInput.setAttribute("aria-invalid", "true");
      showBanner(err.message, "error");
      passwordInput.focus();
    }
  }

  async function deleteSelectedLogs() {
    const ids = getSelectedLogIds();
    if (!ids.length || !window.confirm(`Permanently delete ${ids.length} selected tracker record(s)?`)) return;

    try {
      const result = await apiFetch("/api/logs/delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids }),
      });
      state.selectedLogIds.clear();
      await Promise.all([loadLogs(), loadSendersOnly()]);
      showBanner(`Deleted ${result.deleted_count || 0} tracker record(s).`, "success");
    } catch (err) {
      $("#archive-current-password").value = "";
      $("#archive-new-password").value = "";
      showBanner(err.message, "error");
    }
  }

  async function archiveSelectedLogs() {
    const ids = getSelectedLogIds();
    if (!ids.length || !window.confirm(`Save ${ids.length} selected record(s) to the password-protected archive and remove them from the tracker?`)) return;

    try {
      const result = await apiFetch("/api/archive/save", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids }),
      });
      state.selectedLogIds.clear();
      await Promise.all([loadLogs(), loadSendersOnly()]);
      if (state.archiveUnlocked) lockArchive();
      showBanner(`Saved and removed ${result.archived_count || 0} tracker record(s).`, "success");
    } catch (err) {
      showBanner(err.message, "error");
    }
  }

  async function loadSendersOnly() {
    const data = await apiFetch("/api/senders");
    state.senders = data.senders || [];
    state.poolSentToday = Number(data.pool_sent_today || 0);
    renderSenderTabs();
    renderActiveSenderForm();
    syncPoolMetrics();
  }

  async function loadLogs() {
    const data = await apiFetch("/api/logs");
    state.logs = data.logs || [];
    renderLogs();
  }

  async function loadInitialData() {
    try {
      const [sendersRes, logsRes] = await Promise.all([
        apiFetch("/api/senders"),
        apiFetch("/api/logs"),
      ]);
      state.senders = sendersRes.senders || [];
      state.poolSentToday = Number(sendersRes.pool_sent_today || 0);
      state.logs = logsRes.logs || [];
      renderSenderTabs();
      renderActiveSenderForm();
      syncPoolMetrics();
      renderLogs();
      syncModeUI();
      updateRecipientCounter();
    } catch (err) {
      showBanner(`Failed to load backend state: ${err.message}`, "error");
    }
  }

  // -------------------------------------------------------------------------
  // Sending & Live Job Polling
  // -------------------------------------------------------------------------
  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  async function pollJob(jobId) {
    try {
      const job = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}`);
      const total = Math.max(1, Number(job.total || 1));
      const completed = Number(job.completed || 0);

      $("#job-progress-bar").max = total;
      $("#job-progress-bar").value = completed;
      $("#job-progress-text").textContent = `${completed} / ${total}`;

      if (job.stage === "waiting") {
        $("#job-status-title").textContent = "Pacing live sends…";
        $("#job-detail-text").textContent = `Waiting ${job.wait_sec}s before sending to ${job.next_recipient} via ${job.next_sender}`;
      } else if (job.stage === "sending") {
        $("#job-status-title").textContent = "Sending via Gmail SMTP…";
        $("#job-detail-text").textContent = `Delivering to ${job.current_recipient} from ${job.current_sender}`;
      } else {
        $("#job-status-title").textContent = `Job ${job.status}`;
      }

      if (job.results && job.results.length > 0) {
        await Promise.all([loadLogs(), loadSendersOnly()]);
      }

      if (job.status !== "running") {
        stopPolling();
        state.activeJobId = null;
        $("#send-action-btn").disabled = false;
        $("#stop-job-btn").disabled = false;
        $("#live-job-panel").hidden = true;

        const summary = job.summary || {};
        if (job.status === "failed") {
          showBanner(`Live job failed: ${job.error || "Unknown error"}`, "error");
        } else {
          const prefix = job.status === "stopped" ? "Live campaign stopped: " : "Live campaign finished: ";
          showBanner(
            `${prefix}${summary.sent_count || 0} sent, ${summary.failed_count || 0} failed.${summarizeSendFailures(summary.results)}`,
            summary.failed_count ? "error" : "success"
          );
        }
        await Promise.all([loadLogs(), loadSendersOnly()]);
      }
    } catch (err) {
      stopPolling();
      $("#send-action-btn").disabled = false;
      showBanner(`Status check error: ${err.message}`, "error");
    }
  }

  async function handleLaunchSend() {
    const phase = getSelectedPhase();
    const { valid: recipients } = parseRecipients();
    if (!recipients.length) {
      $("#recipients-input").focus();
      showBanner("Enter at least 1 valid recipient email address before sending.", "error");
      return;
    }

    const lagPreset = $("#lag-preset-select").value || "60-80";
    const [delayMin, delayMax] = lagPreset.split("-").map((n) => Number(n));

    if (phase === "live") {
      const ok = window.confirm(
        `HUNTER LIVE SEND:\nSend ${recipients.length} separate email(s) via active Gmail senders with random ${delayMin}-${delayMax}s lag between sends?`
      );
      if (!ok) return;
    }

    const sendBtn = $("#send-action-btn");
    sendBtn.disabled = true;

    try {
      await saveSenderPool(true);
      const res = await apiFetch("/api/jobs/send", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          phase,
          delay_min_sec: delayMin,
          delay_max_sec: delayMax,
          recipients,
        }),
      });

      if (phase === "test" || !res.job_id) {
        const s = res.summary || {};
        await Promise.all([loadLogs(), loadSendersOnly()]);
        showBanner(
          `Test Mode complete (0s delay): ${s.sent_count || 0} TEST_SENT to listed recipients, ${s.failed_count || 0} failed.${summarizeSendFailures(s.results)}`,
          s.failed_count ? "error" : "success"
        );
        sendBtn.disabled = false;
        return;
      }

      // Live background job started
      state.activeJobId = res.job_id;
      $("#live-job-panel").hidden = false;
      $("#job-progress-bar").max = Math.max(1, res.total || recipients.length);
      $("#job-progress-bar").value = 0;
      $("#job-progress-text").textContent = `0 / ${res.total || recipients.length}`;
      $("#job-status-title").textContent = "Starting live campaign…";
      $("#job-detail-text").textContent = `Selected delay lag: ${delayMin}-${delayMax}s between sends.`;
      showBanner(`Live campaign started for ${recipients.length} recipient(s).`, "info");

      stopPolling();
      state.pollTimer = setInterval(() => pollJob(res.job_id), 1500);
      pollJob(res.job_id);
    } catch (err) {
      sendBtn.disabled = false;
      showBanner(err.message, "error");
    }
  }

  // -------------------------------------------------------------------------
  // Event Listeners
  // -------------------------------------------------------------------------
  function bindEvents() {
    $("#recipients-input").addEventListener("input", updateRecipientCounter);

    const userGuide = $("#user-guide-dialog");
    const openUserGuide = () => userGuide.showModal();
    $("#health-pill").addEventListener("click", openUserGuide);
    $("#user-guide-btn").addEventListener("click", openUserGuide);
    $("#close-user-guide-btn").addEventListener("click", () => userGuide.close());
    userGuide.addEventListener("click", (event) => {
      if (event.target === userGuide) userGuide.close();
    });

    $$('input[name="outreach_phase"]').forEach((r) => {
      r.addEventListener("change", syncModeUI);
    });
    $("#lag-preset-select").addEventListener("change", syncModeUI);

    // Live updates on sender form fields so dot status & cap reflect immediately
    ["#sender-enabled", "#sender-email", "#sender-subject", "#sender-body", "#sender-password"].forEach(
      (sel) => {
        $(sel).addEventListener("input", () => {
          syncFormIntoActiveSlot();
          renderSenderTabs();
          syncPoolMetrics();
        });
      }
    );

    $("#toggle-sender-pw").addEventListener("click", () => {
      const input = $("#sender-password");
      const btn = $("#toggle-sender-pw");
      const showing = input.type === "text";
      input.type = showing ? "password" : "text";
      btn.setAttribute("aria-pressed", String(!showing));
      btn.textContent = showing ? "Show" : "Hide";
    });

    $("#clear-pw-btn").addEventListener("click", async () => {
      const sender = getActiveSender();
      if (!sender) return;
      delete state.pendingPasswords[sender.slot];
      $("#sender-password").value = "";
      try {
        await apiFetch("/api/senders", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            senders: [{ slot: sender.slot, clear_password: true }],
          }),
        });
        await loadSendersOnly();
        showBanner(`Cleared saved App Password for Sender #${sender.slot}.`, "info");
      } catch (err) {
        showBanner(err.message, "error");
      }
    });

    $("#copy-all-btn").addEventListener("click", async () => {
      syncFormIntoActiveSlot();
      const source = getActiveSender();
      if (!source) return;
      if (!source.subject.trim() && !source.body.trim()) {
        showBanner("Write a Subject and Body first before copying to all active senders.", "error");
        return;
      }

      let copied = 0;
      state.senders.forEach((s) => {
        if (s.enabled) {
          s.subject = source.subject;
          s.body = source.body;
          copied += 1;
        }
      });

      if (!copied) {
        showBanner("No active senders enabled to copy into.", "error");
        return;
      }

      try {
        await saveSenderPool(true);
        showBanner(`Copied Subject & Body to all ${copied} active sender${copied === 1 ? "" : "s"}.`, "success");
      } catch (err) {
        showBanner(err.message, "error");
      }
    });

    $("#sender-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!$("#sender-form").reportValidity()) {
        $("#sender-form").querySelector(":invalid")?.focus();
        return;
      }
      try {
        await saveSenderPool(false);
      } catch (err) {
        showBanner(err.message, "error");
      }
    });

    $("#send-action-btn").addEventListener("click", handleLaunchSend);

    $("#stop-job-btn").addEventListener("click", async () => {
      if (!state.activeJobId) return;
      $("#stop-job-btn").disabled = true;
      try {
        await apiFetch(`/api/jobs/${encodeURIComponent(state.activeJobId)}/stop`, {
          method: "POST",
        });
        $("#job-status-title").textContent = "Stopping after current action…";
      } catch (err) {
        showBanner(err.message, "error");
      }
    });

    $("#refresh-logs-btn").addEventListener("click", () => {
      Promise.all([loadLogs(), loadSendersOnly()]).catch((err) => showBanner(err.message, "error"));
    });

    $("#select-all-logs").addEventListener("change", (event) => {
      state.selectedLogIds.clear();
      if (event.target.checked) {
        state.logs.forEach((log) => state.selectedLogIds.add(String(log.id)));
      }
      renderLogs();
    });
    $("#delete-selected-btn").addEventListener("click", deleteSelectedLogs);
    $("#archive-selected-btn").addEventListener("click", archiveSelectedLogs);
    $("#unlock-archive-btn").addEventListener("click", unlockArchive);
    $("#archive-password").addEventListener("keydown", (event) => {
      if (event.key === "Enter") unlockArchive();
    });
    $("#archive-password").addEventListener("input", () => {
      $("#archive-password-error").hidden = true;
      $("#archive-password-error").textContent = "";
      $("#archive-password").removeAttribute("aria-invalid");
    });
    $("#lock-archive-btn").addEventListener("click", () => {
      lockArchive();
      showBanner("Archive locked.", "info");
    });
    $("#archive-password-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const currentPassword = $("#archive-current-password").value;
      const newPassword = $("#archive-new-password").value;
      if (!$("#archive-password-form").reportValidity()) return;

      try {
        await apiFetch("/api/archive/password", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            current_password: currentPassword,
            new_password: newPassword,
          }),
        });
        $("#archive-current-password").value = "";
        $("#archive-new-password").value = "";
        showBanner("Archive password updated.", "success");
      } catch (err) {
        $("#archive-current-password").value = "";
        $("#archive-new-password").value = "";
        showBanner(err.message, "error");
      }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    setupAriaValidation();
    bindEvents();
    loadInitialData();
  });
})();
