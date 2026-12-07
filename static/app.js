(() => {
  const state = {
    category: "all",
    badge: "all",
    origin: "all",
    q: "",
    kolTrack: "all",
    allKols: [],
    itemCache: new Map(),
  };

  const CAT_LABELS = {
    macro: "宏观与交易",
    ai_dev: "AI 与开源",
    deep_report: "中长线框架",
    deals: "算力羊毛",
  };

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function badgeClass(badge) {
    if (badge === "官方一手实锤") return "badge-official";
    if (badge === "多源交叉印证") return "badge-cross";
    if (badge === "社区实测反馈") return "badge-community";
    return "badge-kol";
  }

  function scoreClass(score) {
    if (score >= 8.5) return "score-pill high";
    if (score >= 7.5) return "score-pill";
    return "score-pill mid";
  }

  function formatTime(iso) {
    if (!iso) return "--";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso.slice(0, 16);
    const diffMin = Math.floor((Date.now() - d.getTime()) / 60000);
    if (diffMin < 1) return "刚刚";
    if (diffMin < 60) return `${diffMin}分钟前`;
    if (diffMin < 1440) return `${Math.floor(diffMin / 60)}小时前`;
    return d.toLocaleString("zh-CN", {
      timeZone: "Asia/Shanghai",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function renderSimpleMarkdown(md) {
    const lines = String(md || "").split("\n");
    let html = "";
    let inList = false;
    const fmtInline = (t) =>
      esc(t)
        .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
        .replace(/`([^`]+)`/g, '<code class="mono" style="background:rgba(148,163,184,0.12);padding:1px 4px;border-radius:3px;">$1</code>')
        .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');

    for (const raw of lines) {
      const line = raw.trim();
      if (!line) {
        if (inList) { html += "</ul>"; inList = false; }
        continue;
      }
      if (line.startsWith("### ") || line.startsWith("## ")) {
        if (inList) { html += "</ul>"; inList = false; }
        html += `<h3>${fmtInline(line.replace(/^#+\s*/, ""))}</h3>`;
      } else if (line.startsWith("- ") || line.startsWith("* ")) {
        if (!inList) { html += "<ul>"; inList = true; }
        html += `<li>${fmtInline(line.slice(2))}</li>`;
      } else {
        if (inList) { html += "</ul>"; inList = false; }
        html += `<p>${fmtInline(line)}</p>`;
      }
    }
    if (inList) html += "</ul>";
    return html;
  }

  function updateClock() {
    const now = new Date();
    const s = now.toLocaleTimeString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false });
    const el = document.getElementById("clockDisplay");
    if (el) el.textContent = `${s} CST`;
  }
  setInterval(updateClock, 1000);
  updateClock();

  function renderPulse(list) {
    const el = document.getElementById("pulseList");
    if (!list || !list.length) {
      el.innerHTML = '<div class="empty-state">等待采集实时市场脉搏...</div>';
      return;
    }
    el.innerHTML = list
      .map((p) => {
        const dirCls = p.direction === "up" ? "dir-up" : p.direction === "down" ? "dir-down" : "dir-neutral";
        const tag = p.url ? "a" : "div";
        const href = p.url ? `href="${esc(p.url)}" target="_blank" rel="noopener noreferrer"` : "";
        return `
          <${tag} class="pulse-row" ${href}>
            <div class="pulse-left">
              <span class="pulse-label">${esc(p.label)} · ${esc(p.source)}</span>
              <span class="pulse-val mono">${esc(p.value)}</span>
            </div>
            <span class="pulse-chg mono ${dirCls}">${esc(p.change)}</span>
          </${tag}>
        `;
      })
      .join("");
  }

  function renderCompactList(containerId, items, emptyText) {
    const el = document.getElementById(containerId);
    if (!items || !items.length) {
      el.innerHTML = `<div class="empty-state">${esc(emptyText)}</div>`;
      return;
    }
    el.innerHTML = items
      .map((it) => {
        state.itemCache.set(it.id, it);
        const stars = it.metrics && it.metrics.stars ? `<span class="badge badge-official mono">★ ${it.metrics.stars}</span>` : "";
        const lic = it.metrics && it.metrics.license && it.metrics.license !== "Unknown" ? `<span class="badge badge-muted mono">${esc(it.metrics.license)}</span>` : "";
        const win = it.validity_window && it.validity_window !== "24h" ? `<span class="badge badge-cross mono">${esc(it.validity_window)}</span>` : "";
        return `
          <div class="compact-item" data-open-id="${it.id}">
            <div class="compact-top">
              <div class="badge-group">${stars}${lic}${win}<span class="badge badge-muted">${esc(it.source_name)}</span></div>
              <span class="${scoreClass(it.score)} mono">${Number(it.score).toFixed(1)}</span>
            </div>
            <div class="compact-title">${esc(it.title)}</div>
            <div class="compact-desc">${esc(it.summary)}</div>
          </div>
        `;
      })
      .join("");
  }

  function renderFeed(items) {
    const el = document.getElementById("feedList");
    if (!items || !items.length) {
      el.innerHTML = '<div class="empty-state">当前筛选条件下暂无情报，可切换频道或在右上角「投料台」导入最新报告。</div>';
      return;
    }
    el.innerHTML = items
      .map((it) => {
        state.itemCache.set(it.id, it);
        const tagsHtml = (it.tags || []).map((t) => `<span class="tag">#${esc(t)}</span>`).join("");
        const pinBadge = it.pinned ? '<span class="badge badge-kol">置顶</span>' : "";
        const winBadge = it.validity_window && it.validity_window !== "24h"
          ? `<span class="badge badge-muted mono">${esc(it.validity_window)}</span>`
          : "";
        const extLink = it.source_url
          ? `<a href="${esc(it.source_url)}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()">原文 ↗</a>`
          : "";
        return `
          <article class="intel-card ${it.pinned ? "pinned" : ""}" data-open-id="${it.id}">
            <div class="card-meta">
              <div class="badge-group">
                ${pinBadge}
                <span class="badge ${badgeClass(it.credibility_badge)}">${esc(it.credibility_badge)}</span>
                <span class="badge badge-muted">${esc(CAT_LABELS[it.category] || it.category)}</span>
                <span class="badge badge-muted">${esc(it.source_name || it.source_origin)}</span>
                ${winBadge}
              </div>
              <div style="display:flex;align-items:center;gap:8px;">
                <span class="${scoreClass(it.score)} mono">${Number(it.score).toFixed(1)}</span>
                <span class="widget-meta mono">${esc(formatTime(it.published_at || it.created_at))}</span>
              </div>
            </div>
            <h2 class="card-title">${esc(it.title)}</h2>
            <p class="card-summary">${esc(it.summary)}</p>
            <div class="card-foot">
              <div class="tag-row">${tagsHtml}</div>
              <div class="card-actions">
                ${extLink}
                <span style="color:var(--cyan);">深度阅读 →</span>
              </div>
            </div>
          </article>
        `;
      })
      .join("");
  }

  function renderKols() {
    const el = document.getElementById("kolList");
    const list = state.kolTrack === "all"
      ? state.allKols
      : state.allKols.filter((k) => k.track === state.kolTrack);
    if (!list.length) {
      el.innerHTML = '<div class="empty-state">该赛道暂无收录 KOL，投料 Grok/Gemini 周度猎头报告后将自动入库。</div>';
      return;
    }
    el.innerHTML = list
      .map((k) => {
        const links = [];
        if (k.profile_url) links.push(`<a href="${esc(k.profile_url)}" target="_blank" rel="noopener noreferrer">主页 ↗</a>`);
        if (k.featured_url) links.push(`<a href="${esc(k.featured_url)}" target="_blank" rel="noopener noreferrer">代表作 ↗</a>`);
        return `
          <div class="kol-card">
            <div class="kol-head">
              <div>
                <span class="kol-name">${esc(k.name || k.handle)}</span>
                <span class="kol-handle mono">${esc(k.handle)}</span>
              </div>
              <div class="badge-group">
                <span class="badge badge-muted mono">${esc(k.platform)}</span>
                <span class="badge badge-kol">${esc(k.track)}</span>
              </div>
            </div>
            <div class="kol-note">${esc(k.quality_note || k.highlight_reason || "")}</div>
            ${k.highlight_reason && k.quality_note ? `<div class="kol-note" style="color:var(--text-muted);">亮点：${esc(k.highlight_reason)}</div>` : ""}
            <div style="display:flex;justify-content:space-between;align-items:center;margin-top:5px;font-size:11.5px;">
              <span class="mono" style="color:var(--text-muted);">${esc(k.followers || "")}</span>
              <span style="display:flex;gap:10px;">${links.join("")}</span>
            </div>
          </div>
        `;
      })
      .join("");
  }

  function openDrawer(item) {
    if (!item) return;
    document.getElementById("drawerMetaTop").innerHTML = `
      <span class="badge ${badgeClass(item.credibility_badge)}">${esc(item.credibility_badge)}</span>
      <span class="badge badge-muted">${esc(CAT_LABELS[item.category] || item.category)}</span>
      <span class="${scoreClass(item.score)} mono">评分 ${Number(item.score).toFixed(1)}</span>
      <span class="badge badge-muted mono">${esc(item.validity_window || "24h")}</span>
    `;
    const sourceHtml = item.source_url
      ? `<a class="btn-ghost" href="${esc(item.source_url)}" target="_blank" rel="noopener noreferrer" style="color:var(--cyan);border-color:rgba(56,189,248,0.35);">直达原始信源 ↗</a>`
      : `<span class="widget-meta">无外链</span>`;
    document.getElementById("drawerContent").innerHTML = `
      <div class="widget-meta mono">${esc(item.source_name || item.source_origin)} · ${esc(formatTime(item.published_at || item.created_at))}</div>
      <h1 class="drawer-title">${esc(item.title)}</h1>
      <div class="drawer-summary">${esc(item.summary)}</div>
      <div class="md-content">${renderSimpleMarkdown(item.body_md)}</div>
      <div class="drawer-source-box">
        <div>
          <div style="font-size:11.5px;color:var(--text-muted);">原始出处与核验</div>
          <div class="mono" style="font-size:12px;color:var(--text-secondary);word-break:break-all;">${esc(item.source_url || item.source_name)}</div>
        </div>
        ${sourceHtml}
      </div>
      <div class="disclaimer">
        合规免责声明：本情报由水木情报局自动采集并基于公开来源重构提炼，仅作研究与信息参考，不构成任何投资建议。请点击上方原始信源进行独立核验。
      </div>
    `;
    const bd = document.getElementById("drawerBackdrop");
    bd.classList.add("open");
    bd.setAttribute("aria-hidden", "false");
  }

  function closeDrawer() {
    const bd = document.getElementById("drawerBackdrop");
    bd.classList.remove("open");
    bd.setAttribute("aria-hidden", "true");
  }

  async function loadDashboard() {
    try {
      const resp = await fetch("/api/dashboard");
      const data = await resp.json();

      // KPI & Sentiment
      const score = Number(data.meta?.macro_sentiment_score ?? 52);
      document.getElementById("sentimentLabel").textContent = `${data.meta?.macro_sentiment_label || "中性"} (${score})`;
      document.getElementById("sentimentMarker").style.left = `${Math.max(4, Math.min(96, score))}%`;
      document.getElementById("sentimentNote").textContent = data.meta?.macro_sentiment_note || "双源宏观情绪平稳";

      document.getElementById("statTotal").textContent = data.stats?.total_published ?? 0;
      document.getElementById("statHigh").textContent = data.stats?.high_score_count ?? 0;
      document.getElementById("statKol").textContent = data.stats?.kol_count ?? 0;
      document.getElementById("lastSyncText").textContent = `最近自动采集：${data.meta?.last_auto_run ? formatTime(data.meta.last_auto_run) : "等待首轮运行"}`;

      renderPulse(data.pulse);
      renderCompactList("githubList", data.github_items, "等待抓取 GitHub 飙升项目");
      renderCompactList("dealsList", data.deals, "今日暂无新增算力优惠，支持在投料台导入");
      renderCompactList("deepList", data.deep_reports, "暂无中长线深度框架，投料研报后自动归档于此");

      state.allKols = data.kols || [];
      renderKols();

      if (state.category === "all" && state.badge === "all" && state.origin === "all" && !state.q) {
        renderFeed(data.feed);
      } else {
        await loadFilteredFeed();
      }
    } catch (err) {
      document.getElementById("feedList").innerHTML = `<div class="empty-state">加载失败：${esc(err.message)}</div>`;
    }
  }

  async function loadFilteredFeed() {
    const params = new URLSearchParams({
      category: state.category,
      badge: state.badge,
      source_origin: state.origin,
      q: state.q,
      limit: "50",
    });
    const resp = await fetch(`/api/intel?${params.toString()}`);
    const data = await resp.json();
    renderFeed(data.items || []);
  }

  // Event wiring
  document.addEventListener("click", (e) => {
    const card = e.target.closest("[data-open-id]");
    if (card) {
      const id = Number(card.getAttribute("data-open-id"));
      const item = state.itemCache.get(id);
      if (item) openDrawer(item);
      return;
    }
    const catBtn = e.target.closest("#catTabs .tab-btn");
    if (catBtn) {
      document.querySelectorAll("#catTabs .tab-btn").forEach((b) => b.classList.remove("active"));
      catBtn.classList.add("active");
      state.category = catBtn.dataset.cat;
      loadFilteredFeed();
      return;
    }
    const kolBtn = e.target.closest("#kolTabs .kol-tab");
    if (kolBtn) {
      document.querySelectorAll("#kolTabs .kol-tab").forEach((b) => b.classList.remove("active"));
      kolBtn.classList.add("active");
      state.kolTrack = kolBtn.dataset.track;
      renderKols();
    }
  });

  document.getElementById("badgeFilter").addEventListener("change", (e) => {
    state.badge = e.target.value;
    loadFilteredFeed();
  });
  document.getElementById("originFilter").addEventListener("change", (e) => {
    state.origin = e.target.value;
    loadFilteredFeed();
  });

  let searchTimer = null;
  document.getElementById("searchInput").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.q = e.target.value.trim();
      loadFilteredFeed();
    }, 220);
  });

  document.getElementById("refreshBtn").addEventListener("click", loadDashboard);
  document.getElementById("closeDrawerBtn").addEventListener("click", closeDrawer);
  document.getElementById("drawerBackdrop").addEventListener("click", (e) => {
    if (e.target.id === "drawerBackdrop") closeDrawer();
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeDrawer();
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      document.getElementById("searchInput").focus();
    }
  });

  loadDashboard();
})();
