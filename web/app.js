/* EVE 市场 · 合同 · 捡漏 —— 前端逻辑（原生 JavaScript，无第三方依赖） */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));

  const QUICK_ITEMS = ["停滞缠绕光束 I", "停滞缠绕光束 II", "毒蜥级", "狞獾级", "三钛合金"];

  const state = {
    page: "search",
    me: null,
    watchlist: [],
    mode: "jumps",
    scope: null,
    scopeKey: "",
    result: null,
    polling: null,
    mkt: { sort: "price", maxPrice: "", minQty: "", hideCross: false, hideSuspicious: true },
    ctr: { sort: "unit", kind: "all", onlyTarget: false, onlyDeals: false, hideSuspicious: false },
    expanded: {},
    deals: {
      meta: null, result: null, sort: "zhe", onlyStrong: false, inRangeOnly: false,
      expanded: {}, busy: false,
    },
  };

  const PROG = {
    search: { wrap: "progressWrap", fill: "progressFill", text: "progressText", pct: "progressPct", err: "errorBox" },
    deals: { wrap: "dProgressWrap", fill: "dProgressFill", text: "dProgressText", pct: "dProgressPct", err: "dErrorBox" },
  };

  // ---------- 通用工具 ----------
  function fmtIsk(v) {
    if (v === null || v === undefined || isNaN(Number(v))) return "—";
    const n = Number(v);
    return n.toLocaleString("zh-CN", { maximumFractionDigits: Math.abs(n) >= 100 ? 0 : 2 });
  }
  function fmtPct(v, digits) {
    if (v === null || v === undefined || isNaN(Number(v))) return "—";
    return (v * 100).toFixed(digits === undefined ? 1 : digits) + "%";
  }
  function fmtDisc(dp, digits) {
    if (dp === null || dp === undefined || isNaN(Number(dp))) return "—";
    const n = Number(dp);
    const d = digits === undefined ? 1 : digits;
    return (n >= 0 ? "" : "-") + Math.abs(n).toFixed(d) + "%";
  }
  function fmtZhe(ratio) {
    if (ratio === null || ratio === undefined) return { text: "—", cls: "low" };
    const z = Number(ratio) * 10;
    const text = (z >= 10 ? z.toFixed(0) : z.toFixed(1)) + " 折";
    const cls = ratio <= 0.5 ? "strong" : (ratio <= 0.6 ? "good" : "low");
    return { text, cls };
  }
  function remainText(ts) {
    if (!ts) return "未知";
    const d = ts - Date.now() / 1000;
    if (d <= 0) return "已过期";
    if (d >= 86400) return "剩 " + Math.floor(d / 86400) + " 天";
    if (d >= 3600) return "剩 " + Math.floor(d / 3600) + " 小时";
    return "剩 " + Math.max(1, Math.floor(d / 60)) + " 分钟";
  }
  function dateText(ts) {
    if (!ts) return "—";
    const d = new Date(ts * 1000);
    const p = (n) => (n < 10 ? "0" + n : "" + n);
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " + p(d.getHours()) + ":" + p(d.getMinutes());
  }
  function kindLabel(r) {
    if (r.type === "item_exchange") return "一口价";
    return r.buyout ? "拍卖·买断" : "拍卖·出价";
  }
  function kindClass(r) {
    if (r.type === "item_exchange") return "accent";
    return r.buyout ? "amber" : "";
  }
  function secClass(sec) {
    if (sec >= 0.5) return "high";
    if (sec > 0) return "mid";
    return "low";
  }
  function distMain(row, mode) {
    if (mode === "ly") return row.ly === null || row.ly === undefined ? "—" : Number(row.ly).toFixed(2) + " 光年";
    return row.jumps === null || row.jumps === undefined ? "—" : row.jumps + " 跳";
  }
  function distAll(row, mode) {
    if (row.jumps === null || row.jumps === undefined) return "距离未知";
    if (mode === "ly") return Number(row.ly).toFixed(2) + " 光年（" + row.jumps + " 跳）";
    return row.jumps + " 跳（" + Number(row.ly).toFixed(2) + " 光年）";
  }
  function dealFlag(r) {
    const lv = r.deal_level;
    if (!lv || lv === "无法估价") return '<span class="flag">无法估价</span>';
    if (lv === "强力捡漏") return '<span class="flag deal-strong">★ 强力捡漏 ' + fmtDisc(r.discount_pct, 0) + "</span>";
    if (lv === "可捡漏") return '<span class="flag deal-good">可捡漏 ' + fmtDisc(r.discount_pct, 0) + "</span>";
    if (lv === "偏低") return '<span class="flag deal-low">偏低 ' + fmtDisc(r.discount_pct, 0) + "</span>";
    if (lv === "偏贵") {
      const dp = Number(r.discount_pct);
      return '<span class="flag pricey">偏贵 ' + (dp < 0 ? "+" + Math.abs(dp).toFixed(0) + "%" : fmtDisc(dp, 0)) + "</span>";
    }
    return '<span class="flag">接近市价</span>';
  }
  function median(arr) {
    if (!arr.length) return null;
    const a = arr.slice().sort((x, y) => x - y);
    const m = Math.floor(a.length / 2);
    return a.length % 2 ? a[m] : (a[m - 1] + a[m]) / 2;
  }
  function fmtShort(v) {
    const n = Number(v);
    if (n >= 1e9) return (n / 1e9).toFixed(1) + "B";
    if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(0) + "K";
    return String(Math.round(n));
  }
  function stat(k, v, sub) {
    return '<div class="stat"><div class="k">' + esc(k) + '</div><div class="v' + (String(v).length > 14 ? " small" : "") + '">' + v + "</div>" + (sub ? '<div class="k" style="margin-top:2px">' + esc(sub) + "</div>" : "") + "</div>";
  }

  async function apiGet(url) {
    const r = await fetch(url, { headers: { "Accept": "application/json" } });
    let d = null;
    try { d = await r.json(); } catch (e) { d = null; }
    if (!r.ok || (d && d.error)) throw new Error((d && d.error) || "请求失败（HTTP " + r.status + "）");
    return d;
  }
  async function apiPost(url, body) {
    const r = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify(body || {}),
    });
    let d = null;
    try { d = await r.json(); } catch (e) { d = null; }
    if (!r.ok || (d && d.error)) throw new Error((d && d.error) || "请求失败（HTTP " + r.status + "）");
    return d;
  }

  // ---------- 进度 / 错误 ----------
  function showProg(which, pct, text) {
    const p = PROG[which];
    $(p.wrap).classList.remove("hidden");
    $(p.fill).style.width = Math.max(0, Math.min(100, pct)) + "%";
    $(p.fill).classList.remove("error");
    $(p.text).textContent = text || "";
    $(p.pct).textContent = Math.round(pct) + "%";
  }
  function hideProg(which) { $(PROG[which].wrap).classList.add("hidden"); }
  function showErr(which, msg) {
    const box = $(PROG[which].err);
    box.textContent = msg;
    box.classList.remove("hidden");
  }
  function hideErr(which) { $(PROG[which].err).classList.add("hidden"); }

  function pollJob(jobId, handlers) {
    clearTimeout(state.polling);
    state.polling = setTimeout(async () => {
      try {
        const j = await apiGet("/api/job?id=" + encodeURIComponent(jobId));
        if (handlers.progress) handlers.progress(j.percent || 0, j.text || "执行中…");
        if (j.status === "done") { if (handlers.done) handlers.done(j.result); }
        else if (j.status === "error") { if (handlers.error) handlers.error(j.error || "任务失败"); }
        else pollJob(jobId, handlers);
      } catch (e) {
        if (handlers.error) handlers.error(e.message);
      }
    }, 550);
  }

  // ---------- 登录 / 关注 ----------
  async function loadMe() {
    try { state.me = await apiGet("/api/me"); } catch (e) { state.me = null; }
    renderAuth();
  }
  function renderAuth() {
    const el = $("authArea");
    if (!el) return;
    const me = state.me;
    if (!me) { el.innerHTML = ""; return; }
    if (me.logged_in) {
      el.innerHTML = '<span class="auth-area"><span class="pill ok">角色：' + esc(me.character.name) + "</span>" +
        '<form method="post" action="/auth/logout" style="display:inline"><button type="submit" class="btn small ghost">退出</button></form></span>';
    } else if (me.auth_enabled) {
      el.innerHTML = '<span class="auth-area"><a class="btn small" href="/auth/login">EVE 登录</a></span>';
    } else {
      el.innerHTML = '<span class="auth-area"><span class="pill" title="设置环境变量 EVE_CLIENT_ID / EVE_CLIENT_SECRET 后启用 EVE SSO 角色登录；未配置时按浏览器匿名会话保存关注列表">本地模式</span></span>';
    }
  }
  async function loadWatchlist() {
    try {
      const d = await apiGet("/api/watchlist");
      state.watchlist = d.items || [];
    } catch (e) { state.watchlist = []; }
    renderWatchbar();
    syncWatchButtons();
  }
  function renderWatchbar() {
    const bar = $("watchBar");
    if (!bar) return;
    if (!state.watchlist.length) {
      bar.innerHTML = '<span class="wlabel">我的关注：</span><span class="count-note">暂无。输入物品后点「☆ 关注该物品」加入；点关注项可一键填入当前查询框（登录 EVE 后关注列表跟随角色）</span>';
      return;
    }
    const parts = ['<span class="wlabel">我的关注：</span>'];
    state.watchlist.forEach((it) => {
      parts.push(
        '<span class="wchip" data-tid="' + it.type_id + '">' +
        '<button type="button" class="wfill" data-fill="' + esc(it.name) + '" title="填入查询框">' + esc(it.name) + " ↧</button>" +
        '<button type="button" class="wdel" data-del="' + it.type_id + '" title="取消关注">×</button>' +
        "</span>"
      );
    });
    bar.innerHTML = parts.join("");
    bar.querySelectorAll("[data-fill]").forEach((el) => {
      el.addEventListener("click", () => fillActiveItem(el.dataset.fill));
    });
    bar.querySelectorAll("[data-del]").forEach((el) => {
      el.addEventListener("click", async () => {
        try {
          const d = await apiPost("/api/watchlist/remove", { type_id: Number(el.dataset.del) });
          state.watchlist = d.items || [];
          renderWatchbar();
          syncWatchButtons();
        } catch (e) { /* ignore */ }
      });
    });
  }
  function fillActiveItem(name) {
    const el = state.page === "deals" ? $("dItem") : $("itemInput");
    el.value = name;
    el.focus();
    syncWatchButtons();
  }
  function watchInputs() {
    return [
      { input: "itemInput", btn: "btnWatch" },
      { input: "dItem", btn: "dBtnWatch" },
      { input: "hItem", btn: "hBtnWatch" },
    ];
  }
  function syncWatchButtons() {
    watchInputs().forEach(({ input, btn }) => {
      const b = $(btn);
      if (!b) return;
      const val = ($(input).value || "").trim();
      const hit = val ? state.watchlist.find((w) => w.name === val) : null;
      b.textContent = hit ? "★ 已关注" : "☆ 关注该物品";
    });
  }
  async function toggleWatchFor(inputId) {
    const el = $(inputId);
    const text = (el.value || "").trim();
    if (!text) { showErr(state.page === "deals" ? "deals" : "search", "请先填写物品名称，再点关注"); return; }
    try {
      const item = await apiGet("/api/item?q=" + encodeURIComponent(text));
      el.value = item.name;
      const exists = state.watchlist.find((w) => w.type_id === item.type_id);
      if (exists) {
        const d = await apiPost("/api/watchlist/remove", { type_id: item.type_id });
        state.watchlist = d.items || [];
      } else {
        const d = await apiPost("/api/watchlist/add", { type_id: item.type_id, name: item.name });
        state.watchlist = d.items || [];
      }
      renderWatchbar();
      syncWatchButtons();
      hideErr(state.page === "deals" ? "deals" : "search");
    } catch (e) {
      showErr(state.page === "deals" ? "deals" : "search", e.message);
    }
  }

  // ---------- 模糊搜索下拉（物品 / 星系通用） ----------
  // opts: { url, kind: "item"|"system", onPick }
  function attachSuggest(inputEl, boxEl, opts) {
    opts = opts || {};
    const kind = opts.kind || "item";
    const url = opts.url || "/api/items/search";
    let timer = null;
    let items = [];
    function close() { boxEl.innerHTML = ""; boxEl.classList.add("hidden"); }
    function rowHtml(it, i) {
      if (kind === "system") {
        return '<div class="sug-item" data-i="' + i + '">' +
          '<span class="sug-name">' + esc(it.name) + "</span>" +
          '<span class="sug-en">' + esc(it.region_name || "") + "</span>" +
          '<span class="sug-meta">安全 ' + Number(it.sec).toFixed(2) + " · 编号 " + esc(it.system_id) + "</span>" +
          "</div>";
      }
      return '<div class="sug-item" data-i="' + i + '">' +
        '<span class="sug-name">' + esc(it.name) + "</span>" +
        (it.name_en && it.name_en !== it.name ? '<span class="sug-en">' + esc(it.name_en) + "</span>" : "") +
        '<span class="sug-meta">' + esc(it.group || "") + (it.category ? " · " + esc(it.category) : "") + "</span>" +
        "</div>";
    }
    function open(list) {
      items = list;
      if (!list.length) { close(); return; }
      boxEl.innerHTML = list.map(rowHtml).join("");
      boxEl.classList.remove("hidden");
    }
    inputEl.addEventListener("input", () => {
      clearTimeout(timer);
      const q = inputEl.value.trim();
      if (q.length < 1) { close(); return; }
      timer = setTimeout(async () => {
        try {
          const d = await apiGet(url + "?q=" + encodeURIComponent(q) + "&limit=10");
          if (inputEl.value.trim() !== q) return;
          open((kind === "system" ? d.systems : d.items) || []);
        } catch (e) { close(); }
      }, 160);
    });
    boxEl.addEventListener("mousedown", (e) => {
      const el = e.target.closest(".sug-item");
      if (!el) return;
      e.preventDefault();
      const it = items[Number(el.dataset.i)];
      if (!it) return;
      inputEl.value = it.name;
      close();
      if (kind === "item") syncWatchButtons();
      if (opts.onPick) opts.onPick(it);
    });
    inputEl.addEventListener("blur", () => setTimeout(close, 160));
    inputEl.addEventListener("keydown", (e) => { if (e.key === "Escape") close(); });
  }

  // ---------- 附近查询：表单元数据 ----------
  function initChips() {
    const box = $("itemChips");
    let recent = [];
    try { recent = JSON.parse(localStorage.getItem("eveNearbyRecent") || "[]"); } catch (e) { recent = []; }
    const items = [];
    recent.forEach((x) => { if (x && items.indexOf(x) < 0) items.push(x); });
    QUICK_ITEMS.forEach((x) => { if (items.indexOf(x) < 0) items.push(x); });
    box.innerHTML = items.slice(0, 8).map((x) => '<span class="chip" data-item="' + esc(x) + '">' + esc(x) + "</span>").join("");
    box.querySelectorAll(".chip").forEach((el) => {
      el.addEventListener("click", () => { $("itemInput").value = el.dataset.item; hideErr("search"); syncWatchButtons(); });
    });
  }
  function rememberItem(item) {
    try {
      let recent = JSON.parse(localStorage.getItem("eveNearbyRecent") || "[]");
      recent = [item].concat(recent.filter((x) => x !== item)).slice(0, 6);
      localStorage.setItem("eveNearbyRecent", JSON.stringify(recent));
      initChips();
    } catch (e) { /* 忽略 */ }
  }
  function setMode(mode) {
    state.mode = mode;
    document.querySelectorAll("#modeSeg button").forEach((b) => b.classList.toggle("active", b.dataset.mode === mode));
    if (mode === "ly") {
      $("rangeTitle").textContent = "最大距离（光年）";
      $("rangeInput").value = "7";
      $("rangeInput").min = "0.5";
      $("rangeInput").step = "0.5";
      $("modeHint").textContent = "按星系坐标直线距离计算，旗舰跃迁适用（1 光年 = 9.46e15 米）";
      $("rangeHint").textContent = "常见：校对 V 时 无畏/航母 7 光年、战略货舰 10 光年，可填 3 ~ 12";
    } else {
      $("rangeTitle").textContent = "最大跳跃数";
      $("rangeInput").value = "10";
      $("rangeInput").min = "1";
      $("rangeInput").step = "1";
      $("modeHint").textContent = "按星门最短路计算跳跃数，普通舰船适用";
      $("rangeHint").textContent = "建议 5 ~ 15 跳";
    }
    invalidateScope();
  }
  function currentParams() {
    return { origin: $("originInput").value.trim() || "Ontorn", mode: state.mode, range: $("rangeInput").value };
  }
  function scopeKey() {
    const p = currentParams();
    return [p.origin.toLowerCase(), p.mode, String(Number(p.range))].join("|");
  }
  function invalidateScope() {
    if (state.scopeKey !== scopeKey()) {
      state.scope = null;
      $("scopeBox").classList.add("hidden");
    }
  }
  async function loadScope(showHint) {
    const p = currentParams();
    $("scopeBox").classList.remove("hidden");
    $("scopeHint").classList.add("hidden");
    $("scopeList").innerHTML = '<div class="count-note">正在计算范围与星域…</div>';
    try {
      const d = await apiGet("/api/scope?origin=" + encodeURIComponent(p.origin) + "&mode=" + p.mode + "&range=" + encodeURIComponent(p.range));
      state.scope = d;
      state.scopeKey = scopeKey();
      renderScope(d, showHint);
      return true;
    } catch (e) {
      state.scope = null;
      $("scopeList").innerHTML = '<div class="error-box">' + esc(e.message) + "</div>";
      return false;
    }
  }
  function renderScope(d, showHint) {
    const mode = state.mode;
    const rangeText = mode === "ly" ? Number(d.range).toFixed(2) + " 光年" : d.range + " 跳";
    $("scopeSummary").textContent = "范围 " + rangeText + " 内共 " + d.systems_count + " 个星系、" + d.regions.length + " 个星域（勾选要扫描合同的星域）：";
    const parts = [];
    const preset = state.presetRegions;
    state.presetRegions = null;
    d.regions.forEach((r) => {
      const distText = mode === "ly" ? Number(r.min_ly).toFixed(2) + " 光年" : r.min_jumps + " 跳";
      const checked = preset ? preset.indexOf(String(r.region_id)) >= 0 : true;
      parts.push(
        '<label class="scope-item">' +
        '<input type="checkbox" class="scope-check" value="' + esc(r.region_id) + '"' + (checked ? " checked" : "") + ">" +
        '<span class="rg-name">' + esc(r.region_name) + "</span>" +
        '<span class="rg-meta">最近 ' + distText + " · " + r.systems + " 星系</span>" +
        (r.contracts_cached
          ? '<span class="tag-cached">已缓存 ' + r.cached_contracts_count + " 条</span>"
          : '<span class="tag-need">需抓取</span>') +
        "</label>"
      );
    });
    $("scopeList").innerHTML = parts.join("") || '<div class="count-note">范围内没有星域</div>';
    if (showHint) {
      const hint = $("scopeHint");
      hint.textContent = "已列出范围内的星域，确认勾选后点击「开始查询」。首次扫描「需抓取」的星域可能要几分钟（每个星域约数百至上千条合同，需逐条读取明细），之后会缓存复用。";
      hint.classList.remove("hidden");
    }
  }
  function checkedRegions() {
    const els = document.querySelectorAll(".scope-check");
    if (!els.length) return null;
    return Array.prototype.filter.call(els, (el) => el.checked).map((el) => el.value);
  }

  // ---------- 附近查询：提交与渲染 ----------
  async function runScan() {
    const item = $("itemInput").value.trim();
    if (!item) { showErr("search", "请先填写物品名称或编号"); return; }
    const wantMarket = $("optMarket").checked;
    const wantContracts = $("optContracts").checked;
    if (!wantMarket && !wantContracts) { showErr("search", "请至少勾选「市场挂单」或「公开合同」中的一项"); return; }
    if (wantContracts && state.scopeKey !== scopeKey()) state.scope = null;
    if (wantContracts && !state.scope) {
      const ok = await loadScope(false);
      if (!ok) return;
    }
    let regions = null;
    if (wantContracts && state.scope) {
      regions = checkedRegions();
      if (regions && regions.length === 0) {
        showErr("search", "请至少勾选一个要扫描合同的星域，或取消勾选「公开合同」只查市场挂单。");
        return;
      }
    }
    const cp = currentParams();
    const params = {
      item: item, origin: cp.origin, mode: state.mode, range: Number(cp.range),
      market: wantMarket, contracts: wantContracts, valuation: $("optValuation").checked,
      refresh: $("optRefresh").checked, regions: regions,
    };
    hideErr("search");
    $("btnSearch").disabled = true;
    $("btnSearch").textContent = "查询中…";
    showProg("search", 0, "正在提交查询…");
    $("resultSection").classList.add("hidden");
    try {
      const r = await apiPost("/api/scan", params);
      rememberItem(item);
      pollJob(r.job_id, {
        progress: (pct, text) => showProg("search", pct, text),
        done: (res) => {
          $("btnSearch").disabled = false; $("btnSearch").textContent = "开始查询";
          state.result = res; renderAll(res);
          setTimeout(() => hideProg("search"), 900);
        },
        error: (msg) => {
          $("btnSearch").disabled = false; $("btnSearch").textContent = "开始查询";
          $("progressFill").classList.add("error"); showErr("search", msg);
        },
      });
    } catch (e) {
      $("btnSearch").disabled = false; $("btnSearch").textContent = "开始查询";
      showErr("search", e.message);
    }
  }

  function switchTab(name) {
    document.querySelectorAll("#tabs .tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
    ["overview", "market", "contracts", "analysis"].forEach((n) => $("panel-" + n).classList.toggle("active", n === name));
  }
  function marketCore(rows) {
    const clean = (rows || []).filter((r) => !r.suspicious);
    return clean.length ? clean : (rows || []);
  }
  function contractCore(rows) {
    const clean = (rows || []).filter((r) => !r.suspicious);
    return clean.length ? clean : (rows || []);
  }
  function bestBy(rows, fn) {
    let best = null, bv = null;
    rows.forEach((r) => { const v = fn(r); if (best === null || v < bv) { best = r; bv = v; } });
    return best;
  }
  function dealsOf(rows) { return (rows || []).filter((r) => r.good_deal).sort((a, b) => a.ratio - b.ratio); }

  function renderAll(res) {
    state.expanded = {};
    const m = res.market, c = res.contracts;
    const mRows = m ? m.rows || [] : [];
    const cRows = c ? c.rows || [] : [];
    $("badgeMarket").textContent = mRows.length;
    $("badgeContracts").textContent = cRows.length;
    const origin = res.origin;
    const parts = [];
    parts.push("<span>物品：<strong>" + esc(res.item.name) + "</strong>（编号 " + res.item.type_id + "）</span>");
    parts.push("<span>起点：<strong>" + esc(origin.name) + "</strong>（" + origin.system_id + "，星域 " + esc(origin.region_name) + "，安全 " + Number(origin.sec).toFixed(2) + "）</span>");
    parts.push('<span class="tag accent">范围 ' + esc(res.range_label) + "</span>");
    parts.push("<span>覆盖 " + res.coverage.systems_count + " 个星系 / " + res.coverage.regions.length + " 个星域</span>");
    parts.push("<span>耗时 " + res.elapsed + " 秒</span>");
    $("resultHead").innerHTML = parts.join("");
    renderOverview(res);
    renderMarketPanel(res);
    renderContractsPanel(res);
    renderAnalysis(res);
    $("resultSection").classList.remove("hidden");
    switchTab("overview");
  }

  // ----- 总览（附近查询） -----
  function renderOverview(res) {
    const mode = res.mode;
    const m = res.market, c = res.contracts;
    const mRows = m ? m.rows || [] : [];
    const cRows = c ? c.rows || [] : [];
    const mCore = marketCore(mRows);
    const cCore = contractCore(cRows);
    const html = [];
    const cards = [];
    if (m) {
      if (mCore.length) {
        const near = bestBy(mCore, (r) => (mode === "ly" ? r.ly : r.jumps) + r.price / 1e15);
        const cheap = bestBy(mCore, (r) => r.price);
        cards.push(
          '<div class="card hero"><div class="card-label">市场最近有货</div>' +
          '<div class="card-main">' + fmtIsk(near.price) + ' <span style="font-size:13px;color:var(--muted)">ISK</span></div>' +
          '<div class="card-sub">' + esc(near.system_name) + "（" + Number(near.sec).toFixed(2) + "）· " + distMain(near, mode) + " · 数量 " + fmtIsk(near.vol) + "<br>" + esc(near.station) + "</div></div>"
        );
        cards.push(
          '<div class="card hero"><div class="card-label">市场最便宜</div>' +
          '<div class="card-main">' + fmtIsk(cheap.price) + ' <span style="font-size:13px;color:var(--muted)">ISK</span></div>' +
          '<div class="card-sub">' + esc(cheap.system_name) + "（" + Number(cheap.sec).toFixed(2) + "）· " + distMain(cheap, mode) + " · 数量 " + fmtIsk(cheap.vol) + "<br>" + esc(cheap.station) +
          (near.price > cheap.price ? "<br>更远可省 <b>" + fmtIsk(near.price - cheap.price) + "</b> ISK/个（" + fmtPct(1 - cheap.price / near.price) + "）" : "") +
          "</div></div>"
        );
      } else {
        cards.push('<div class="card"><div class="card-label">市场挂单</div><div class="card-main">无</div><div class="card-sub">范围内没有可买的 NPC 站卖单</div></div>');
      }
    }
    if (c) {
      if (cCore.length) {
        const cheap = bestBy(cCore, (r) => r.unit_price);
        cards.push(
          '<div class="card"><div class="card-label">合同最低折合单价</div>' +
          '<div class="card-main" style="color:var(--accent-2)">' + fmtIsk(cheap.unit_price) + ' <span style="font-size:13px;color:var(--muted)">ISK/个</span></div>' +
          '<div class="card-sub">' + esc(cheap.system_name) + "（" + Number(cheap.sec).toFixed(2) + "）· " + distMain(cheap, mode) + "<br>" +
          kindLabel(cheap) + " · 目标 ×" + fmtIsk(cheap.qty) + " · 整包 " + fmtIsk(cheap.deal_price) + " ISK · " + remainText(cheap.expires) + "<br>" + esc(cheap.station) + "</div></div>"
        );
        if (m && mCore.length) {
          const mp = bestBy(mCore, (r) => r.price).price;
          const diff = (cheap.unit_price / mp - 1) * 100;
          cards.push(
            '<div class="card"><div class="card-label">合同 vs 市场最低卖单</div>' +
            '<div class="card-main" style="color:' + (diff <= 0 ? "var(--accent)" : "var(--red)") + '">' + (diff <= 0 ? "便宜 " : "贵 ") + Math.abs(diff).toFixed(1) + "%</div>" +
            '<div class="card-sub">市场最低 <b>' + fmtIsk(mp) + "</b> ISK/个<br>合同最低 <b>" + fmtIsk(cheap.unit_price) + "</b> ISK/个</div></div>"
          );
        }
      } else {
        cards.push('<div class="card"><div class="card-label">公开合同</div><div class="card-main">无</div><div class="card-sub">已扫描星域里没有包含该物品的 NPC 站合同</div></div>');
      }
      const deals = dealsOf(cRows);
      if (deals.length) {
        const top = deals[0];
        cards.push(
          '<div class="card deal"><div class="card-label">最佳捡漏（整包估值）</div>' +
          '<div class="card-main">' + (top.strong_deal ? "★ " : "") + fmtDisc(top.discount_pct, 1) + " 折扣</div>" +
          '<div class="card-sub">整包价 <b>' + fmtIsk(top.deal_price) + "</b> ISK，整包估值 <b>" + fmtIsk(top.market_value) + "</b> ISK<br>" +
          esc(top.system_name) + "（" + Number(top.sec).toFixed(2) + "）· " + distMain(top, mode) + " · " + esc(kindLabel(top)) + " · 共 " + deals.length + " 条捡漏</div></div>"
        );
      } else if (cRows.length) {
        cards.push(
          '<div class="card"><div class="card-label">捡漏提醒</div><div class="card-main" style="color:var(--muted)">暂未发现</div>' +
          '<div class="card-sub">没有整包要价 ≤ 估值 60% 的合同（当前共估值 ' + cRows.filter((r) => r.ratio != null).length + " 条）</div></div>"
        );
      }
    }
    html.push('<div class="cards">' + cards.join("") + "</div>");
    if (m && mRows.length) {
      html.push('<div class="section-title">按距离分档的最低价（市场挂单）</div>');
      html.push(bandTable(mCore, mode, Number(m.value)));
    }
    if (c && cRows.length) {
      html.push('<div class="section-title">捡漏提醒 <span class="hint">整包要价 ≤ 整包估值的 60% 可捡漏；≤ 50% 强力捡漏（按合同所在星域最低卖单逐项估值）</span></div>');
      html.push(dealsList(dealsOf(cRows), mode));
    }
    const odd = mRows.filter((r) => r.suspicious).concat(cRows.filter((r) => r.suspicious));
    if (odd.length) {
      html.push('<div class="section-title">异常低价提醒 <span class="hint">价格远低于同批中位价，多为挂错价或钓鱼单，未计入上面的结论</span></div>');
      const items = odd.slice(0, 6).map((r) => {
        if (r.contract_id) {
          return "<div>· 合同 #" + r.contract_id + "：折合 <b>" + fmtIsk(r.unit_price) + "</b> ISK/个（" + esc(r.system_name) + "，" + distMain(r, mode) + "）</div>";
        }
        return "<div>· 挂单：" + fmtIsk(r.price) + " ISK × " + fmtIsk(r.vol) + "（" + esc(r.system_name) + "，" + distMain(r, mode) + " · " + esc(r.station) + "）</div>";
      });
      html.push('<div class="note-box">' + items.join("") + "</div>");
    }
    html.push(overviewNotes(res));
    $("panel-overview").innerHTML = html.join("");
  }

  function overviewNotes(res) {
    const mode = res.mode;
    const t = res.thresholds || { good: 0.6, strong: 0.5 };
    const lines = [];
    lines.push("<b>距离口径：</b>" + (mode === "ly"
      ? "当前为「旗舰光年」：按星系坐标直线距离（1 光年 = 9.46e15 米），不绕星门，适合旗舰跃迁规划；跳数仅作参考。"
      : "当前为「星门跳跃数」：按星门最短路 BFS 计算；光年距离为星系坐标直线距离，仅作参考。"));
    lines.push("<b>市场挂单：</b>只含 NPC 空间站卖单（玩家建筑挂单 ESI 不公开建筑位置，已跳过 " + (res.market ? res.market.skipped_structures : 0) + " 条）；市场按星域隔离，标「跨星域」的单需本人飞过去才能买。");
    if (res.contracts) {
      lines.push("<b>整包估值：</b>合同里每个物品按「合同所在星域最低可信卖单」计价，本星域无卖单则用全服日均价；整包估值 = Σ 单价 × 数量；折扣 = 1 − 整包要价 ÷ 整包估值；拍卖按买断价折算，蓝图不单独估值。");
      lines.push("<b>捡漏口径：</b>折扣 ≥ 40%（整包价 ≤ 估值 " + (t.good * 100).toFixed(0) + "%）提醒「可捡漏」，折扣 ≥ 50%（≤ " + (t.strong * 100).toFixed(0) + "%）提醒「强力捡漏」。整包常捆绑其它物品，买前点「明细」核对。");
      const skipped = res.contracts.skipped_regions || [];
      if (skipped.length) {
        lines.push("<b>未扫描星域：</b>" + skipped.length + " 个（" + skipped.slice(0, 8).map((x) => esc(x[1])).join("、") + (skipped.length > 8 ? " 等" : "") + "），如需覆盖请回到顶部重新查询并勾选对应星域。");
      }
    }
    return '<div class="note-box">' + lines.join("<br>") + "</div>";
  }

  function bandPoints(mode, range) {
    let pts;
    if (mode === "ly") {
      pts = [1, 2, 3, 5, 8, 10, 15].filter((x) => x < range);
      pts.push(Number(range));
    } else {
      pts = [2, 4, 8].filter((x) => x < range);
      pts.push(Math.floor(Number(range)));
    }
    pts = pts.map(Number).filter((x) => x > 0).sort((a, b) => a - b);
    const out = [];
    pts.forEach((x) => { if (!out.length || out[out.length - 1] !== x) out.push(x); });
    return out;
  }
  function bandTable(core, mode, range) {
    const pts = bandPoints(mode, range);
    const rowsHtml = [];
    pts.forEach((b) => {
      const cand = core.filter((r) => {
        if (mode === "ly") return r.ly !== null && r.ly !== undefined && r.ly <= b + 1e-9;
        return r.jumps !== null && r.jumps !== undefined && r.jumps <= b;
      });
      if (!cand.length) return;
      const best = bestBy(cand, (r) => r.price);
      const label = mode === "ly" ? "≤ " + Number(b).toFixed(b % 1 ? 1 : 0) + " 光年" : "≤ " + b + " 跳";
      rowsHtml.push(
        "<tr><td class='nowrap'>" + label + "</td><td class='num'><b>" + fmtIsk(best.price) + "</b></td><td class='nowrap'>" + esc(best.system_name) +
        "</td><td class='nowrap'>" + Number(best.sec).toFixed(2) + "</td><td>" + esc(best.station) + "</td><td class='nowrap'>" + distMain(best, mode) +
        "</td><td class='nowrap'>数量 " + fmtIsk(best.vol) + "</td></tr>"
      );
    });
    if (!rowsHtml.length) return '<div class="empty">没有数据</div>';
    return '<div class="table-wrap"><table><thead><tr><th>距离档</th><th class="num">最低单价(ISK)</th><th>星系</th><th>安全</th><th>空间站</th><th>实际距离</th><th>数量</th></tr></thead><tbody>' +
      rowsHtml.join("") + "</tbody></table></div>";
  }
  function dealsList(deals, mode) {
    if (!deals.length) {
      return '<div class="empty">没有整包要价 ≤ 整包估值 60% 的合同。可以换更便宜的物品、扩大范围，或勾选更多星域再扫一遍。</div>';
    }
    const html = deals.map((r) => {
      const strong = r.strong_deal;
      const v = r.valuation || {};
      const top = (r.lines || []).filter((x) => x.value).slice(0, 4);
      const itemText = top.map((x) => esc(x.name) + " ×" + fmtIsk(x.qty) + " ≈ " + fmtIsk(x.value)).join("；");
      const extra = [];
      if (v.lines_unvalued) extra.push(v.lines_unvalued + " 行无报价物品未估值");
      if (v.lines_blueprint) extra.push(v.lines_blueprint + " 行蓝图未估值");
      return (
        '<div class="deal-card' + (strong ? "" : " minor") + '">' +
        '<div class="deal-top">' +
        '<span class="flag ' + (strong ? "deal-strong" : "deal-good") + '">' + (strong ? "★ 强力捡漏" : "+ 可捡漏") + " " + fmtDisc(r.discount_pct, 1) + "</span>" +
        '<span class="deal-title">' + esc(kindLabel(r)) + " · 目标 ×" + fmtIsk(r.qty) + "</span>" +
        '<span class="deal-id">合同 #' + r.contract_id + " · " + remainText(r.expires) + "</span>" +
        "</div>" +
        '<div class="deal-nums">' +
        "<span>整包价 <b>" + fmtIsk(r.deal_price) + "</b> ISK</span>" +
        "<span>整包估值 <b>" + fmtIsk(r.market_value) + "</b> ISK</span>" +
        "<span>折合 <b>" + fmtIsk(r.unit_price) + "</b> ISK/个</span>" +
        "</div>" +
        '<div class="deal-loc">位置：' + esc(r.system_name) + "（" + Number(r.sec).toFixed(2) + "）· " + distAll(r, mode) + " · " + esc(r.station) + " · " + esc(r.region_name) + "</div>" +
        (itemText ? '<div class="deal-items">主要物品：' + itemText + (extra.length ? "（" + extra.join("，") + "）" : "") + "</div>" : "") +
        "</div>"
      );
    }).join("");
    return '<div class="deal-list">' + html + "</div>";
  }

  // ----- 市场挂单面板 -----
  function renderMarketPanel(res) {
    const m = res.market;
    if (!m) { $("panel-market").innerHTML = '<div class="empty">本次查询未包含市场挂单。</div>'; return; }
    const st = state.mkt;
    const toolbar =
      '<div class="toolbar">' +
      '<label>排序 <select id="mktSort">' +
      '<option value="price"' + (st.sort === "price" ? " selected" : "") + ">单价从低到高</option>" +
      '<option value="price_desc"' + (st.sort === "price_desc" ? " selected" : "") + ">单价从高到低</option>" +
      '<option value="dist"' + (st.sort === "dist" ? " selected" : "") + ">距离从近到远</option>" +
      '<option value="qty"' + (st.sort === "qty" ? " selected" : "") + ">数量从多到少</option>" +
      "</select></label>" +
      '<label>最高单价(ISK) <input type="number" id="mktMaxPrice" min="0" step="1" style="width:130px" value="' + esc(st.maxPrice) + '" placeholder="不限"></label>' +
      '<label>最少数量 <input type="number" id="mktMinQty" min="0" step="1" style="width:90px" value="' + esc(st.minQty) + '" placeholder="不限"></label>' +
      '<label class="check"><input type="checkbox" id="mktHideCross"' + (st.hideCross ? " checked" : "") + "> 只看本星域</label>" +
      '<label class="check"><input type="checkbox" id="mktHideSusp"' + (st.hideSuspicious ? " checked" : "") + "> 隐藏疑低价</label>" +
      '<span class="spacer"></span><span class="count-note" id="mktCount"></span>' +
      "</div>" +
      '<div id="mktTableWrap"></div>' +
      '<div class="note-box"><b>说明：</b>每个站点只显示其最低价档的挂单；「跨星域」表示该单在市场隔离的其它星域，需要本人飞到该空间站才能买；「疑低价」为价格低于同批中位价 15% 的挂单，多为挂错价或钓鱼单，默认隐藏。' +
      (m.skipped_structures ? " 已跳过 " + m.skipped_structures + " 条玩家建筑挂单（位置不公开）。" : "") + "</div>";
    $("panel-market").innerHTML = toolbar;
    $("mktSort").addEventListener("change", (e) => { st.sort = e.target.value; updateMarketTable(res); });
    $("mktMaxPrice").addEventListener("input", (e) => { st.maxPrice = e.target.value; updateMarketTable(res); });
    $("mktMinQty").addEventListener("input", (e) => { st.minQty = e.target.value; updateMarketTable(res); });
    $("mktHideCross").addEventListener("change", (e) => { st.hideCross = e.target.checked; updateMarketTable(res); });
    $("mktHideSusp").addEventListener("change", (e) => { st.hideSuspicious = e.target.checked; updateMarketTable(res); });
    updateMarketTable(res);
  }
  function updateMarketTable(res) {
    const m = res.market;
    const mode = res.mode;
    const st = state.mkt;
    let rows = (m.rows || []).slice();
    const core = marketCore(rows);
    const med = median(core.map((r) => r.price));
    if (st.hideSuspicious) rows = rows.filter((r) => !r.suspicious);
    if (st.hideCross) rows = rows.filter((r) => !r.cross_region);
    const maxP = Number(st.maxPrice);
    if (st.maxPrice !== "" && !isNaN(maxP)) rows = rows.filter((r) => r.price <= maxP);
    const minQ = Number(st.minQty);
    if (st.minQty !== "" && !isNaN(minQ)) rows = rows.filter((r) => r.vol >= minQ);
    const md = (r) => (mode === "ly" ? (r.ly == null ? 1e9 : r.ly) : (r.jumps == null ? 1e9 : r.jumps));
    if (st.sort === "price_desc") rows.sort((a, b) => b.price - a.price);
    else if (st.sort === "dist") rows.sort((a, b) => md(a) - md(b) || a.price - b.price);
    else if (st.sort === "qty") rows.sort((a, b) => b.vol - a.vol || a.price - b.price);
    else rows.sort((a, b) => a.price - b.price || md(a) - md(b));
    $("mktCount").textContent = "共 " + (m.rows || []).length + " 条，显示 " + rows.length + " 条";
    const wrap = $("mktTableWrap");
    if (!rows.length) { wrap.innerHTML = '<div class="empty">没有符合条件的卖单</div>'; return; }
    const body = rows.map((r, i) => {
      const flags = [];
      if (r.cross_region) flags.push('<span class="flag cross">跨星域</span>');
      if (r.suspicious) flags.push('<span class="flag susp">疑低价</span>');
      if (med && r.price > 0 && !r.suspicious) {
        const diff = r.price / med - 1;
        if (diff <= -0.2) flags.push('<span class="flag cheap">比中位价低 ' + Math.abs(diff * 100).toFixed(0) + "%</span>");
        else if (diff >= 0.5) flags.push('<span class="flag pricey">比中位价高 ' + (diff * 100).toFixed(0) + "%</span>");
      }
      return (
        "<tr" + (r.suspicious ? ' style="opacity:.62"' : "") + ">" +
        "<td class='num'>" + (i + 1) + "</td>" +
        "<td class='num'><b>" + fmtIsk(r.price) + "</b></td>" +
        "<td class='num'>" + fmtIsk(r.vol) + "</td>" +
        "<td class='num nowrap'>" + distMain(r, mode) + "</td>" +
        "<td class='nowrap'>" + esc(r.system_name) + "</td>" +
        "<td class='num sec " + secClass(r.sec) + "'>" + Number(r.sec).toFixed(2) + "</td>" +
        "<td>" + esc(r.station) + "</td>" +
        "<td class='nowrap'>" + esc(r.region_name) + "</td>" +
        "<td>" + flags.join("") + "</td>" +
        "</tr>"
      );
    }).join("");
    wrap.innerHTML =
      '<div class="table-wrap"><table><thead><tr>' +
      '<th class="num">#</th><th class="num">单价(ISK)</th><th class="num">数量</th><th class="num">距离</th>' +
      "<th>星系</th><th class=\"num\">安全</th><th>空间站</th><th>星域</th><th>备注</th>" +
      "</tr></thead><tbody>" + body + "</tbody></table></div>";
  }

  // ----- 公开合同面板 -----
  function renderContractsPanel(res) {
    const c = res.contracts;
    if (!c) { $("panel-contracts").innerHTML = '<div class="empty">本次查询未包含公开合同。</div>'; return; }
    const st = state.ctr;
    const toolbar =
      '<div class="toolbar">' +
      '<label>排序 <select id="ctrSort">' +
      '<option value="unit"' + (st.sort === "unit" ? " selected" : "") + ">折合单价从低到高</option>" +
      '<option value="deal"' + (st.sort === "deal" ? " selected" : "") + ">整包价从低到高</option>" +
      '<option value="discount"' + (st.sort === "discount" ? " selected" : "") + ">折扣最大优先</option>" +
      '<option value="dist"' + (st.sort === "dist" ? " selected" : "") + ">距离从近到远</option>" +
      "</select></label>" +
      '<label>类型 <select id="ctrKind">' +
      '<option value="all"' + (st.kind === "all" ? " selected" : "") + ">全部</option>" +
      '<option value="item_exchange"' + (st.kind === "item_exchange" ? " selected" : "") + ">一口价</option>" +
      '<option value="auction_buyout"' + (st.kind === "auction_buyout" ? " selected" : "") + ">拍卖·买断</option>" +
      '<option value="auction_bid"' + (st.kind === "auction_bid" ? " selected" : "") + ">拍卖·出价</option>" +
      "</select></label>" +
      '<label class="check"><input type="checkbox" id="ctrOnlyDeals"' + (st.onlyDeals ? " checked" : "") + "> 只看捡漏（≤60%）</label>" +
      '<label class="check"><input type="checkbox" id="ctrOnlyTarget"' + (st.onlyTarget ? " checked" : "") + "> 只看仅含目标物品</label>" +
      '<label class="check"><input type="checkbox" id="ctrHideSusp"' + (st.hideSuspicious ? " checked" : "") + "> 隐藏异常单价</label>" +
      '<span class="spacer"></span><span class="count-note" id="ctrCount"></span>' +
      "</div>" +
      '<div id="ctrTableWrap"></div><div id="ctrStructureWrap"></div>';
    $("panel-contracts").innerHTML = toolbar;
    $("ctrSort").addEventListener("change", (e) => { st.sort = e.target.value; updateContractTable(res); });
    $("ctrKind").addEventListener("change", (e) => { st.kind = e.target.value; updateContractTable(res); });
    $("ctrOnlyDeals").addEventListener("change", (e) => { st.onlyDeals = e.target.checked; updateContractTable(res); });
    $("ctrOnlyTarget").addEventListener("change", (e) => { st.onlyTarget = e.target.checked; updateContractTable(res); });
    $("ctrHideSusp").addEventListener("change", (e) => { st.hideSuspicious = e.target.checked; updateContractTable(res); });
    updateContractTable(res);
  }
  function contractMatchesKind(r, kind) {
    if (kind === "all") return true;
    if (kind === "item_exchange") return r.type === "item_exchange";
    if (kind === "auction_buyout") return r.type === "auction" && !!r.buyout;
    if (kind === "auction_bid") return r.type === "auction" && !r.buyout;
    return true;
  }
  function updateContractTable(res) {
    const c = res.contracts;
    const mode = res.mode;
    const st = state.ctr;
    const all = c.rows || [];
    let rows = all.slice();
    if (st.hideSuspicious) rows = rows.filter((r) => !r.suspicious);
    rows = rows.filter((r) => contractMatchesKind(r, st.kind));
    if (st.onlyDeals) rows = rows.filter((r) => r.good_deal);
    if (st.onlyTarget) rows = rows.filter((r) => r.extra_lines === 0);
    const dkey = (r) => (mode === "ly" ? (r.ly == null ? 1e9 : r.ly) : (r.jumps == null ? 1e9 : r.jumps)) + (r.price / 1e15);
    if (st.sort === "deal") rows.sort((a, b) => a.deal_price - b.deal_price || dkey(a) - dkey(b));
    else if (st.sort === "discount") rows.sort((a, b) => (a.ratio === null ? 9 : a.ratio) - (b.ratio === null ? 9 : b.ratio));
    else if (st.sort === "dist") rows.sort((a, b) => dkey(a) - dkey(b) || a.unit_price - b.unit_price);
    else rows.sort((a, b) => a.unit_price - b.unit_price || dkey(a) - dkey(b));
    $("ctrCount").textContent = "共 " + all.length + " 条，显示 " + rows.length + " 条";
    const wrap = $("ctrTableWrap");
    const info = [];
    info.push("未过期公开合同 <b>" + c.contracts_listed + "</b> 条");
    info.push("含目标的 NPC 站合同 <b>" + all.length + "</b> 条");
    info.push("建筑合同 <b>" + c.structure_count + "</b> 条（位置不公开）");
    info.push("扫描星域：" + (c.selected_regions || []).map((x) => esc(x[1])).join("、"));
    if (c.skipped_regions && c.skipped_regions.length) {
      info.push("未扫描：" + c.skipped_regions.map((x) => esc(x[1])).join("、") + "（可在顶部勾选更多星域）");
    }
    if (c.item_errors) info.push("明细抓取失败 " + c.item_errors + " 条");
    if (!rows.length) {
      wrap.innerHTML = '<div class="note-box" style="margin-bottom:10px">' + info.join("；") + "</div>" + '<div class="empty">没有符合条件的公开合同</div>';
      renderStructureContracts(res);
      return;
    }
    const body = [];
    rows.forEach((r, i) => {
      const flags = [];
      if (r.cross_region) flags.push('<span class="flag cross">跨星域</span>');
      if (r.suspicious) flags.push('<span class="flag susp">异常单价</span>');
      flags.push(dealFlag(r));
      const bundle = r.extra_lines === 0 ? "仅目标" : "另 " + r.extra_lines + " 行";
      const expanded = !!state.expanded[r.contract_id];
      body.push(
        "<tr" + (r.good_deal ? ' class="deal-row"' : "") + ">" +
        "<td class='num'>" + (i + 1) + "</td>" +
        "<td class='num'><b>" + fmtIsk(r.unit_price) + "</b></td>" +
        "<td><span class='tag " + kindClass(r) + "'>" + kindLabel(r) + "</span></td>" +
        "<td class='num'>" + fmtIsk(r.qty) + "</td>" +
        "<td class='num'>" + fmtIsk(r.deal_price) + "</td>" +
        "<td class='num'>" + (r.market_value ? fmtIsk(r.market_value) : "—") + "</td>" +
        "<td class='num nowrap'>" + fmtDisc(r.discount_pct, 1) + "</td>" +
        "<td class='num nowrap'>" + distMain(r, mode) + "</td>" +
        "<td class='nowrap'>" + esc(r.system_name) + " <span class='sec " + secClass(r.sec) + "'>" + Number(r.sec).toFixed(2) + "</span></td>" +
        "<td>" + esc(r.station) + "</td>" +
        "<td class='nowrap'>" + esc(r.region_name) + "</td>" +
        "<td class='nowrap'>" + bundle + (r.blueprint_copy ? "/蓝图" : "") + "</td>" +
        "<td class='nowrap'>" + remainText(r.expires) + "</td>" +
        "<td class='nowrap'>" + flags.join(" ") + ' <button type="button" class="btn small ghost" data-toggle="' + r.contract_id + '">' + (expanded ? "收起" : "明细") + "</button></td>" +
        "</tr>"
      );
      if (expanded) body.push(contractDetailRow(r, mode));
    });
    wrap.innerHTML =
      '<div class="note-box" style="margin-bottom:10px">' + info.join("；") + "</div>" +
      '<div class="table-wrap"><table><thead><tr>' +
      '<th class="num">#</th><th class="num">折合单价</th><th>类型</th><th class="num">目标数</th>' +
      '<th class="num">整包价</th><th class="num">整包估值</th><th class="num">折扣</th><th class="num">距离</th>' +
      "<th>星系（安全）</th><th>空间站</th><th>星域</th><th>包内</th><th>到期</th><th>估值 / 明细</th>" +
      "</tr></thead><tbody>" + body.join("") + "</tbody></table></div>";
    wrap.querySelectorAll("[data-toggle]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.dataset.toggle;
        state.expanded[id] = !state.expanded[id];
        updateContractTable(res);
      });
    });
    renderStructureContracts(res);
  }
  function contractDetailRow(r, mode) {
    const v = r.valuation || {};
    const DETAIL_MAX = 30;
    const allLines = r.lines || [];
    const shownLines = allLines.slice(0, DETAIL_MAX);
    const hiddenLines = allLines.length - shownLines.length;
    const lines = shownLines.map((ln) => {
      const bp = ln.blueprint ? ' <span class="flag">蓝图</span>' : "";
      return (
        "<tr><td>" + esc(ln.name) + bp + "</td><td class='num'>" + fmtIsk(ln.qty) + "</td>" +
        "<td class='num'>" + (ln.unit === null || ln.unit === undefined ? "—" : fmtIsk(ln.unit)) + "</td>" +
        "<td class='num'>" + (ln.value === null || ln.value === undefined ? "—" : fmtIsk(ln.value)) + "</td>" +
        "<td>" + esc(ln.source || "") + "</td></tr>"
      );
    }).join("");
    const pay = r.type === "item_exchange"
      ? "一口价 " + fmtIsk(r.price) + " ISK"
      : "拍卖：当前出价 " + fmtIsk(r.price) + " ISK" + (r.buyout ? "，买断 " + fmtIsk(r.buyout) + " ISK（按买断价折算）" : "（无买断价，按当前出价折算）");
    const summary =
      "合同编号 " + r.contract_id + (r.title ? " · 标题：" + esc(r.title) : "") + " · " + pay +
      (r.market_value ? " · 整包估值 " + fmtIsk(r.market_value) + " ISK（折扣 " + fmtDisc(r.discount_pct, 1) + "，估值口径见下表）" : " · 无法估值") +
      (v.lines_unvalued ? " · " + v.lines_unvalued + " 行无报价物品未计入" : "") +
      (v.lines_blueprint ? " · " + v.lines_blueprint + " 行蓝图未计入" : "") +
      " · " + distAll(r, mode) + " · " + esc(r.station);
    return (
      '<tr class="detail-row"><td colspan="14">' +
      '<div class="detail-note" style="margin-top:0;margin-bottom:8px;color:var(--muted)">' + summary + "</div>" +
      '<div class="detail-scroll">' +
      '<table class="detail-table"><thead><tr><th>物品</th><th class="num">数量</th><th class="num">估算单价(ISK)</th><th class="num">小计(ISK)</th><th>估价来源</th></tr></thead>' +
      "<tbody>" + lines + "</tbody></table></div>" +
      (hiddenLines > 0 ? '<div class="detail-note">仅显示估值最高的 ' + DETAIL_MAX + " 行，另有 " + hiddenLines + " 行未显示（价值较低或无报价）。</div>" : "") +
      '<div class="detail-note">整包估值按合同所在星域最低可信卖单逐项计价，取不到时退回全服日均价；蓝图不单独估值。整包常捆绑其它物品，买前请核对。</div>' +
      "</td></tr>"
    );
  }
  function renderStructureContracts(res) {
    const c = res.contracts;
    const wrap = $("ctrStructureWrap");
    if (!wrap) return;
    const rows = c.structure_rows || [];
    if (!rows.length) { wrap.innerHTML = ""; return; }
    const body = rows.map((r, i) => (
      "<tr><td class='num'>" + (i + 1) + "</td><td class='num'>" + fmtIsk(r.unit_price) + "</td><td><span class='tag " + kindClass(r) + "'>" + kindLabel(r) + "</span></td>" +
      "<td class='num'>" + fmtIsk(r.qty) + "</td><td class='num'>" + fmtIsk(r.deal_price) + "</td><td class='nowrap'>" + esc(r.region_name) + "</td>" +
      "<td class='nowrap'>" + remainText(r.expires) + "</td><td>" + esc(r.title || "") + "</td></tr>"
    )).join("");
    wrap.innerHTML =
      '<div class="section-title">建筑合同 <span class="hint">玩家建筑里的合同，ESI 不公开建筑对应星系，算不出距离，仅列星域与价格参考</span></div>' +
      '<div class="table-wrap"><table><thead><tr><th class="num">#</th><th class="num">折合单价</th><th>类型</th><th class="num">目标数</th><th class="num">整包价</th><th>星域</th><th>到期</th><th>标题</th></tr></thead><tbody>' +
      body + "</tbody></table></div>";
  }

  // ----- 价格分析 -----
  function renderAnalysis(res) {
    const mode = res.mode;
    const m = res.market;
    const c = res.contracts;
    const mRows = m ? m.rows || [] : [];
    const cRows = c ? c.rows || [] : [];
    const mCore = marketCore(mRows);
    const cCore = contractCore(cRows);
    const html = [];
    if (m) {
      html.push('<div class="section-title">市场挂单价格分析</div>');
      if (!mCore.length) {
        html.push('<div class="empty">范围内没有可分析的市场卖单</div>');
      } else {
        const ps = mCore.map((r) => r.price).sort((a, b) => a - b);
        const sum = ps.reduce((a, b) => a + b, 0);
        const medianP = median(ps);
        const minP = ps[0], maxP = ps[ps.length - 1];
        const suspiciousN = mRows.filter((r) => r.suspicious).length;
        html.push(
          '<div class="stat-grid">' +
          stat("有效报价站点", String(mCore.length) + " 个", (suspiciousN ? "另有疑低价 " + suspiciousN + " 条" : "")) +
          stat("最低单价", fmtIsk(minP) + " ISK") +
          stat("中位单价", fmtIsk(medianP) + " ISK") +
          stat("平均单价", fmtIsk(Math.round(sum / ps.length)) + " ISK") +
          stat("最高单价", fmtIsk(maxP) + " ISK") +
          stat("最高 / 最低", (maxP / minP).toFixed(1) + " 倍") +
          "</div>"
        );
        const bins = 7;
        const span = maxP - minP;
        let histHtml = '<div class="empty">价格全相同，无法分箱</div>';
        if (span > 0) {
          const bucket = span / bins;
          const counts = new Array(bins).fill(0);
          ps.forEach((p) => { let idx = Math.floor((p - minP) / bucket); if (idx >= bins) idx = bins - 1; counts[idx] += 1; });
          const cMax = Math.max.apply(null, counts);
          const cols = counts.map((cnt, i) => {
            const lo = minP + bucket * i;
            const hi = lo + bucket;
            const h = cMax ? Math.max(3, Math.round(cnt / cMax * 150)) : 0;
            return '<div class="hist-col"><div class="hist-bar" style="height:' + h + 'px">' + (cnt ? "<span>" + cnt + "</span>" : "") + "</div>" +
              '<div class="hist-label">' + fmtShort(lo) + "<br>~" + fmtShort(hi) + "</div></div>";
          }).join("");
          histHtml = '<div class="hist">' + cols + "</div>";
        }
        const byReg = {};
        mCore.forEach((r) => { const k = r.region_name; if (!byReg[k] || r.price < byReg[k].price) byReg[k] = r; });
        const regs = Object.keys(byReg).map((k) => byReg[k]).sort((a, b) => a.price - b.price);
        const regMax = regs.length ? regs[regs.length - 1].price : 1;
        const regBars = regs.map((r) => (
          '<div class="bar-row"><div title="' + esc(r.region_name) + '">' + esc(r.region_name) +
          '<div style="color:var(--muted-2);font-size:11px">' + esc(r.system_name) + " · " + distMain(r, mode) + "</div></div>" +
          '<div class="bar-track"><div class="bar-fill" style="width:' + Math.max(3, Math.round(r.price / regMax * 100)) + '%"></div></div>' +
          '<div class="bar-val">' + fmtIsk(r.price) + "</div></div>"
        )).join("");
        html.push('<div class="analysis-grid">' +
          '<div><div class="section-title">价格分布 <span class="hint">按站点的最低价分 ' + bins + " 档</span></div>" + histHtml + "</div>" +
          '<div><div class="section-title">各星域最低价</div>' + (regBars || '<div class="empty">无</div>') + "</div></div>");
        html.push('<div class="section-title">按距离分档的最低价</div>' + bandTable(mCore, mode, Number(m.value)));
      }
    }
    if (c) {
      html.push('<div class="section-title">公开合同价格分析</div>');
      if (!cRows.length) {
        html.push('<div class="empty">已扫描星域里没有含目标物品的合同</div>');
      } else {
        const valRows = cRows.filter((r) => r.ratio !== null && r.ratio !== undefined);
        const deals = dealsOf(cRows);
        const ratios = valRows.map((r) => r.ratio).sort((a, b) => a - b);
        const medRatio = median(ratios);
        html.push(
          '<div class="stat-grid">' +
          stat("含目标合同", cRows.length + " 条", "可估值 " + valRows.length + " 条") +
          stat("最低折合单价", fmtIsk(Math.min.apply(null, cCore.map((r) => r.unit_price))) + " ISK") +
          stat("中位折合单价", fmtIsk(median(cCore.map((r) => r.unit_price))) + " ISK") +
          stat("折扣中位数", medRatio === null ? "—" : fmtPct(1 - medRatio, 1), "折扣 = 1 − 整包价 ÷ 估值") +
          stat("可捡漏（≤60%）", deals.length + " 条") +
          stat("强力捡漏（≤50%）", deals.filter((r) => r.strong_deal).length + " 条") +
          "</div>"
        );
        if (valRows.length) {
          const dealsHtml = deals.length ? dealsList(deals, mode) : '<div class="empty">没有整包要价 ≤ 整包估值 60% 的合同</div>';
          html.push('<div class="section-title">捡漏合同（按折扣从大到小）</div>' + dealsHtml);
        } else {
          html.push('<div class="empty">本次未做整包估值（可在顶部勾选「合同整包估值与捡漏」后重新查询）</div>');
        }
        const unitPs = cCore.map((r) => r.unit_price).sort((a, b) => a - b);
        if (unitPs.length) {
          html.push('<div class="note-box">折合单价区间：<b>' + fmtIsk(unitPs[0]) + "</b> ~ <b>" + fmtIsk(unitPs[unitPs.length - 1]) + "</b> ISK/个；中位 <b>" + fmtIsk(median(unitPs)) + "</b> ISK/个。</div>");
        }
      }
    }
    if (m && c && mCore.length && cCore.length) {
      const mp = bestBy(mCore, (r) => r.price);
      const cu = bestBy(cCore, (r) => r.unit_price);
      const diff = (cu.unit_price / mp.price - 1) * 100;
      html.push('<div class="section-title">合同与市场对比</div><div class="cards">' +
        '<div class="card"><div class="card-label">市场最低卖单</div><div class="card-main">' + fmtIsk(mp.price) + ' <span style="font-size:13px;color:var(--muted)">ISK/个</span></div>' +
        '<div class="card-sub">' + esc(mp.system_name) + " · " + distMain(mp, mode) + " · 数量 " + fmtIsk(mp.vol) + "</div></div>" +
        '<div class="card"><div class="card-label">合同最低折合单价</div><div class="card-main" style="color:var(--accent-2)">' + fmtIsk(cu.unit_price) + ' <span style="font-size:13px;color:var(--muted)">ISK/个</span></div>' +
        '<div class="card-sub">' + esc(cu.system_name) + " · " + distMain(cu, mode) + " · " + esc(kindLabel(cu)) + "</div></div>" +
        '<div class="card"><div class="card-label">结论</div><div class="card-main" style="color:' + (diff <= 0 ? "var(--accent)" : "var(--red)") + '">' + (diff <= 0 ? "合同便宜 " : "合同贵 ") + Math.abs(diff).toFixed(1) + "%</div>" +
        '<div class="card-sub">对比对象：目标物品单价（合同整包还可能含其它物品，实际价值看「整包估值 / 折扣」）</div></div></div>');
    }
    if (!html.length) html.push('<div class="empty">本次查询没有可分析的数据</div>');
    $("panel-analysis").innerHTML = html.join("");
  }

  // ===================== 捡漏专区 =====================
  function currentShip() {
    const sel = $("dShip");
    const ships = (state.deals.meta && state.deals.meta.ships) || [];
    return ships.find((s) => s.key === sel.value) || ships[0] || { base_ly: 3.5, name: "无畏舰", examples: "" };
  }
  function updateDealsRangeHint() {
    const ship = currentShip();
    const jdc = Number($("dJdc").value || 0);
    const per = (state.deals.meta && state.deals.meta.jdc && state.deals.meta.jdc.per_level) || 0.2;
    const auto = ship.base_ly * (1 + per * jdc);
    $("dRange").placeholder = auto.toFixed(2) + " 光年（自动）";
    $("dRangeHint").textContent = "自动：基础 " + ship.base_ly + " 光年 × (1 + " + Math.round(per * 100) + "% × " + jdc + ") = " + auto.toFixed(2) + " 光年；手填数字则以手填为准";
    $("dShipHint").textContent = "常见：" + (ship.examples || "—");
  }
  async function loadDealsMeta() {
    try {
      const d = await apiGet("/api/deals/meta");
      state.deals.meta = d;
      const shipSel = $("dShip"), jdcSel = $("dJdc");
      if (!shipSel.options.length) {
        shipSel.innerHTML = d.ships.map((s) => '<option value="' + esc(s.key) + '">' + esc(s.name) + "（基础 " + s.base_ly + " 光年）</option>").join("");
        shipSel.value = (d.ships.find((s) => s.key === "dreadnought") || d.ships[0]).key;
        jdcSel.innerHTML = d.jdc.levels.map((lv) => '<option value="' + lv + '">' + lv + " 级" + (lv === d.jdc.default ? "（默认）" : "") + "</option>").join("");
        jdcSel.value = String(d.jdc.default);
      }
      updateDealsRangeHint();
      renderDealsStatus(d.status);
      if (d.me) { state.me = d.me; renderAuth(); }
    } catch (e) {
      $("dStatus").textContent = "读取索引状态失败：" + e.message;
    }
  }
  function renderDealsStatus(st) {
    if (!st) return;
    if (!st.indexed) {
      $("dStatus").textContent = "尚未建立全宇宙合同索引：请先点「同步全宇宙合同」（首次约 40~60 分钟）";
      return;
    }
    const t = st.last_sync ? dateText(st.last_sync) : "—";
    $("dStatus").innerHTML = "已索引有效合同 <b>" + st.active + "</b> 条 · 历史记录 <b>" + (st.history_total || 0) + "</b> 条（疑似成交 " + (st.history_ended_early || 0) + "）· 上次同步 " + t;
  }
  async function runDealsSync() {
    hideErr("deals");
    const btn = $("btnSync");
    btn.disabled = true; btn.textContent = "同步中…";
    showProg("deals", 0, "正在启动全宇宙合同同步…");
    try {
      const r = await apiPost("/api/deals/sync", {});
      pollJob(r.job_id, {
        progress: (pct, text) => showProg("deals", pct, text),
        done: async (res) => {
          btn.disabled = false; btn.textContent = "同步全宇宙合同";
          showProg("deals", 100, "同步完成：" + (res ? ("有效合同 " + res.contracts_listed + " 条，新抓取 " + res.new_fetched + " 条，到期前下架 " + (res.ended_early || 0) + " 条，过期 " + (res.expired || 0) + " 条") : ""));
          await loadDealsMeta();
          setTimeout(() => hideProg("deals"), 2500);
        },
        error: (msg) => {
          btn.disabled = false; btn.textContent = "同步全宇宙合同";
          $("dProgressFill").classList.add("error"); showErr("deals", msg);
        },
      });
    } catch (e) {
      btn.disabled = false; btn.textContent = "同步全宇宙合同";
      showErr("deals", e.message);
    }
  }
  async function runDealsQuery() {
    hideErr("deals");
    const body = {
      origin: $("dOrigin").value.trim() || "Ontorn",
      ship: $("dShip").value,
      jdc: Number($("dJdc").value),
      range: $("dRange").value.trim() || null,
      max_ratio: Number($("dMaxRatio").value),
      item: $("dItem").value.trim(),
      include_out_of_range: $("dOutRange").checked,
    };
    const btn = $("btnDeals");
    btn.disabled = true; btn.textContent = "扫描中…";
    showProg("deals", 0, "正在提交捡漏扫描…");
    $("dealsResults").innerHTML = "";
    try {
      const r = await apiPost("/api/deals/query", body);
      pollJob(r.job_id, {
        progress: (pct, text) => showProg("deals", pct, text),
        done: (res) => {
          btn.disabled = false; btn.textContent = "开始捡漏";
          state.deals.result = res;
          state.deals.expanded = {};
          renderDeals(res);
          setTimeout(() => hideProg("deals"), 1000);
        },
        error: (msg) => {
          btn.disabled = false; btn.textContent = "开始捡漏";
          $("dProgressFill").classList.add("error"); showErr("deals", msg);
        },
      });
    } catch (e) {
      btn.disabled = false; btn.textContent = "开始捡漏";
      showErr("deals", e.message);
    }
  }
  function renderDeals(res) {
    const ship = res.ship || {};
    const idx = res.index || {};
    const scopeText = ship.override ? ("手填 " + Number(res.max_ly).toFixed(2) + " 光年") : (Number(res.max_ly).toFixed(2) + " 光年");
    const head = [];
    head.push("<span>起点：<strong>" + esc(res.origin.name) + "</strong>（" + esc(res.origin.region_name) + "，安全 " + Number(res.origin.sec).toFixed(2) + "）</span>");
    head.push('<span class="tag accent">' + esc(ship.name || "") + " · 校对 " + (ship.jdc != null ? ship.jdc : "—") + " 级 · 范围 " + scopeText + "</span>");
    if (res.item) head.push("<span>物品筛选：<strong>" + esc(res.item.name) + "</strong></span>");
    head.push("<span>折扣上限 " + (res.max_ratio >= 5 ? "不限" : (res.max_ratio * 10).toFixed(0) + " 折") + "</span>");
    head.push("<span>索引有效合同 " + (idx.active_contracts || 0) + " 条，范围内 " + (idx.within_range || 0) + " 条</span>");
    head.push("<span>耗时 " + res.elapsed + " 秒</span>");

    const rows = res.rows || [];
    const html = [];
    html.push('<div class="result-head">' + head.join("") + "</div>");
    const strongN = rows.filter((r) => r.strong_deal).length;
    const bestSaved = rows.reduce((m, r) => Math.max(m, r.saved || 0), 0);
    const bestRow = rows.length ? rows[0] : null;
    const cards = [];
    cards.push('<div class="card"><div class="card-label">命中合同（≤ ' + (res.max_ratio * 10).toFixed(0) + " 折）</div>" +
      '<div class="card-main">' + res.matched + ' <span style="font-size:13px;color:var(--muted)">条</span></div>' +
      '<div class="card-sub">当前显示 ' + res.returned + " 条；其中 ≤5 折 <b>" + strongN + "</b> 条</div></div>");
    if (bestRow) {
      cards.push('<div class="card deal"><div class="card-label">最佳折扣</div>' +
        '<div class="card-main">' + (bestRow.ratio * 10).toFixed(1) + ' 折</div>' +
        '<div class="card-sub">整包价 <b>' + fmtIsk(bestRow.deal_price) + "</b> / 估值 <b>" + fmtIsk(bestRow.market_value) + "</b> ISK<br>" + esc(bestRow.system_name) + " · " + distAll(bestRow, "ly") + "</div></div>");
    }
    cards.push('<div class="card"><div class="card-label">单条最大省下</div>' +
      '<div class="card-main" style="color:var(--accent)">' + fmtIsk(bestSaved) + ' <span style="font-size:13px;color:var(--muted)">ISK</span></div>' +
      '<div class="card-sub">估值 − 整包价；估值按本星域最低卖单逐项精算</div></div>');
    cards.push('<div class="card"><div class="card-label">未纳入统计</div>' +
      '<div class="card-main" style="font-size:16px;color:var(--muted)">' + (idx.unknown_position || 0) + " 条位置未知</div>" +
      '<div class="card-sub">玩家建筑合同没有公开星系位置，无法算距离；' + (res.include_out_of_range ? "已包含范围外合同" : "范围外合同 " + (idx.out_of_range_skipped || 0) + " 条已过滤") + "</div></div>");
    html.push('<div class="cards">' + cards.join("") + "</div>");

    const toolbar =
      '<div class="toolbar">' +
      '<label>排序 <select id="dSort">' +
      '<option value="zhe"' + (state.deals.sort === "zhe" ? " selected" : "") + ">折扣最大优先</option>" +
      '<option value="saved"' + (state.deals.sort === "saved" ? " selected" : "") + ">省得最多优先</option>" +
      '<option value="dist"' + (state.deals.sort === "dist" ? " selected" : "") + ">距离最近优先</option>" +
      '<option value="deal"' + (state.deals.sort === "deal" ? " selected" : "") + ">整包价最低优先</option>" +
      "</select></label>" +
      '<label class="check"><input type="checkbox" id="dOnlyStrong"' + (state.deals.onlyStrong ? " checked" : "") + "> 只看 ≤ 5 折（强力捡漏）</label>" +
      (res.include_out_of_range ? '<label class="check"><input type="checkbox" id="dInRangeOnly"' + (state.deals.inRangeOnly ? " checked" : "") + "> 只看旗舰范围内</label>" : "") +
      '<span class="spacer"></span><span class="count-note" id="dListCount"></span>' +
      "</div>";
    html.push('<div id="dealsListTop">' + toolbar + "</div>");
    html.push('<div id="dealsListWrap"></div>');
    html.push(
      '<div class="note-box">' +
      "<b>折数：</b>折 = 整包要价 ÷ 整包估值 × 10（例如 5.5 折 = 只卖市场估值的 55%）。" +
      "整包估值先按全服日均价粗筛候选，再对候选逐项用「合同所在星域最低可信卖单」精算（取不到退回全服日均价），蓝图不单独估值。" +
      "<b>距离：</b>跳跃数按星门最短路，光年按星系坐标直线距离；范围 = 舰船基础跳跃距离 ×（1 + 20% × 跳跃引擎校对等级）——例如无畏舰基础 3.5，校对 5 级 = 7.0 光年；也可手动填光年覆盖。" +
      "范围外/玩家建筑合同不显示（建筑合同没有公开的星系位置）。整包常捆绑其它物品，买前点「查看全部明细」核对。" +
      "</div>"
    );
    $("dealsResults").innerHTML = html.join("");

    $("dSort").addEventListener("change", (e) => { state.deals.sort = e.target.value; renderDealsList(res); });
    $("dOnlyStrong").addEventListener("change", (e) => { state.deals.onlyStrong = e.target.checked; renderDealsList(res); });
    const ir = $("dInRangeOnly");
    if (ir) ir.addEventListener("change", (e) => { state.deals.inRangeOnly = e.target.checked; renderDealsList(res); });
    renderDealsList(res);
  }
  function renderDealsList(res) {
    const wrap = $("dealsListWrap");
    if (!wrap) return;
    let rows = (res.rows || []).slice();
    if (state.deals.onlyStrong) rows = rows.filter((r) => r.strong_deal);
    if (state.deals.inRangeOnly) rows = rows.filter((r) => r.in_range);
    if (state.deals.sort === "saved") rows.sort((a, b) => (b.saved || 0) - (a.saved || 0));
    else if (state.deals.sort === "dist") rows.sort((a, b) => (a.ly == null ? 1e9 : a.ly) - (b.ly == null ? 1e9 : b.ly) || a.ratio - b.ratio);
    else if (state.deals.sort === "deal") rows.sort((a, b) => a.deal_price - b.deal_price || a.ratio - b.ratio);
    else rows.sort((a, b) => a.ratio - b.ratio || (b.saved || 0) - (a.saved || 0));
    $("dListCount").textContent = "显示 " + rows.length + " 条 / 共 " + res.matched + " 条";
    if (!rows.length) {
      wrap.innerHTML = '<div class="empty">没有符合条件的合同。可以放宽「折扣上限」、换一种舰船类型（更大跳跃距离）、或同步更多星域后再试。</div>';
      return;
    }
    const cards = rows.map((r) => {
      const z = fmtZhe(r.ratio);
      const strong = r.strong_deal;
      const top = (r.lines || []).filter((x) => x.value).slice(0, 4);
      const extraN = (r.lines_total || 0) - top.length;
      const itemsHtml = top.map((x) =>
        '<span class="item-chip"><b>' + esc(x.name) + "</b> ×" + fmtIsk(x.qty) +
        (x.value != null ? " ≈ " + fmtIsk(x.value) : "") + '<span class="src">' + esc(x.source || "") + "</span></span>"
      ).join("") + (extraN > 0 ? '<span class="count-note">…另 ' + extraN + " 行</span>" : "");
      const expanded = !!state.deals.expanded[r.contract_id];
      return (
        '<div class="deal-card' + (strong ? " strong-glow" : " minor") + (r.in_range === false ? " dim" : "") + '">' +
        '<div class="deal-top">' +
        '<span class="zhe-badge ' + z.cls + '">' + esc(z.text) + "</span>" +
        '<span class="tag ' + kindClass(r) + '">' + kindLabel(r) + "</span>" +
        '<span class="deal-title">' + (strong ? "★ 强力捡漏" : (r.good_deal ? "可捡漏" : esc(r.level))) + " · 合同 #" + r.contract_id + "</span>" +
        '<span class="deal-id">到期 ' + remainText(r.expires) + (r.in_range === false ? " · <b style='color:var(--amber)'>超出旗舰范围</b>" : "") + "</span>" +
        "</div>" +
        '<div class="deal-nums">' +
        "<span>整包价 <b>" + fmtIsk(r.deal_price) + "</b> ISK" + (r.type === "auction" ? (r.buyout ? "（买断）" : "（当前出价）") : "") + "</span>" +
        "<span>整包估值 <b>" + fmtIsk(r.market_value) + "</b> ISK</span>" +
        "<span>省下 <b>" + fmtIsk(r.saved) + "</b> ISK</span>" +
        "<span>是市场估价的 <b>" + esc(z.text) + "</b></span>" +
        "</div>" +
        '<div class="deal-loc">跳跃数 <b>' + (r.jumps != null ? r.jumps + " 跳" : "—") + "</b> · 光年 <b>" + (r.ly != null ? Number(r.ly).toFixed(2) + " 光年" : "—") +
        "</b> · 星系 " + esc(r.system_name) + "（" + Number(r.sec).toFixed(2) + "）· " + esc(r.station) + " · 星域 " + esc(r.region_name) + "</div>" +
        '<div class="deal-items">合同内容：' + (itemsHtml || '<span class="count-note">无明细</span>') + "</div>" +
        '<div class="deal-actions">' +
        '<button type="button" class="btn small ghost" data-ddeal="' + r.contract_id + '">' + (expanded ? "收起明细" : "查看全部 " + (r.lines_total || 0) + " 行明细") + "</button>" +
        (r.lines_unvalued || r.lines_blueprint ? '<span class="count-note">' + (r.lines_unvalued ? r.lines_unvalued + " 行无报价 " : "") + (r.lines_blueprint ? r.lines_blueprint + " 行蓝图未估值" : "") + "</span>" : "") +
        "</div>" +
        (expanded ? dealsDetailHtml(r) : "") +
        "</div>"
      );
    }).join("");
    wrap.innerHTML = '<div class="deal-list">' + cards + "</div>";
    wrap.querySelectorAll("[data-ddeal]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.dataset.ddeal;
        state.deals.expanded[id] = !state.deals.expanded[id];
        renderDealsList(res);
      });
    });
  }
  function dealsDetailHtml(r) {
    const DETAIL_MAX = 60;
    const all = r.lines || [];
    const shown = all.slice(0, DETAIL_MAX);
    const body = shown.map((ln) => (
      "<tr><td>" + esc(ln.name) + (ln.blueprint ? ' <span class="flag">蓝图</span>' : "") + "</td>" +
      "<td class='num'>" + fmtIsk(ln.qty) + "</td>" +
      "<td class='num'>" + (ln.unit == null ? "—" : fmtIsk(ln.unit)) + "</td>" +
      "<td class='num'>" + (ln.value == null ? "—" : fmtIsk(ln.value)) + "</td>" +
      "<td>" + esc(ln.source || "") + "</td></tr>"
    )).join("");
    return '<div class="deal-extra"><div class="detail-scroll"><table class="detail-table"><thead><tr>' +
      '<th>物品</th><th class="num">数量</th><th class="num">估算单价(ISK)</th><th class="num">小计(ISK)</th><th>估价来源</th></tr></thead><tbody>' +
      body + "</tbody></table></div>" +
      (all.length > DETAIL_MAX ? '<div class="detail-note">仅显示估值最高的 ' + DETAIL_MAX + " 行，另有 " + (all.length - DETAIL_MAX) + " 行未显示。</div>" : "") +
      '<div class="detail-note">整包价 ' + fmtIsk(r.deal_price) + " ISK，整包估值 " + fmtIsk(r.market_value) + " ISK，折合 " + fmtZhe(r.ratio).text + "（" + fmtDisc(r.discount_pct, 1) + "）。" +
      "一口价合同成交价即整包价；拍卖合同按买断价折算（无买断价按当前出价）。买前请核对整包内容。</div></div>";
  }

  // ===================== 合同成交记录 =====================
  async function runHistory() {
    const item = $("hItem").value.trim();
    if (!item) { $("historyResults").innerHTML = '<div class="error-box">请填写物品名称</div>'; return; }
    const days = $("hDays").value;
    $("hStatus").textContent = "查询中…";
    try {
      const d = await apiGet("/api/history?item=" + encodeURIComponent(item) + "&days=" + encodeURIComponent(days));
      state.history = { result: d, days: days };
      renderHistory(d);
      $("hStatus").textContent = "";
    } catch (e) {
      $("hStatus").textContent = "";
      $("historyResults").innerHTML = '<div class="error-box">' + esc(e.message) + "</div>";
    }
  }
  function renderHistory(d) {
    const wrap = $("historyResults");
    const cards = [];
    const sa = d.stats_all;
    const se = d.stats_ended;
    cards.push('<div class="stat"><div class="k">' + esc(d.item ? d.item.name : "物品") + ' 历史合同</div><div class="v">' + d.total + ' 条</div><div class="k" style="margin-top:2px">近 ' + d.days + " 天出现过的已下架合同</div></div>");
    cards.push('<div class="stat"><div class="k">到期前下架（疑似成交/撤单）</div><div class="v">' + d.ended_early + ' 条</div><div class="k" style="margin-top:2px">自然过期 ' + d.expired + " 条</div></div>");
    cards.push('<div class="stat"><div class="k">疑似成交 · 折合单价中位</div><div class="v">' + (se ? fmtIsk(se.median) + " ISK" : "—") + '</div><div class="k" style="margin-top:2px">' + (se ? "最低 " + fmtIsk(se.min) + " / 最高 " + fmtIsk(se.max) : "暂无到期前下架记录") + "</div></div>");
    cards.push('<div class="stat"><div class="k">全部记录 · 折合单价中位</div><div class="v">' + (sa ? fmtIsk(sa.median) + " ISK" : "—") + '</div><div class="k" style="margin-top:2px">' + (sa ? "样本 " + sa.count + " 条" : "—") + "</div></div>");
    let html = '<div class="stat-grid">' + cards.join("") + "</div>";
    if (!d.rows || !d.rows.length) {
      html += '<div class="empty">近 ' + d.days + " 天没有该物品的历史合同记录。历史来自本工具同步时记录的「已下架/已过期」合同：多执行几次「同步全宇宙合同」（时间间隔越久越能捕捉到到期前成交的合同），历史会逐步积累。</div>";
      wrap.innerHTML = html;
      return;
    }
    const body = d.rows.map((r, i) => {
      const top = (r.lines || []).slice(0, 2).map((x) => esc(x.name) + " ×" + fmtIsk(x.qty)).join("；");
      return (
        "<tr>" +
        "<td class='num'>" + (i + 1) + "</td>" +
        "<td class='date'>" + dateText(r.removed_at) + "</td>" +
        "<td class='nowrap'><span class='tag " + (r.type === "item_exchange" ? "accent" : "amber") + "'>" + (r.type === "item_exchange" ? "一口价" : "拍卖") + "</span></td>" +
        "<td class='num'><b>" + (r.unit_price != null ? fmtIsk(r.unit_price) : "—") + "</b></td>" +
        "<td class='num'>" + fmtIsk(r.qty_target) + "</td>" +
        "<td class='num'>" + fmtIsk(r.deal_price) + "</td>" +
        "<td>" + esc(r.system_name || "—") + " <span class='count-note'>" + esc(r.region_name || "") + "</span></td>" +
        "<td class='nowrap'><span class='flag " + (r.end_reason === "ended_early" ? "deal-good" : "") + "'>" + esc(r.end_reason === "ended_early" ? "疑似成交" : "自然过期") + "</span></td>" +
        "<td>" + (top || "—") + (r.lines_total > 2 ? ' <span class="count-note">…另 ' + (r.lines_total - 2) + " 行</span>" : "") + "</td>" +
        "<td class='nowrap'>#" + r.contract_id + "</td>" +
        "</tr>"
      );
    }).join("");
    html += '<div class="table-wrap"><table><thead><tr>' +
      '<th class="num">#</th><th>下架/过期时间</th><th>类型</th><th class="num">折合单价(ISK)</th><th class="num">数量</th><th class="num">整包价(ISK)</th>' +
      "<th>星系 / 星域</th><th>状态</th><th>合同内容</th><th>合同号</th></tr></thead><tbody>" + body + "</tbody></table></div>";
    html += '<div class="note-box"><b>口径：</b>折合单价 = 整包价 ÷ 该物品数量（整包可能还含其它物品）；「疑似成交」= 合同在到期前就从公开合同列表消失（大概率已成交，也可能是发行人撤单或改价）；' +
      "「自然过期」= 挂到过期时间自动下架。公开合同的历史成交价 ESI 没有官方接口，本表数据来自本工具自己的定时快照，仅供参考。</div>";
    wrap.innerHTML = html;
  }

  // ===================== 页面切换 / 启动 =====================
  function switchPage(name) {
    state.page = name === "deals" ? "deals" : "search";
    document.querySelectorAll(".topnav .navbtn").forEach((b) => b.classList.toggle("active", b.dataset.page === state.page));
    $("pageSearch").classList.toggle("hidden", state.page !== "search");
    $("pageDeals").classList.toggle("hidden", state.page !== "deals");
    if (state.page === "deals" && !state.deals.meta) loadDealsMeta();
    syncWatchButtons();
  }

  function applyQuery() {
    let q;
    try { q = new URLSearchParams(window.location.search); } catch (e) { return; }
    if (q.get("page") === "deals") switchPage("deals");
    if (q.get("mode") === "ly") setMode("ly");
    else if (q.get("mode") === "jumps") setMode("jumps");
    if (q.get("origin")) $("originInput").value = q.get("origin");
    if (q.get("range")) $("rangeInput").value = q.get("range");
    if (q.get("contracts") === "0") $("optContracts").checked = false;
    if (q.get("market") === "0") $("optMarket").checked = false;
    if (q.get("valuation") === "0") $("optValuation").checked = false;
    if (q.get("refresh") === "1") $("optRefresh").checked = true;
    if (q.get("regions")) state.presetRegions = q.get("regions").split(",");
    if (q.get("item")) $("itemInput").value = q.get("item");
    invalidateScope();
    if (q.get("auto") === "1" && q.get("item")) setTimeout(runScan, 250);
  }

  function bind() {
    $("modeSeg").querySelectorAll("button").forEach((b) => b.addEventListener("click", () => setMode(b.dataset.mode)));
    $("rangeInput").addEventListener("change", invalidateScope);
    $("originInput").addEventListener("change", invalidateScope);
    $("searchForm").addEventListener("submit", (e) => { e.preventDefault(); runScan(); });
    $("btnScope").addEventListener("click", () => loadScope(true));
    $("btnScopeAll").addEventListener("click", () => document.querySelectorAll(".scope-check").forEach((el) => { el.checked = true; }));
    $("btnScopeNone").addEventListener("click", () => document.querySelectorAll(".scope-check").forEach((el) => { el.checked = false; }));
    document.querySelectorAll("#tabs .tab").forEach((t) => t.addEventListener("click", () => switchTab(t.dataset.tab)));
    $("itemInput").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); runScan(); } });
    $("btnWatch").addEventListener("click", () => toggleWatchFor("itemInput"));

    document.querySelectorAll(".topnav .navbtn").forEach((b) => b.addEventListener("click", () => switchPage(b.dataset.page)));
    $("dealsForm").addEventListener("submit", (e) => { e.preventDefault(); runDealsQuery(); });
    $("btnSync").addEventListener("click", runDealsSync);
    $("dShip").addEventListener("change", updateDealsRangeHint);
    $("dJdc").addEventListener("change", updateDealsRangeHint);
    $("dBtnWatch").addEventListener("click", () => toggleWatchFor("dItem"));
    $("btnHistory").addEventListener("click", runHistory);
    $("hBtnWatch").addEventListener("click", () => toggleWatchFor("hItem"));
    $("hItem").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); runHistory(); } });

    attachSuggest($("itemInput"), $("itemSug"), {});
    attachSuggest($("dItem"), $("dItemSug"), {});
    attachSuggest($("hItem"), $("hItemSug"), {});
    attachSuggest($("originInput"), $("originSug"), { kind: "system", url: "/api/systems/search", onPick: () => { invalidateScope(); hideErr("search"); } });
    attachSuggest($("dOrigin"), $("dOriginSug"), { kind: "system", url: "/api/systems/search" });
    ["itemInput", "dItem", "hItem"].forEach((id) => $(id).addEventListener("input", () => setTimeout(syncWatchButtons, 0)));
  }

  async function checkHealth() {
    const el = $("serverStatus");
    try {
      await apiGet("/api/health");
      el.textContent = "服务在线";
      el.className = "pill ok";
    } catch (e) {
      el.textContent = "服务未连接";
      el.className = "pill bad";
    }
  }

  function init() {
    initChips();
    bind();
    applyQuery();
    checkHealth();
    loadMe();
    loadWatchlist();
    if (state.page === "deals") loadDealsMeta();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
