(() => {
  if (window.__redflagLoaded) return;
  window.__redflagLoaded = true;

  // Frontend only: the backend team is responsible for forwarding /analyze
  // requests to ODU's LLM endpoint. Never put an LLM API key here.
  const ANALYZE_URL = "http://127.0.0.1:5000/analyze";
  const MAX_TEXT_NODES_PER_SCAN = 50; // Bound LLM requests on large websites.
  const SKIP_TAGS = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TEXTAREA", "INPUT", "SELECT", "OPTION", "CODE", "PRE"]);
  const HIGHLIGHT_CLASSES = ".redflag-highlight, .biasstar-highlight, .signalwarning-highlight";
  const UI_SELECTOR = "#redflag-panel, #redflag-launcher, #redflag-trust";
  const CORNERS = ["top-left", "top-right", "bottom-left", "bottom-right"];

  let enabled = true;
  let selectionEnabled = true;
  let findings = [];
  let scanTimer;
  let scanning = false;
  let observer;
  let scanStatus = "Not scanned yet.";
  let latestExchange = null;
  let trustScore = null;
  let scanVersion = 0;
  let restartScan = false;
  let activeTab = "scan";
  let selectionResult = null; // { text, status, findings, reply } | null
  let selectionBusy = false;
  const responseCache = new Map();

  async function analyze(text) {
    // Reuse analysis for unchanged text (avoids repeated LLM requests on rescan).
    if (responseCache.has(text)) return responseCache.get(text);

    const response = await fetch(ANALYZE_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text })
    });
    if (!response.ok) throw new Error(`Analysis endpoint returned HTTP ${response.status}`);

    const result = await response.json();
    responseCache.set(text, result);
    if (responseCache.size > 200) responseCache.delete(responseCache.keys().next().value);
    return result;
  }

  // Handle a normal Flask JSON response or an LLM response wrapped in
  // {response: ...}, {result: ...}, {analysis: ...}, or OpenAI-style choices.
  function parseLLMJSON(value) {
    if (typeof value !== "string") return value;
    const trimmed = value.trim().replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/, "");
    try { return JSON.parse(trimmed); } catch { return value; }
  }

  function unwrapAnalysis(value) {
    let result = parseLLMJSON(value);
    for (let i = 0; i < 4; i++) {
      if (!result || typeof result !== "object" || Array.isArray(result)) break;
      const wrapped = result.choices?.[0]?.message?.content
        ?? result.result ?? result.data ?? result.response
        ?? (typeof result.analysis === "object" ? result.analysis : null)
        ?? result.output;
      if (wrapped == null) break;
      const next = parseLLMJSON(wrapped);
      if (next && typeof next === "object") result = next;
      else break; // Plain-text LLM output is displayed, not treated as a flag.
    }
    return result;
  }

  function extractFindings(serverReply) {
    const data = unwrapAnalysis(serverReply);
    const items = Array.isArray(data) ? data
      : Array.isArray(data?.findings) ? data.findings
        : Array.isArray(data?.flags) ? data.flags
          : Array.isArray(data?.results) ? data.results
            : Array.isArray(data?.claims) ? data.claims
              : data && (data.flagged === true || data.is_misinformation === true) ? [data]
                : data?.flagged === false || data?.is_misinformation === false ? [] : null;

    return items?.filter(item => item && typeof item === "object" && item.flagged !== false)
      .map(item => ({
        claim: String(item.matched_text ?? item.claim ?? item.phrase ?? item.quote ?? ""),
        pattern: typeof item.pattern === "string" ? item.pattern : "",
        label: String(item.label ?? item.category ?? item.classification ?? "Needs verification"),
        reason: String(item.reason ?? item.explanation ?? item.rationale ?? item.details ??
          "The analysis service marked this claim for verification."),
        flagtype: normalizeFlagType(item.flagtype ?? item.flag_type ?? item.type),
        sources: Array.isArray(item.sources)
          ? item.sources.filter(s => s && typeof s === "object")
          : [],
        unverified: item.unverified === true
      }));
  }

  function normalizeFlagType(type) {
    const name = String(type ?? "redflag").toLowerCase();
    if (name === "biasstar" || name === "bias") return "biasstar";
    if (name === "signal" || name === "warning") return "signal";
    return "redflag";
  }

  function displayResponse(reply) {
    // Prefer the human-readable LLM response when present; show JSON otherwise.
    const humanText = reply?.choices?.[0]?.message?.content
      ?? (typeof reply?.response === "string" ? reply.response : null)
      ?? (typeof reply?.output === "string" ? reply.output : null);
    const text = typeof reply === "string" ? reply
      : humanText != null ? humanText
        : JSON.stringify(reply, null, 2);
    return String(text ?? "(empty response)").slice(0, 5000);
  }

  // Only scan the main body of the article: prefer <article>/<main> containers
  // over the whole page so chrome like site headers doesn't get analyzed.
  function scanRoot() {
    return document.querySelector("article, main, [role='main']") || document.body;
  }

  // Boilerplate that lives inside article containers (datelines, bylines…).
  const BOILERPLATE_SELECTOR =
    "nav, header, footer, aside, form, time, .meta, [class*='meta'], " +
    "[class*='byline'], [class*='timestamp'], [class*='share'], " +
    "[class*='expected'], [data-rf-ignore]";

  function eligible(node) {
    const parent = node.parentElement;
    if (!parent || !node.nodeValue?.trim()) return false;
    if (SKIP_TAGS.has(parent.tagName)) return false;
    if (parent.closest(`${UI_SELECTOR}, ${HIGHLIGHT_CLASSES}`)) return false;
    if (parent.closest(BOILERPLATE_SELECTOR)) return false;
    if (parent.isContentEditable || parent.closest("[contenteditable='true']")) return false;
    if (node.nodeValue.trim().length < 12 || node.nodeValue.length > 1000) return false;
    return Boolean(parent.offsetParent || parent.getClientRects().length);
  }

  function clearHighlights() {
    document.querySelectorAll(HIGHLIGHT_CLASSES).forEach(span =>
      span.replaceWith(document.createTextNode(span.textContent)));
    document.body?.normalize();
    findings = [];
    updateUI();
  }

  function showFinding(node, finding) {
    const text = node.nodeValue;
    let index = -1;
    let matched = "";

    // The LLM can return an exact matched phrase. No regex is required.
    if (finding.claim) {
      index = text.toLowerCase().indexOf(finding.claim.toLowerCase());
      if (index >= 0) matched = text.slice(index, index + finding.claim.length);
    }

    // Preserve compatibility with the existing rule-based Flask response.
    if (index < 0 && finding.pattern) {
      try {
        const match = new RegExp(finding.pattern, "i").exec(text);
        if (match) { index = match.index; matched = match[0]; }
      } catch { /* Invalid regex from service: use full analyzed text. */ }
    }

    // The LLM may flag a passage without returning an exact phrase.
    // In that case highlight the analyzed text node instead of ignoring it.
    if (index < 0) { index = 0; matched = text; }

    const fragment = document.createDocumentFragment();
    if (index > 0) fragment.append(document.createTextNode(text.slice(0, index)));
    const span = document.createElement("span");
    span.className = finding.flagtype === "biasstar" ? "biasstar-highlight"
      : finding.flagtype === "signal" ? "signalwarning-highlight" : "redflag-highlight";
    span.textContent = matched;
    span.title = `${finding.label}: ${finding.reason}`;
    const findingIndex = findings.length;
    span.dataset.redflagIndex = String(findingIndex);
    span.addEventListener("click", () => openPanel(findingIndex));
    fragment.append(span);
    if (index + matched.length < text.length)
      fragment.append(document.createTextNode(text.slice(index + matched.length)));
    node.replaceWith(fragment);
    findings.push({ ...finding, claim: matched.trim() });
  }

  async function scanPage() {
    if (!enabled || !document.body || scanning) return findings.length;
    scanning = true;
    const version = scanVersion;
    let checked = 0;
    let flagged = 0;
    trustScore = null;
    observer?.disconnect();
    clearHighlights();
    scanStatus = "Sending page text for analysis…";
    latestExchange = null;
    updateUI();

    try {
      const walker = document.createTreeWalker(scanRoot(), NodeFilter.SHOW_TEXT);
      const nodes = [];
      while (walker.nextNode() && nodes.length < MAX_TEXT_NODES_PER_SCAN) {
        if (eligible(walker.currentNode)) nodes.push(walker.currentNode);
      }

      for (const node of nodes) {
        const input = node.nodeValue;

        // Show the request before waiting for the response.
        latestExchange = {
          query: input,
          reply: "Waiting for backend response..."
        };
        updateUI();

        console.log("RedFlag sending:", input);

        const serverReply = await analyze(input);

        console.log("RedFlag received:", serverReply);

        if (version !== scanVersion) return findings.length;
        const received = extractFindings(serverReply);
        if (received) {
          checked++;
          if (received.some(finding => finding.flagtype === "redflag")) flagged++;
        }
        // Show an actual request and response, preferring one with a finding.
        latestExchange = {
          query: input,
          reply: displayResponse(serverReply)
        };
        if (received?.length) {
          showFinding(node, received[0]);
          // Any extra results are still shown in the panel.
          for (const extra of received.slice(1)) {
            findings.push({ ...extra, claim: extra.claim || input.trim() });
          }
        }
        updateUI();
      }
      if (checked) trustScore = { checked, flagged };
      scanStatus = `Analysis complete (${nodes.length} text passages checked).`;
    } catch (error) {
      if (version === scanVersion) {
        scanStatus = `Analysis failed: ${error.message}`;
        console.error("RedFlag analysis request failed:", error);
      }
    } finally {
      scanning = false;
      if (enabled) observer?.observe(document.documentElement, { childList: true, subtree: true });
      updateUI();
      if (restartScan) {
        restartScan = false;
        if (enabled) scanPage();
      }
    }
    return findings.length;
  }

  function makeTrustBadge(savedCorner) {
    const badge = document.createElement("button");
    badge.id = "redflag-trust";
    badge.type = "button";
    badge.dataset.corner = CORNERS.includes(savedCorner) ? savedCorner : "top-right";
    let drag;
    let moved = false;

    function setCorner(corner) {
      badge.dataset.corner = corner;
      chrome.storage.local.set({ trustCorner: corner }).catch(() => {});
    }

    badge.addEventListener("pointerdown", event => {
      if (!event.isPrimary || event.button !== 0) return;
      const { left, top } = badge.getBoundingClientRect();
      drag = { id: event.pointerId, x: event.clientX, y: event.clientY, left, top };
      moved = false;
      badge.setPointerCapture(event.pointerId);
    });
    badge.addEventListener("pointermove", event => {
      if (event.pointerId !== drag?.id) return;
      const dx = event.clientX - drag.x;
      const dy = event.clientY - drag.y;
      if (!moved && Math.hypot(dx, dy) < 5) return;
      moved = true;
      badge.style.right = badge.style.bottom = "auto";
      badge.style.left = `${Math.max(0, Math.min(innerWidth - badge.offsetWidth, drag.left + dx))}px`;
      badge.style.top = `${Math.max(0, Math.min(innerHeight - badge.offsetHeight, drag.top + dy))}px`;
    });
    badge.addEventListener("pointerup", event => {
      if (event.pointerId !== drag?.id || !moved) return;
      const { left, top, width, height } = badge.getBoundingClientRect();
      const vertical = top + height / 2 < innerHeight / 2 ? "top" : "bottom";
      const horizontal = left + width / 2 < innerWidth / 2 ? "left" : "right";
      setCorner(`${vertical}-${horizontal}`);
    });
    badge.addEventListener("lostpointercapture", event => {
      if (event.pointerId !== drag?.id) return;
      drag = null;
      badge.style.left = badge.style.top = badge.style.right = badge.style.bottom = "";
    });
    badge.addEventListener("click", event => {
      if (!moved || event.detail === 0) openPanel();
    });
    badge.addEventListener("keydown", event => {
      let [vertical, horizontal] = badge.dataset.corner.split("-");
      switch (event.key) {
        case "ArrowUp": vertical = "top"; break;
        case "ArrowDown": vertical = "bottom"; break;
        case "ArrowLeft": horizontal = "left"; break;
        case "ArrowRight": horizontal = "right"; break;
        default: return;
      }
      event.preventDefault();
      setCorner(`${vertical}-${horizontal}`);
    });
    return badge;
  }

  function updateTrustBadge() {
    const badge = document.getElementById("redflag-trust");
    badge.hidden = !enabled;
    let grade = "–";
    let description = scanning && enabled ? "Scan in progress" : "Trust grade unavailable";
    let tone = "neutral";
    if (trustScore) {
      const { checked, flagged } = trustScore;
      const flaggedShare = flagged / checked;
      grade = flaggedShare <= 0.1 ? "A" : flaggedShare < 0.2 ? "B"
        : flaggedShare < 0.3 ? "C" : flaggedShare < 0.5 ? "D" : "F";
      tone = grade === "A" ? "low" : grade === "B" ? "medium" : "high";
      description = `Trust grade ${grade}. ${flagged} of ${checked} scanned passages flagged as potential misinformation`;
    }
    const label = `RedFlag. ${description}. Open scan results. Drag or use arrow keys to move.`;
    const display = `Trust ${grade}`;
    if (badge.textContent !== display) badge.textContent = display;
    badge.dataset.tone = tone;
    badge.title = label;
    badge.setAttribute("aria-label", label);
  }

  function makeUI(savedCorner) {
    if (document.getElementById("redflag-launcher")) return;
    const launcher = document.createElement("button");
    launcher.id = "redflag-launcher";
    launcher.type = "button";
    launcher.setAttribute("aria-label", "Open RedFlag results");
    launcher.innerHTML = `<span aria-hidden="true">⚑</span><span>RedFlag</span><span class="rf-count">0</span>`;
    launcher.addEventListener("click", () => openPanel());

    const panel = document.createElement("aside");
    panel.id = "redflag-panel";
    panel.setAttribute("aria-label", "RedFlag scan results");
    panel.innerHTML = `
      <div class="rf-panel-head"><div class="rf-brand"><span aria-hidden="true">⚑</span> RedFlag</div><button class="rf-close" aria-label="Close results">×</button></div>
      <div class="rf-tabs" role="tablist">
        <button class="rf-tab" role="tab" data-tab="scan" type="button">Page Scan</button>
        <button class="rf-tab" role="tab" data-tab="selection" type="button">Selection</button>
      </div>
      <div class="rf-pane" data-pane="scan">
        <div class="rf-summary"></div>
        <section class="rf-exchange" aria-label="Example analysis request and response">
          <h3>Example analysis request and response</h3>
          <strong>Text sent to backend</strong><pre class="rf-query">No request yet.</pre>
          <strong>Response received</strong><pre class="rf-response">No response yet.</pre>
          <p class="rf-scan-status" role="status"></p>
        </section>
        <div class="rf-list"></div>
      </div>
      <div class="rf-pane" data-pane="selection">
        <div class="rf-selection" aria-live="polite"></div>
      </div>
      <div class="rf-disclaimer">Demo screening only. A flag means “verify this claim,” not an automatic final verdict.</div>`;
    panel.querySelector(".rf-close").addEventListener("click", () => panel.classList.remove("rf-open"));
    panel.querySelectorAll(".rf-tab").forEach(tab =>
      tab.addEventListener("click", () => { activeTab = tab.dataset.tab; updateUI(); }));
    document.documentElement.append(panel, launcher, makeTrustBadge(savedCorner));
    updateUI();
  }

  function openPanel(index) {
    const panel = document.getElementById("redflag-panel");
    if (Number.isInteger(index)) activeTab = "scan";
    panel?.classList.add("rf-open");
    updateUI();
    if (Number.isInteger(index)) {
      panel?.querySelectorAll(".rf-item, .bs-item, .sw-item")[index]
        ?.scrollIntoView({ block: "nearest" });
    }
  }

  // Right-click "Analyze with RedFlag": send the highlighted text to /analyze
  // and show the result in the panel's Selection tab.
  async function analyzeSelection() {
    const text = window.getSelection()?.toString().trim() ?? "";
    if (!text) return 0;
    selectionResult = { text, status: "Analyzing selection…", findings: [], reply: null };
    selectionBusy = true;
    activeTab = "selection";
    openPanel();
    try {
      const serverReply = await analyze(text);
      selectionResult.findings = extractFindings(serverReply);
      selectionResult.reply = displayResponse(serverReply);
      selectionResult.status = selectionResult.findings.length
        ? `${selectionResult.findings.length} claim${selectionResult.findings.length === 1 ? "" : "s"} may need verification.`
        : "No claims were flagged in the selected text.";
    } catch (error) {
      selectionResult.status = `Analysis failed: ${error.message}`;
      console.error("RedFlag selection analysis failed:", error);
    } finally {
      selectionBusy = false;
      updateUI();
    }
    return selectionResult.findings.length;
  }

  function selectionPaneHTML() {
    if (!selectionEnabled)
      return `<div class="rf-empty">Selection analysis is off. Enable it in the RedFlag extension popup.</div>`;
    if (!selectionResult)
      return `<div class="rf-empty">Highlight text on the page, right-click, and choose “Analyze with RedFlag”.</div>`;
    const items = selectionResult.findings.length
      ? selectionResult.findings.map(item => {
        const itemClass = item.flagtype === "biasstar" ? "bs" : item.flagtype === "signal" ? "sw" : "rf";
        const sources = Array.isArray(item.sources) && item.sources.length
          ? `<div class="rf-sources">${item.sources
            .filter(s => s && typeof s.url === "string" && /^https?:\/\//i.test(s.url))
            .map(s => `<a href="${escapeHTML(s.url)}" target="_blank" rel="noopener noreferrer">${escapeHTML(s.name || "Source")}</a>`)
            .join("<span aria-hidden=\"true\"> · </span>")}</div>`
          : "";
        const unverified = item.unverified
          ? `<div class="rf-unverified">Claim cannot be verified by reliable source</div>` : "";
        return `<article class="${itemClass}-item"><div class="${itemClass}-item-title">${escapeHTML(item.label)}</div><div class="rf-claim">“${escapeHTML(item.claim)}”</div><div class="rf-reason">${escapeHTML(item.reason)}</div>${sources}${unverified}</article>`;
      }).join("")
      : "";
    return `
      <div class="rf-selection-quote">“${escapeHTML(selectionResult.text.slice(0, 1000))}${selectionResult.text.length > 1000 ? "…" : ""}”</div>
      <p class="rf-scan-status" role="status">${escapeHTML(selectionResult.status)}</p>
      ${items}`;
  }

  function updateUI() {
    const launcher = document.getElementById("redflag-launcher");
    const panel = document.getElementById("redflag-panel");
    if (!launcher || !panel) return;
    updateTrustBadge();
    launcher.style.display = enabled ? "flex" : "none";
    if (!enabled) panel.classList.remove("rf-open");
    launcher.querySelector(".rf-count").textContent = String(findings.length);

    // Tab/pane visibility.
    panel.querySelectorAll(".rf-tab").forEach(tab => {
      const active = tab.dataset.tab === activeTab;
      tab.classList.toggle("rf-tab-active", active);
      tab.setAttribute("aria-selected", String(active));
    });
    panel.querySelectorAll(".rf-pane").forEach(pane => {
      pane.style.display = pane.dataset.pane === activeTab ? "" : "none";
    });
    panel.querySelector(".rf-selection").innerHTML = selectionPaneHTML();

    panel.querySelector(".rf-summary").textContent = findings.length
      ? `${findings.length} claim${findings.length === 1 ? "" : "s"} may need verification on this page.`
      : scanning ? "Analyzing visible page text…" : "No claims were flagged by the analysis response.";

    panel.querySelector(".rf-list").innerHTML = findings.length
      ? findings.map((item, index) => {
        const itemClass = item.flagtype === "biasstar" ? "bs" : item.flagtype === "signal" ? "sw" : "rf";
        const sources = Array.isArray(item.sources) && item.sources.length
          ? `<div class="rf-sources">${item.sources
            .filter(s => s && typeof s.url === "string" && /^https?:\/\//i.test(s.url))
            .map(s => `<a href="${escapeHTML(s.url)}" target="_blank" rel="noopener noreferrer">${escapeHTML(s.name || "Source")}</a>`)
            .join("<span aria-hidden=\"true\"> · </span>")}</div>`
          : "";
        const unverified = item.unverified
          ? `<div class="rf-unverified">Claim cannot be verified by reliable source</div>` : "";
        return `<article class="${itemClass}-item" data-index="${index}"><div class="${itemClass}-item-title">${escapeHTML(item.label)}</div><div class="rf-claim">“${escapeHTML(item.claim)}”</div><div class="rf-reason">${escapeHTML(item.reason)}</div>${sources}${unverified}</article>`;
      }).join("")
      : `<div class="rf-empty">Results returned by the analysis service appear here.</div>`;

    panel.querySelector(".rf-query").textContent = latestExchange?.query ?? "No request yet.";
    panel.querySelector(".rf-response").textContent = latestExchange?.reply ?? "No response yet.";
    panel.querySelector(".rf-scan-status").textContent = scanStatus;
    chrome.runtime.sendMessage({ type: "REDFLAG_BADGE", count: findings.length }).catch(() => { });
  }

  function escapeHTML(value) {
    return String(value).replace(/[&<>"']/g,
      char => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]));
  }

  function scheduleScan() {
    if (!enabled) return;
    clearTimeout(scanTimer);
    scanTimer = setTimeout(scanPage, 700);
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (message.type === "REDFLAG_SCAN") {
      scanPage().then(count => sendResponse({ count, status: scanStatus }));
      return true; // Asynchronous response after the scan finishes.
    }
    if (message.type === "REDFLAG_SET_ENABLED") {
      enabled = Boolean(message.enabled);
      if (enabled) {
        if (scanning) restartScan = true;
        else scanPage();
      } else {
        scanVersion++;
        trustScore = null;
        scanStatus = "Protection is off.";
        clearHighlights();
      }
      sendResponse({ enabled, count: findings.length });
      return false;
    }
    if (message.type === "REDFLAG_STATUS") {
      sendResponse({ enabled, count: findings.length, scanning, status: scanStatus });
      return false;
    }
    if (message.type === "REDFLAG_ANALYZE_SELECTION") {
      analyzeSelection().then(count => sendResponse({ count, status: selectionResult?.status ?? "" }));
      return true; // Asynchronous response after the analysis finishes.
    }
    if (message.type === "REDFLAG_SET_SELECTION_ENABLED") {
      selectionEnabled = Boolean(message.enabled);
      if (!selectionEnabled) {
        selectionResult = null;
        if (activeTab === "selection") activeTab = "scan";
      }
      updateUI();
      sendResponse({ selectionEnabled });
      return false;
    }
  });

  chrome.storage.local.get({ enabled: true, autoScan: true, trustCorner: "top-right", selectionAnalysis: true }).then(settings => {
    enabled = settings.enabled;
    selectionEnabled = settings.selectionAnalysis;
    makeUI(settings.trustCorner);
    if (enabled && settings.autoScan) scanPage();
  });

  observer = new MutationObserver(mutations => {
    if (!scanning && mutations.some(m =>
      !m.target.closest?.(UI_SELECTOR))) scheduleScan();
  });
  if (document.documentElement)
    observer.observe(document.documentElement, { childList: true, subtree: true });
})();
