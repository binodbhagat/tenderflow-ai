(() => {
  const root = document.getElementById("review-root");
  if (!root) return;

  const tenderId = root.dataset.tenderId;
  const statusToast = document.getElementById("status-toast");

  function announce(msg) {
    if (!statusToast) return;
    statusToast.textContent = msg;
    statusToast.hidden = false;
  }

  function setBusy(btn, busy) {
    if (!btn) return;
    btn.disabled = Boolean(busy);
    btn.setAttribute("aria-busy", String(Boolean(busy)));
  }

  const auditBody = document.getElementById("audit-log-body");
  const auditCount = document.getElementById("audit-count");

  function appendAuditChangeCell(cell, entry) {
    if (entry.old_text) {
      const oldDiv = document.createElement("div");
      oldDiv.className = "audit-old";
      const oldLabel = document.createElement("span");
      oldLabel.className = "muted";
      oldLabel.textContent = "Old: ";
      oldDiv.append(oldLabel, document.createTextNode(entry.old_text));
      cell.appendChild(oldDiv);
    }
    if (entry.new_text) {
      const newDiv = document.createElement("div");
      newDiv.className = "audit-new";
      const newLabel = document.createElement("span");
      newLabel.className = "muted";
      newLabel.textContent = "New: ";
      newDiv.append(newLabel, document.createTextNode(entry.new_text));
      cell.appendChild(newDiv);
    }
    if (!entry.old_text && !entry.new_text) {
      const dash = document.createElement("span");
      dash.className = "muted";
      dash.textContent = "—";
      cell.appendChild(dash);
    }
  }

  function renderAuditLog(entries) {
    if (!auditBody) return;
    auditBody.textContent = "";
    if (auditCount) auditCount.textContent = String(entries.length);
    if (!entries.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 4;
      td.className = "muted";
      td.textContent = "No audit entries recorded for this tender yet.";
      tr.appendChild(td);
      auditBody.appendChild(tr);
      return;
    }
    for (const entry of entries) {
      const tr = document.createElement("tr");
      const timeTd = document.createElement("td");
      timeTd.className = "audit-time";
      timeTd.textContent = entry.created_at || "";
      const actionTd = document.createElement("td");
      const actionStrong = document.createElement("strong");
      actionStrong.textContent = entry.action || "";
      const actorDiv = document.createElement("div");
      actorDiv.className = "muted";
      actorDiv.textContent = entry.actor || "";
      actionTd.append(actionStrong, actorDiv);
      const entityTd = document.createElement("td");
      entityTd.textContent = `${entry.entity_type || ""}${entry.entity_id ? ` #${entry.entity_id}` : ""}`;
      const changeTd = document.createElement("td");
      changeTd.className = "audit-change";
      appendAuditChangeCell(changeTd, entry);
      tr.append(timeTd, actionTd, entityTd, changeTd);
      auditBody.appendChild(tr);
    }
  }

  async function refreshAuditLog() {
    if (!auditBody) return;
    try {
      const res = await fetch(`/api/tenders/${tenderId}/audit-log?limit=300`);
      const out = await res.json().catch(() => ({}));
      if (!res.ok) {
        announce(out.detail || `Could not load audit log (${res.status}).`);
        return;
      }
      renderAuditLog(out.entries || []);
    } catch {
      announce("Could not load audit log.");
    }
  }

  function renderBoqAudit(audit) {
    const box = document.getElementById("boq-audit-summary");
    if (!box || !audit) return;
    box.textContent = "";
    if (Number(audit.issue_count || 0) > 0) {
      const card = document.createElement("div");
      card.className = "card fit-card";
      const heading = document.createElement("strong");
      heading.textContent = `BOQ reconciliation issues (${audit.issue_count})`;
      const ul = document.createElement("ul");
      ul.className = "blocker-list";
      for (const issue of audit.issues || []) {
        const li = document.createElement("li");
        const sched = document.createElement("strong");
        sched.textContent = issue.schedule || "";
        li.append(sched, document.createTextNode(`: ${issue.detail || ""}`));
        ul.appendChild(li);
      }
      const summary = document.createElement("p");
      summary.className = "muted";
      summary.textContent =
        `${Number(audit.unreviewed_items || 0)} of ${Number(audit.total_items || 0)} item row(s) not marked OK.`;
      card.append(heading, ul, summary);
      box.appendChild(card);
    } else if (Number(audit.total_items || 0) > 0) {
      const summary = document.createElement("p");
      summary.className = "muted";
      summary.textContent =
        `BOQ checks: no arithmetic or total mismatches detected. ` +
        `${Number(audit.unreviewed_items || 0)} of ${Number(audit.total_items || 0)} item row(s) still unreviewed.`;
      box.appendChild(summary);
    }
  }

  const STATUS_LABELS = {
    has_conflicts: "Has Conflicts",
    needs_review: "Needs Review",
    verified: "Verified",
    pending: "Pending",
  };

  function updateReadiness(readiness) {
    if (!readiness) return;
    const panel = document.getElementById("readiness-panel");
    const badge = document.getElementById("readiness-badge");
    const summary = document.getElementById("readiness-summary");
    const blockersBox = document.getElementById("readiness-blockers");
    const hard = readiness.hard_blockers || [];
    const review = readiness.review_blockers || [];

    if (badge) {
      badge.textContent = readiness.ready ? "Ready to export" : (hard.length ? "Blocked" : "Needs review");
      badge.className = `badge ${readiness.ready ? "badge-verified" : (hard.length ? "badge-error" : "badge-warning")}`;
    }
    if (panel) {
      panel.dataset.ready = String(Boolean(readiness.ready));
      panel.classList.toggle("readiness-ready", Boolean(readiness.ready));
      panel.classList.toggle("readiness-blocked", hard.length > 0);
      panel.classList.toggle("readiness-review", !readiness.ready && hard.length === 0);
    }
    if (summary) {
      const total = Number(readiness.critical_total || 0);
      const missing = Number(readiness.critical_missing || 0);
      const unverified = Number(readiness.critical_unverified || 0);
      summary.textContent =
        `Critical fields ${total - missing - unverified}/${total} verified · ` +
        `${Number(readiness.open_errors || 0)} open error(s) · ` +
        `${Number(readiness.open_warnings || 0)} warning(s) · ` +
        `${Number(readiness.mandatory_pending || 0)} mandatory checklist pending · ` +
        `${Number(readiness.boq_unreviewed || 0)} BOQ row(s) unreviewed · ` +
        `${Number(readiness.boq_issues || 0)} BOQ issue(s)`;
    }
    const detailsSummary = document.getElementById("readiness-details-summary");
    if (detailsSummary) {
      detailsSummary.textContent = `View details (${hard.length} blocking · ${review.length} review item(s))`;
    }
    if (blockersBox) {
      blockersBox.textContent = "";
      const groups = [
        { items: hard, title: "Blocking items", hard: true },
        { items: review, title: "Review items", hard: false },
      ];
      let any = false;
      for (const g of groups) {
        if (!g.items.length) continue;
        any = true;
        const col = document.createElement("div");
        col.className = `blocker-col${g.hard ? " blocker-hard" : ""}`;
        const title = document.createElement("div");
        title.className = "blocker-title";
        if (!g.hard) title.style.color = "var(--warn)";
        title.textContent = `${g.title} (${g.items.length})`;
        const ul = document.createElement("ul");
        for (const b of g.items) {
          const li = document.createElement("li");
          const strong = document.createElement("strong");
          strong.textContent = b.title || "";
          const det = document.createElement("div");
          det.className = "muted";
          det.textContent = b.detail || "";
          li.appendChild(strong);
          li.appendChild(det);
          ul.appendChild(li);
        }
        col.appendChild(title);
        col.appendChild(ul);
        blockersBox.appendChild(col);
      }
      if (!any) {
        const ok = document.createElement("div");
        ok.className = "muted";
        ok.textContent = "No blocking items or open review items for this version.";
        blockersBox.appendChild(ok);
      }
    }
  }

  function updateReviewStatus(status, readiness) {
    if (status) {
      const topBadge = document.getElementById("review-status-badge");
      if (topBadge) {
        topBadge.textContent = STATUS_LABELS[status] || status;
        topBadge.className = `badge badge-${status}`;
      }
    }
    if (readiness) updateReadiness(readiness);
  }

  // --- Accessible Tabs (single-row, ArrowLeft/ArrowRight, hidden="until-found" + beforematch) ---
  const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
  const panels = Array.from(document.querySelectorAll('[role="tabpanel"]'));

  function selectTab(targetTab, { moveFocus = false } = {}) {
    for (const tab of tabs) {
      const selected = tab === targetTab;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
    }
    for (const panel of panels) {
      const match = panel.getAttribute("aria-labelledby") === targetTab.id;
      if (match) {
        panel.removeAttribute("hidden");
      } else {
        panel.setAttribute("hidden", "until-found");
      }
    }
    targetTab.scrollIntoView({ block: "nearest", inline: "nearest" });
    if (moveFocus) targetTab.focus();
    if (targetTab.id === "tab-audit") refreshAuditLog();
  }

  document.getElementById("audit-refresh-btn")?.addEventListener("click", refreshAuditLog);

  tabs.forEach((tab, idx) => {
    tab.addEventListener("click", () => selectTab(tab));
    tab.addEventListener("keydown", (e) => {
      if (e.key === "ArrowRight") {
        e.preventDefault();
        selectTab(tabs[(idx + 1) % tabs.length], { moveFocus: true });
      } else if (e.key === "ArrowLeft") {
        e.preventDefault();
        selectTab(tabs[(idx - 1 + tabs.length) % tabs.length], { moveFocus: true });
      }
    });
  });

  panels.forEach((panel) => {
    panel.addEventListener("beforematch", () => {
      const ownerId = panel.getAttribute("aria-labelledby");
      const ownerTab = tabs.find((t) => t.id === ownerId);
      if (ownerTab) selectTab(ownerTab);
    });
  });

  // --- PDF Page Viewer + BBox Highlighting ---
  const fileSelect = document.getElementById("pdf-file-select");
  const pageInput = document.getElementById("pdf-page-input");
  const pageTotalLabel = document.getElementById("pdf-page-total");
  const pageImg = document.getElementById("pdf-page-img");
  const bboxSvg = document.getElementById("pdf-bbox-svg");
  const prevBtn = document.getElementById("pdf-prev-btn");
  const nextBtn = document.getElementById("pdf-next-btn");
  const goBtn = document.getElementById("pdf-go-btn");
  const sectionPills = Array.from(document.querySelectorAll("[data-section-pill]"));

  let activeBbox = null;

  function renderBboxOverlay(widthPt, heightPt) {
    if (!bboxSvg) return;
    bboxSvg.setAttribute("viewBox", `0 0 ${widthPt} ${heightPt}`);
    bboxSvg.innerHTML = "";
    if (!activeBbox || activeBbox.length !== 4) return;
    const [x0, y0, x1, y1] = activeBbox;
    const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
    rect.setAttribute("x", String(x0));
    rect.setAttribute("y", String(y0));
    rect.setAttribute("width", String(Math.max(4, x1 - x0)));
    rect.setAttribute("height", String(Math.max(4, y1 - y0)));
    rect.setAttribute("class", "pdf-bbox-rect");
    bboxSvg.appendChild(rect);
  }

  function updateNavBoundaryButtons(pageNo, pageCount) {
    if (prevBtn) prevBtn.disabled = pageNo <= 1;
    if (nextBtn) nextBtn.disabled = pageNo >= pageCount;
  }

  function highlightSectionPill(sectionCode, fileId) {
    for (const pill of sectionPills) {
      const sameSection = pill.dataset.sectionPill === sectionCode;
      const sameFile = !pill.dataset.jumpFile || pill.dataset.jumpFile === String(fileId);
      pill.classList.toggle("section-pill-active", sameSection && sameFile);
    }
  }

  async function loadPdfPage(fileId, pageNo, bbox = null) {
    if (!fileId || !pageImg) return;
    activeBbox = bbox;
    const safePage = Math.max(1, Number(pageNo) || 1);
    if (fileSelect) fileSelect.value = String(fileId);
    if (pageInput) pageInput.value = String(safePage);

    pageImg.src = `/api/files/${fileId}/pages/${safePage}/image?dpi=140`;
    try {
      const res = await fetch(`/api/files/${fileId}/pages/${safePage}/text`);
      if (res.ok) {
        const meta = await res.json();
        if (pageTotalLabel) pageTotalLabel.textContent = `/ ${meta.page_count}`;
        if (pageInput) pageInput.max = String(meta.page_count);
        updateNavBoundaryButtons(safePage, Number(meta.page_count || 1));
        highlightSectionPill(meta.section_code || "", fileId);
        renderBboxOverlay(meta.width_pt, meta.height_pt);
      }
    } catch {
      updateNavBoundaryButtons(safePage, Number(pageInput?.max || 9999));
    }
  }

  if (fileSelect && pageInput && pageImg) {
    const initialFileId = fileSelect.value;
    if (initialFileId) {
      loadPdfPage(initialFileId, pageInput.value || 1);
    }

    prevBtn?.addEventListener("click", () => {
      const p = Math.max(1, Number(pageInput.value) - 1);
      loadPdfPage(fileSelect.value, p, null);
    });
    nextBtn?.addEventListener("click", () => {
      const maxP = Number(pageInput.max || 9999);
      const p = Math.min(maxP, Number(pageInput.value) + 1);
      loadPdfPage(fileSelect.value, p, null);
    });
    goBtn?.addEventListener("click", () => {
      loadPdfPage(fileSelect.value, pageInput.value, null);
    });
    fileSelect.addEventListener("change", () => {
      loadPdfPage(fileSelect.value, 1, null);
    });
  }

  // Click any "Jump to page" button (fields, qualification, BOQ, sections, alerts, search hits)
  document.addEventListener("click", (e) => {
    const jumpBtn = e.target.closest("[data-jump-page]");
    if (!jumpBtn) return;
    const fid = jumpBtn.dataset.jumpFile || fileSelect?.value;
    const pno = jumpBtn.dataset.jumpPage;
    let bbox = null;
    if (jumpBtn.dataset.jumpBbox) {
      try {
        bbox = JSON.parse(jumpBtn.dataset.jumpBbox);
      } catch {
        bbox = null;
      }
    }
    loadPdfPage(fid, pno, bbox);
  });

  // --- Add clickable page jump buttons inside Alerts & Conflicts text (e.g., "p.7", "Page 8") ---
  const defaultFileId = fileSelect?.value || "";
  for (const el of document.querySelectorAll("[data-alert-detail]")) {
    const text = el.textContent || "";
    const pageMatches = [...new Set([...text.matchAll(/\b(?:p\.|page\s*)(\d+)\b/gi)].map((m) => m[1]))];
    if (pageMatches.length && defaultFileId) {
      const bar = document.createElement("div");
      bar.style.display = "flex";
      bar.style.gap = "0.3rem";
      bar.style.marginTop = "0.35rem";
      bar.style.flexWrap = "wrap";
      for (const pno of pageMatches) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-sm";
        btn.dataset.jumpFile = defaultFileId;
        btn.dataset.jumpPage = pno;
        btn.textContent = `Jump to p.${pno}`;
        bar.appendChild(btn);
      }
      el.after(bar);
    }
  }

  // --- In-Tender FTS5 Search (safe DOM <mark> highlighting, no innerHTML) ---
  const ftsForm = document.getElementById("fts-search-form");
  const ftsInput = document.getElementById("fts-query-input");
  const ftsBox = document.getElementById("fts-results-box");

  function appendHighlightedSnippet(container, snippet) {
    const parts = String(snippet || "").split(/(\[[^\]]+\])/g);
    for (const part of parts) {
      if (part.startsWith("[") && part.endsWith("]") && part.length > 2) {
        const mark = document.createElement("mark");
        mark.className = "fts-hit";
        mark.textContent = part.slice(1, -1);
        container.appendChild(mark);
      } else if (part) {
        container.appendChild(document.createTextNode(part));
      }
    }
  }

  ftsForm?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const q = (ftsInput?.value || "").trim();
    if (!q || !ftsBox) return;
    const res = await fetch(`/api/tenders/${tenderId}/search?q=${encodeURIComponent(q)}`);
    if (!res.ok) return;
    const data = await res.json();
    ftsBox.hidden = false;
    ftsBox.innerHTML = "";
    if (!data.hits.length) {
      ftsBox.textContent = "No matching pages found.";
      return;
    }
    for (const hit of data.hits) {
      const row = document.createElement("div");
      row.style.marginBottom = "0.35rem";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-sm";
      btn.dataset.jumpFile = String(hit.file_id);
      btn.dataset.jumpPage = String(hit.page_no);
      btn.textContent = `p.${hit.page_no} (${hit.section_code || "OTHER"})`;
      const span = document.createElement("span");
      span.appendChild(document.createTextNode(" "));
      appendHighlightedSnippet(span, hit.snippet);
      row.appendChild(btn);
      row.appendChild(span);
      ftsBox.appendChild(row);
    }
  });

  // --- Save / Approve Extracted Field ---
  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-field-action]");
    if (!btn) return;
    const key = btn.dataset.fieldKey;
    const action = btn.dataset.fieldAction;
    const input =
      document.querySelector(`[data-field-input="${CSS.escape(key)}"]`) ||
      document.querySelector(`[data-missing-field-input="${CSS.escape(key)}"]`);
    const val = input ? input.value : null;

    setBusy(btn, true);
    try {
      const res = await fetch(`/api/tenders/${tenderId}/fields/${encodeURIComponent(key)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, value: val }),
      });
      const out = await res.json().catch(() => ({}));
      if (!res.ok) {
        announce(out.detail || `Could not save ${key} (${res.status}).`);
        return;
      }
      if (out.added) {
        announce(`Added ${key}. Reloading review workspace...`);
        window.location.reload();
        return;
      }
      const badge = document.querySelector(`[data-field-badge="${CSS.escape(key)}"]`);
      if (badge) {
        badge.textContent = out.status;
        badge.className = `badge badge-${String(out.status).toLowerCase()}`;
      }
      updateReviewStatus(out.review_status, out.readiness);
      announce(`Saved ${key} (${out.status}). Tender status: ${out.review_status}`);
      refreshAuditLog();
    } catch {
      announce(`Could not save ${key}. Check the server and try again.`);
    } finally {
      setBusy(btn, false);
    }
  });

  // --- Resolve Alert ---
  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-resolve-alert]");
    if (!btn) return;
    const alertId = btn.dataset.resolveAlert;
    const noteEl = document.querySelector(`[data-alert-note="${alertId}"]`);
    const note = noteEl ? noteEl.value : "";

    setBusy(btn, true);
    try {
      const res = await fetch(`/api/tenders/${tenderId}/alerts/${alertId}/resolve`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ resolved: true, resolution_note: note }),
      });
      const out = await res.json().catch(() => ({}));
      if (!res.ok) {
        announce(out.detail || `Could not resolve alert #${alertId} (${res.status}).`);
        setBusy(btn, false);
        return;
      }
      const row = document.getElementById(`alert-row-${alertId}`);
      if (row) row.style.opacity = "0.6";
      btn.disabled = true;
      btn.textContent = "Resolved";
      updateReviewStatus(out.review_status, out.readiness);
      announce(`Alert #${alertId} resolved. Tender status: ${out.review_status}`);
      refreshAuditLog();
    } catch {
      announce(`Could not resolve alert #${alertId}. Check the server and try again.`);
      setBusy(btn, false);
    }
  });

  // --- Save BOQ Row (supports both dynamic cells_json and legacy fixed columns) ---
  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-save-boq]");
    if (!btn) return;
    const itemId = btn.dataset.saveBoq;
    const cellInputs = Array.from(document.querySelectorAll(`[data-boq-cell="${itemId}"]`));
    const reviewed = document.querySelector(`[data-boq-rev="${itemId}"]`)?.checked;

    const payload = cellInputs.length
      ? { cells: cellInputs.map((el) => el.value), reviewed }
      : {
          description: document.querySelector(`[data-boq-desc="${itemId}"]`)?.value,
          unit: document.querySelector(`[data-boq-unit="${itemId}"]`)?.value,
          qty: document.querySelector(`[data-boq-qty="${itemId}"]`)?.value,
          reviewed,
        };

    setBusy(btn, true);
    try {
      const res = await fetch(`/api/tenders/${tenderId}/boq/${itemId}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const out = await res.json().catch(() => ({}));
      if (!res.ok) {
        announce(out.detail || `Could not save BOQ row #${itemId} (${res.status}).`);
        return;
      }
      updateReviewStatus(out.review_status, out.readiness);
      renderBoqAudit(out.boq_audit);
      announce(`Saved BOQ row #${itemId}. Tender status: ${out.review_status || "updated"}`);
      refreshAuditLog();
    } catch {
      announce(`Could not save BOQ row #${itemId}. Check the server and try again.`);
    } finally {
      setBusy(btn, false);
    }
  });

  // --- Update Checklist Status ---
  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-save-checklist]");
    if (!btn) return;
    const itemId = btn.dataset.saveChecklist;
    const sel = document.querySelector(`[data-checklist-select="${itemId}"]`);
    if (!sel) return;

    setBusy(btn, true);
    try {
      const res = await fetch(`/api/tenders/${tenderId}/checklist/${itemId}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: sel.value }),
      });
      const out = await res.json().catch(() => ({}));
      if (!res.ok) {
        announce(out.detail || `Could not update checklist item #${itemId} (${res.status}).`);
        return;
      }
      updateReviewStatus(out.review_status, out.readiness);
      announce(`Updated checklist item #${itemId} -> ${sel.value}`);
      refreshAuditLog();
    } catch {
      announce(`Could not update checklist item #${itemId}. Check the server and try again.`);
    } finally {
      setBusy(btn, false);
    }
  });
})();
