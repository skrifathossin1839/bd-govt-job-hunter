(() => {
  "use strict";

  const JOBS_URL = "../data/jobs.json";
  const LAST_RUN_URL = "../data/last_run.json";
  const CONFIG_URL = "../config/requirements.json";

  const KNOWN_DISTRICTS = [
    "ঢাকা", "গাজীপুর", "নারায়ণগঞ্জ", "মুন্সীগঞ্জ", "নরসিংদী", "মানিকগঞ্জ", "ফরিদপুর",
    "গোপালগঞ্জ", "মাদারীপুর", "রাজবাড়ী", "শরীয়তপুর", "টাঙ্গাইল", "কিশোরগঞ্জ",
    "ময়মনসিংহ", "জামালপুর", "নেত্রকোণা", "শেরপুর",
    "চট্টগ্রাম", "কক্সবাজার", "কুমিল্লা", "ব্রাহ্মণবাড়িয়া", "চাঁদপুর", "ফেনী",
    "লক্ষ্মীপুর", "নোয়াখালী", "রাঙ্গামাটি", "খাগড়াছড়ি", "বান্দরবান",
    "রাজশাহী", "বগুড়া", "জয়পুরহাট", "নওগাঁ", "নাটোর", "চাঁপাইনবাবগঞ্জ", "পাবনা", "সিরাজগঞ্জ",
    "খুলনা", "বাগেরহাট", "সাতক্ষীরা", "যশোর", "ঝিনাইদহ", "মাগুরা", "নড়াইল", "কুষ্টিয়া", "চুয়াডাঙ্গা", "মেহেরপুর",
    "বরিশাল", "বরগুনা", "ভোলা", "ঝালকাঠি", "পটুয়াখালী", "পিরোজপুর",
    "সিলেট", "হবিগঞ্জ", "মৌলভীবাজার", "সুনামগঞ্জ",
    "রংপুর", "দিনাজপুর", "গাইবান্ধা", "কুড়িগ্রাম", "লালমনিরহাট", "নীলফামারী", "পঞ্চগড়", "ঠাকুরগাঁও",
  ];

  const ELIGIBILITY_LABELS = {
    eligible: "যোগ্য",
    conditional: "যাচাই করুন",
    unknown: "যাচাই করুন",
    not_eligible: "প্রযোজ্য নয়",
  };

  const SCOPE_LABELS = {
    all_districts: "সকল জেলা",
    specific_districts: "নির্দিষ্ট জেলা",
    conditional_upazila: "উপজেলা/শর্তসাপেক্ষ",
  };

  const state = {
    circulars: [],
    lastRun: null,
    config: {
      home_district: "",
      home_upazila: "",
      filter_mode: "highlight",
    },
    areaMode: "all", // "all" | "eligible"
    activeTab: "active",
    search: "",
    selectedDistrict: "",
  };

  const els = {
    lastChecked: document.getElementById("stat-last-checked"),
    newPdfs: document.getElementById("stat-new-pdfs"),
    activePosts: document.getElementById("stat-active-posts"),
    loadAlert: document.getElementById("load-alert"),
    areaRadios: Array.from(document.querySelectorAll('input[name="area-mode"]')),
    areaStatusNote: document.getElementById("area-status-note"),
    searchInput: document.getElementById("search-input"),
    districtFilter: document.getElementById("district-filter"),
    clearBtn: document.getElementById("clear-filters"),
    summary: document.getElementById("results-summary"),
    footerMeta: document.getElementById("footer-run-meta"),
    tabs: Array.from(document.querySelectorAll('[role="tab"]')),
    panels: {
      active: document.getElementById("panel-active"),
      skipped: document.getElementById("panel-skipped"),
      expired: document.getElementById("panel-expired"),
    },
    counts: {
      active: document.getElementById("count-active"),
      skipped: document.getElementById("count-skipped"),
      expired: document.getElementById("count-expired"),
    },
    lists: {
      active: document.getElementById("list-active"),
      skipped: document.getElementById("list-skipped"),
      expired: document.getElementById("list-expired"),
    },
  };

  function safeHttpUrl(url) {
    if (!url || typeof url !== "string") return null;
    try {
      const parsed = new URL(url.trim());
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        return parsed.href;
      }
      return null;
    } catch {
      return null;
    }
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  // Normalize Bengali spelling variants (e.g. য/য়, র/ড়) for reliable matching
  function normalizeBn(value) {
    return String(value || "")
      .normalize("NFC")
      .toLowerCase()
      .replace(/য়/g, "য়")
      .replace(/ড়/g, "ড়")
      .replace(/ঢ়/g, "ঢ়")
      .replace(/\s+/g, " ")
      .trim();
  }

  function formatDateTime(iso) {
    if (!iso) return "Never run yet";
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return iso;
    try {
      return new Intl.DateTimeFormat("en-GB", {
        timeZone: "Asia/Dhaka",
        dateStyle: "medium",
        timeStyle: "short",
      }).format(dt) + " BST";
    } catch {
      return dt.toLocaleString();
    }
  }

  function parseDeadlineMs(entry) {
    if (!entry.deadline_iso) return Number.POSITIVE_INFINITY;
    const ms = Date.parse(entry.deadline_iso);
    return Number.isNaN(ms) ? Number.POSITIVE_INFINITY : ms;
  }

  function isEntryExpired(entry) {
    if (entry.status === "expired") return true;
    const ms = parseDeadlineMs(entry);
    if (Number.isFinite(ms)) return ms < Date.now();
    return false;
  }

  function getActiveArea() {
    if (state.selectedDistrict) {
      return {
        district: state.selectedDistrict,
        upazila:
          normalizeBn(state.selectedDistrict) === normalizeBn(state.config.home_district)
            ? (state.config.home_upazila || "")
            : "",
        source: "dropdown",
      };
    }
    return {
      district: state.config.home_district || "",
      upazila: state.config.home_upazila || "",
      source: state.config.home_district ? "config" : "none",
    };
  }

  function evaluateUnitForArea(unit, area) {
    const scope = unit.scope || "specific_districts";
    const raw = normalizeBn(unit.eligible_districts_raw || "");
    const district = normalizeBn(area.district);
    const upazila = normalizeBn(area.upazila);

    // If user overrode district in dropdown (or config didn't pre-evaluate), compute conservatively
    if (area.source === "dropdown") {
      if (scope === "all_districts" || raw.includes("সকল জেলা") || raw.includes("all district")) {
        if (raw.includes("ব্যতীত")) {
          return {
            status: "conditional",
            note: "সকল জেলা হলেও ব্যতিক্রম শর্ত আছে — PDF দেখে যাচাই করুন",
          };
        }
        return { status: "eligible", note: unit.eligibility_note || "সকল জেলা প্রযোজ্য" };
      }
      if (!raw) {
        return { status: "unknown", note: "জেলার তথ্য অস্পষ্ট — PDF দেখে যাচাই করুন" };
      }
      const hasDistrict = raw.includes(district);
      const hasConditional =
        scope === "conditional_upazila" || raw.includes("ব্যতীত") || raw.includes("জেলাধীন");
      if (!hasDistrict) {
        return { status: "not_eligible", note: `${area.district} জেলা এই ইউনিটে উল্লেখ নেই` };
      }
      if (hasConditional) {
        if (upazila && raw.includes(upazila) && !raw.includes("ব্যতীত")) {
          return { status: "eligible", note: `${area.district} জেলার ${area.upazila} উপজেলা অন্তর্ভুক্ত` };
        }
        return {
          status: "conditional",
          note: `${area.district} জেলায় উপজেলা/ব্যতীত শর্ত রয়েছে — PDF দেখে যাচাই করুন`,
        };
      }
      return { status: "eligible", note: `${area.district} জেলা অন্তর্ভুক্ত` };
    }

    // Use Gemini's unit-level classification when matching config (default safe fallback)
    const valid = new Set(["eligible", "conditional", "not_eligible", "unknown"]);
    const status = valid.has(unit.user_eligibility)
      ? unit.user_eligibility
      : scope === "all_districts"
        ? "eligible"
        : "unknown";
    return { status, note: unit.eligibility_note || "" };
  }

  function evaluatePostEligibility(item, area) {
    const units = Array.isArray(item.eligible_units) ? item.eligible_units : [];
    if (units.length > 0) {
      const evaluated = units.map((u) => {
        const res = evaluateUnitForArea(u, area);
        return { ...u, _status: res.status, _note: res.note };
      });
      const statuses = evaluated.map((u) => u._status);
      let overall = "not_eligible";
      if (statuses.includes("eligible")) overall = "eligible";
      else if (statuses.includes("conditional")) overall = "conditional";
      else if (statuses.includes("unknown")) overall = "unknown";
      return { overall, units: evaluated };
    }

    // Fallback for posts without eligible_units breakdown
    const summaryRaw = normalizeBn(item.eligible_districts_summary || "");
    const district = normalizeBn(area.district);
    if (!district) {
      if (summaryRaw.includes("সকল জেলা") || summaryRaw.includes("all district")) {
        return { overall: "eligible", units: [] };
      }
      return { overall: "unknown", units: [] };
    }
    if (summaryRaw.includes("সকল জেলা") || summaryRaw.includes("all district")) {
      return {
        overall: summaryRaw.includes("ব্যতীত") ? "conditional" : "eligible",
        units: [],
      };
    }
    if (summaryRaw.includes(district)) {
      const hasCond = summaryRaw.includes("ব্যতীত") || summaryRaw.includes("জেলাধীন");
      return { overall: hasCond ? "conditional" : "eligible", units: [] };
    }
    return { overall: summaryRaw ? "not_eligible" : "unknown", units: [] };
  }

  function badgeClass(status) {
    if (status === "eligible") return "elig-badge elig-eligible";
    if (status === "not_eligible") return "elig-badge elig-not_eligible";
    return "elig-badge elig-conditional";
  }

  function badgeLabel(status) {
    return ELIGIBILITY_LABELS[status] || "যাচাই করুন";
  }

  function matchesSearch(item) {
    const q = normalizeBn(state.search);
    if (!q) return true;
    const unitText = (item.eligible_units || [])
      .map((u) => `${u.unit_name || ""} ${u.eligible_districts_raw || ""} ${u.eligibility_note || ""}`)
      .join(" ");
    const haystack = normalizeBn(
      [
        item.organization,
        item.post_title,
        item.serial_no,
        item.education_exact_text,
        item.eligible_districts_summary,
        item.other_conditions,
        item.skip_reason,
        item.grade_and_scale,
        unitText,
      ].join(" ")
    );
    return haystack.includes(q);
  }

  function flattenPosts() {
    const active = [];
    const expired = [];
    const skipped = [];

    for (const circ of state.circulars) {
      const exp = isEntryExpired(circ);
      const common = {
        circularId: circ.id || "",
        organization: circ.organization || "Unknown Organization",
        apply_url: safeHttpUrl(circ.apply_url),
        pdf_url: safeHttpUrl(circ.pdf_url),
        job_page_url: safeHttpUrl(circ.job_page_url),
        application_start: circ.application_start || "",
        application_end: circ.application_end || "",
        deadline_iso: circ.deadline_iso || "",
        deadlineMs: parseDeadlineMs(circ),
        discovered_at: circ.discovered_at || "",
        expired: exp,
      };

      for (const post of circ.shortlisted_posts || []) {
        const record = { ...common, ...post };
        if (exp) expired.push(record);
        else active.push(record);
      }

      for (const skip of circ.skipped_near_matches || []) {
        skipped.push({ ...common, ...skip });
      }
    }

    active.sort((a, b) => a.deadlineMs - b.deadlineMs);
    expired.sort((a, b) => b.deadlineMs - a.deadlineMs);
    skipped.sort((a, b) => a.deadlineMs - b.deadlineMs);

    return { active, skipped, expired };
  }

  function buildDistrictDropdown() {
    const current = state.selectedDistrict;
    els.districtFilter.textContent = "";

    const defaultLabel = state.config.home_district
      ? `My config (${state.config.home_district}${state.config.home_upazila ? `, ${state.config.home_upazila}` : ""})`
      : "Use config / all districts";
    const defaultOpt = el("option", "", defaultLabel);
    defaultOpt.value = "";
    els.districtFilter.appendChild(defaultOpt);

    for (const dist of KNOWN_DISTRICTS) {
      const opt = el("option", "", dist);
      opt.value = dist;
      els.districtFilter.appendChild(opt);
    }
    if (current) els.districtFilter.value = current;
  }

  function updateAreaStatusNote(area) {
    if (area.district) {
      const up = area.upazila ? ` (${area.upazila})` : "";
      const src = area.source === "config" ? "from config/requirements.json" : "selected override";
      els.areaStatusNote.textContent = `Checking eligibility for: ${area.district}${up} (${src}). Conditional rows always remain visible for verification.`;
    } else {
      els.areaStatusNote.textContent =
        "No home_district set in config/requirements.json — pick a district below or edit config to check area eligibility.";
    }
  }

  function buildDetailRow(label, value) {
    const wrap = el("div", "detail-row");
    wrap.appendChild(el("dt", "", label));
    wrap.appendChild(el("dd", "", value || "Not specified"));
    return wrap;
  }

  function buildUnitsBreakdown(units) {
    if (!units || units.length === 0) return null;
    const details = el("details", "units-details");
    const summary = el("summary", "", `Unit / Office breakdown (${units.length})`);
    details.appendChild(summary);

    const list = el("ul", "unit-list");
    for (const u of units) {
      const li = el("li", "unit-row");
      const head = el("div", "unit-row-head");
      head.appendChild(el("span", "unit-name", u.unit_name || "Unit / Office"));

      const meta = el("div", "unit-meta");
      if (u.vacancies) meta.appendChild(el("span", "scope-pill", `পদ: ${u.vacancies}`));
      if (u.scope) meta.appendChild(el("span", "scope-pill", SCOPE_LABELS[u.scope] || u.scope));
      meta.appendChild(el("span", badgeClass(u._status), badgeLabel(u._status)));
      head.appendChild(meta);
      li.appendChild(head);

      if (u.eligible_districts_raw) {
        li.appendChild(el("p", "unit-raw", u.eligible_districts_raw));
      }
      if (u._note) {
        li.appendChild(el("p", "unit-note", u._note));
      }
      list.appendChild(li);
    }
    details.appendChild(list);
    return details;
  }

  function buildActions(item) {
    const bar = el("div", "card-actions");
    if (item.pdf_url) {
      const pdfLink = el("a", "btn btn-primary", "Open PDF");
      pdfLink.href = item.pdf_url;
      pdfLink.target = "_blank";
      pdfLink.rel = "noopener noreferrer";
      bar.appendChild(pdfLink);
    }
    if (item.apply_url) {
      const applyLink = el("a", "btn btn-secondary", "Apply Online");
      applyLink.href = item.apply_url;
      applyLink.target = "_blank";
      applyLink.rel = "noopener noreferrer";
      bar.appendChild(applyLink);
    }
    if (item.job_page_url) {
      const pageLink = el("a", "btn btn-ghost", "Job Page");
      pageLink.href = item.job_page_url;
      pageLink.target = "_blank";
      pageLink.rel = "noopener noreferrer";
      bar.appendChild(pageLink);
    }
    return bar;
  }

  function renderShortlistedCard(item) {
    const eligStatus = item._elig.overall;
    const statusCls =
      eligStatus === "eligible"
        ? "is-eligible"
        : eligStatus === "not_eligible"
          ? "is-not-eligible"
          : "is-conditional";

    const card = el("article", `job-card ${statusCls}${item.expired ? " is-expired" : ""}`);

    const top = el("div", "card-top");
    top.appendChild(el("p", "card-org", item.organization));
    const badges = el("div", "card-badges");
    badges.appendChild(el("span", badgeClass(eligStatus), badgeLabel(eligStatus)));
    badges.appendChild(el("span", "serial-badge", `ক্রমিক নং: ${item.serial_no || "—"}`));
    top.appendChild(badges);
    card.appendChild(top);

    card.appendChild(el("h3", "card-title", item.post_title || "Untitled Post"));

    const pills = el("div", "meta-pills");
    if (item.grade_and_scale) {
      pills.appendChild(el("span", "pill", item.grade_and_scale));
    }
    if (item.total_vacancies !== undefined && item.total_vacancies !== "") {
      pills.appendChild(el("span", "pill", `Vacancies: ${item.total_vacancies}`));
    }
    const deadlineText = item.deadline_iso
      ? formatDateTime(item.deadline_iso)
      : item.application_end || "Check PDF";
    pills.appendChild(
      el(
        "span",
        `pill ${item.expired ? "pill-expired" : "pill-deadline"}`,
        `${item.expired ? "Expired: " : "Deadline: "}${deadlineText}`
      )
    );
    card.appendChild(pills);

    const dl = el("dl", "detail-list");
    dl.appendChild(buildDetailRow("Education (from PDF)", item.education_exact_text));
    dl.appendChild(buildDetailRow("Eligible Districts / Offices", item.eligible_districts_summary));
    if (item.other_conditions && item.other_conditions !== "None") {
      dl.appendChild(buildDetailRow("Other Conditions", item.other_conditions));
    }
    if (item.matched_rule) {
      dl.appendChild(buildDetailRow("Match Reason", item.matched_rule));
    }
    card.appendChild(dl);

    const breakdown = buildUnitsBreakdown(item._elig.units);
    if (breakdown) card.appendChild(breakdown);

    card.appendChild(buildActions(item));
    return card;
  }

  function renderSkippedCard(item) {
    const card = el("article", "job-card is-skipped");

    const top = el("div", "card-top");
    top.appendChild(el("p", "card-org", item.organization));
    top.appendChild(el("span", "serial-badge", `ক্রমিক নং: ${item.serial_no || "—"}`));
    card.appendChild(top);

    card.appendChild(el("h3", "card-title", item.post_title || "Untitled Post"));

    const pills = el("div", "meta-pills");
    const deadlineText = item.deadline_iso
      ? formatDateTime(item.deadline_iso)
      : item.application_end || "Check PDF";
    pills.appendChild(
      el(
        "span",
        `pill ${item.expired ? "pill-expired" : "pill-deadline"}`,
        `${item.expired ? "Expired: " : "Deadline: "}${deadlineText}`
      )
    );
    card.appendChild(pills);

    card.appendChild(
      el("p", "skip-reason", `Skipped: ${item.skip_reason || "Did not meet filter criteria"}`)
    );
    card.appendChild(buildActions(item));
    return card;
  }

  function renderEmptyState(container, title, body) {
    const box = el("div", "empty-state");
    box.appendChild(el("h2", "", title));
    box.appendChild(el("p", "", body));
    container.appendChild(box);
  }

  function renderStatusBar(activeCount) {
    const run = state.lastRun;
    els.lastChecked.textContent = run ? formatDateTime(run.last_checked) : "Not run yet";
    els.newPdfs.textContent = run ? String(run.unique_new_pdfs_scanned ?? 0) : "0";
    els.activePosts.textContent = String(activeCount);

    if (run && run.last_checked) {
      const errCount = Array.isArray(run.errors) ? run.errors.length : 0;
      els.footerMeta.textContent =
        `Last run: mode=${run.mode || "?"}, listed=${run.jobs_listed ?? 0}, ` +
        `cached_skipped=${run.pdfs_skipped_cached ?? 0}, errors=${errCount}`;
    } else {
      els.footerMeta.textContent = "Run scraper/main.py --mode backfill to perform your first live scan.";
    }
  }

  function filterShortlisted(items, area) {
    const withElig = items.map((item) => ({ ...item, _elig: evaluatePostEligibility(item, area) }));
    return withElig.filter((item) => {
      if (!matchesSearch(item)) return false;
      // In "Eligible for My Area" mode, keep eligible + conditional + unknown; NEVER hide conditional!
      if (state.areaMode === "eligible" && item._elig.overall === "not_eligible") {
        return false;
      }
      return true;
    });
  }

  function render() {
    const area = getActiveArea();
    updateAreaStatusNote(area);

    const { active, skipped, expired } = flattenPosts();
    renderStatusBar(active.length);

    const activeFiltered = filterShortlisted(active, area);
    const expiredFiltered = filterShortlisted(expired, area);
    const skippedFiltered = skipped.filter(matchesSearch);

    els.counts.active.textContent = String(activeFiltered.length);
    els.counts.skipped.textContent = String(skippedFiltered.length);
    els.counts.expired.textContent = String(expiredFiltered.length);

    els.lists.active.textContent = "";
    if (activeFiltered.length === 0) {
      renderEmptyState(
        els.lists.active,
        state.circulars.length === 0 ? "No circular data yet" : "No matching active posts",
        state.circulars.length === 0
          ? "Run `python scraper/main.py --mode backfill` (with GEMINI_API_KEY in .env) or trigger the GitHub Actions workflow to populate live circulars."
          : state.areaMode === "eligible"
            ? "No active posts matched your area filter — switch to 'All Matching Jobs' to review all SSC circulars."
            : "Try clearing your search or district filter to see all active shortlisted posts."
      );
    } else {
      for (const item of activeFiltered) {
        els.lists.active.appendChild(renderShortlistedCard(item));
      }
    }

    els.lists.skipped.textContent = "";
    if (skippedFiltered.length === 0) {
      renderEmptyState(
        els.lists.skipped,
        "No skipped near-matches",
        "Posts that match SSC wording but require prior experience or extra prerequisites will appear here."
      );
    } else {
      for (const item of skippedFiltered) {
        els.lists.skipped.appendChild(renderSkippedCard(item));
      }
    }

    els.lists.expired.textContent = "";
    if (expiredFiltered.length === 0) {
      renderEmptyState(
        els.lists.expired,
        "No expired posts",
        "Shortlisted posts whose application deadline has passed will automatically move here."
      );
    } else {
      for (const item of expiredFiltered) {
        els.lists.expired.appendChild(renderShortlistedCard(item));
      }
    }

    const currentCount =
      state.activeTab === "active"
        ? activeFiltered.length
        : state.activeTab === "skipped"
          ? skippedFiltered.length
          : expiredFiltered.length;
    const modeNote =
      state.areaMode === "eligible" ? " (Eligible for My Area — incl. conditional)" : " (All Matching Jobs)";
    els.summary.textContent = `Showing ${currentCount} item(s) in ${state.activeTab} view${modeNote}.`;
  }

  function selectTab(tabName, { focusTab = false } = {}) {
    state.activeTab = tabName;
    for (const tab of els.tabs) {
      const selected = tab.dataset.tab === tabName;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
      if (selected && focusTab) tab.focus();
      if (selected) tab.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
    for (const [key, panel] of Object.entries(els.panels)) {
      const isActive = key === tabName;
      if (isActive) {
        panel.hidden = false;
        panel.setAttribute("tabindex", "0");
      } else {
        panel.hidden = "until-found";
        panel.removeAttribute("tabindex");
      }
    }
    render();
  }

  function syncAreaRadios() {
    for (const radio of els.areaRadios) {
      radio.checked = radio.value === state.areaMode;
    }
  }

  function bindEvents() {
    els.searchInput.addEventListener("input", (event) => {
      state.search = event.target.value;
      render();
    });

    els.districtFilter.addEventListener("change", (event) => {
      state.selectedDistrict = event.target.value;
      render();
    });

    for (const radio of els.areaRadios) {
      radio.addEventListener("change", (event) => {
        if (event.target.checked) {
          state.areaMode = event.target.value;
          render();
        }
      });
    }

    els.clearBtn.addEventListener("click", () => {
      state.search = "";
      state.selectedDistrict = "";
      state.areaMode = "all";
      els.searchInput.value = "";
      els.districtFilter.value = "";
      syncAreaRadios();
      render();
    });

    for (const [index, tab] of els.tabs.entries()) {
      tab.addEventListener("click", () => selectTab(tab.dataset.tab));
      tab.addEventListener("keydown", (event) => {
        let next = index;
        if (event.key === "ArrowRight") next = (index + 1) % els.tabs.length;
        else if (event.key === "ArrowLeft") next = (index - 1 + els.tabs.length) % els.tabs.length;
        else if (event.key === "Home") next = 0;
        else if (event.key === "End") next = els.tabs.length - 1;
        else return;
        event.preventDefault();
        selectTab(els.tabs[next].dataset.tab, { focusTab: true });
      });
    }

    for (const [key, panel] of Object.entries(els.panels)) {
      panel.addEventListener("beforematch", () => selectTab(key));
    }
  }

  function showLoadAlert(message) {
    els.loadAlert.textContent = message;
    els.loadAlert.hidden = false;
  }

  async function init() {
    bindEvents();
    try {
      const [jobsRes, runRes, cfgRes] = await Promise.all([
        fetch(JOBS_URL, { cache: "no-store" }),
        fetch(LAST_RUN_URL, { cache: "no-store" }),
        fetch(CONFIG_URL, { cache: "no-store" }).catch(() => null),
      ]);
      if (!jobsRes.ok) throw new Error(`jobs.json HTTP ${jobsRes.status}`);
      state.circulars = await jobsRes.json();
      if (!Array.isArray(state.circulars)) state.circulars = [];
      if (runRes.ok) state.lastRun = await runRes.json();
      if (cfgRes && cfgRes.ok) {
        const cfg = await cfgRes.json();
        state.config = {
          home_district: String(cfg.home_district || cfg.optional_district_filter || "").trim(),
          home_upazila: String(cfg.home_upazila || "").trim(),
          filter_mode: cfg.filter_mode === "only_eligible" ? "only_eligible" : "highlight",
        };
        if (state.config.filter_mode === "only_eligible") {
          state.areaMode = "eligible";
        }
      }
    } catch (err) {
      if (window.location.protocol === "file:") {
        showLoadAlert(
          "Browsers block fetch() on file:// URLs. Serve the repository root with `python -m http.server 8000` and open http://localhost:8000/dashboard/."
        );
      } else {
        showLoadAlert(`Could not load job data files (${err.message}).`);
      }
    }

    syncAreaRadios();
    buildDistrictDropdown();
    render();
  }

  init();
})();
