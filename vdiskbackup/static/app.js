/* Virtual disk + incremental backup console. */
(() => {
  "use strict";

  const BLOCK_SIZE = 4096;
  const $ = (id) => document.getElementById(id);

  const ui = {
    blockId: $("block-id"),
    blockState: $("block-state"),
    blockRev: $("block-rev"),
    blockNonzero: $("block-nonzero"),
    blockUpdated: $("block-updated"),
    blockBody: $("block-body"),
    writeMode: $("write-mode"),
    preview: $("block-preview"),
    btnRead: $("btn-read"),
    btnWrite: $("btn-write"),
    btnFillZero: $("btn-fill-zero"),
    bulkCount: $("bulk-count"),
    btnBulk: $("btn-bulk"),
    btnRefresh: $("btn-refresh"),
    blockMap: $("block-map"),

    phaseBadge: $("phase-badge"),
    delay: $("delay-ms"),
    btnStart: $("btn-start"),
    btnDelay: $("btn-delay"),
    btnPause: $("btn-pause"),
    btnResume: $("btn-resume"),
    btnAbort: $("btn-abort"),
    btnRetry: $("btn-retry"),
    barFill: $("bar-fill"),
    progressText: $("progress-text"),
    progressSub: $("progress-sub"),
    mExport: $("m-export"),
    mDiskwrite: $("m-diskwrite"),
    mPaused: $("m-paused"),
    mRetained: $("m-retained"),
    mRetainedSub: $("m-retained-sub"),
    mRss: $("m-rss"),
    mRssSub: $("m-rss-sub"),
    mBlocks: $("m-blocks"),
    statusLine: $("status-line"),
    chainBanner: $("chain-banner"),
    baselineMode: $("baseline-mode"),
    baselineHint: $("baseline-hint"),
    downloadInfo: $("download-info"),
    btnDownload: $("btn-download"),
    historyBody: $("history-body"),
  };

  const state = {
    selected: 0,
    disk: [],
    lastStatus: null,
    pollTimer: null,
  };

  // ---------------------------------------------------------------- helpers
  async function api(path, opts = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...opts,
    });
    let body = null;
    try { body = await res.json(); } catch (_) { /* non-JSON */ }
    if (!res.ok || (body && body.ok === false)) {
      const msg = (body && body.error) || `HTTP ${res.status}`;
      throw new Error(msg);
    }
    return body;
  }

  const fmtMs = (v) => (v == null ? "—" : `${Number(v).toFixed(1)} ms`);
  const fmtBytes = (n) => {
    if (n == null) return "—";
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KiB`;
    return `${(n / 1024 / 1024).toFixed(2)} MiB`;
  };
  const fmtTime = (t) => (t ? new Date(t * 1000).toLocaleTimeString() : "—");

  function statusMsg(text, kind = "info") {
    ui.statusLine.textContent = text;
    ui.statusLine.style.color =
      kind === "error" ? "var(--bad)" : kind === "ok" ? "var(--ok)" : "var(--muted)";
  }

  function toBlockBytes(text, mode) {
    // Returns a hex string of exactly BLOCK_SIZE bytes, or throws.
    if (mode === "text") {
      const t = text.trim();
      if (t === "" || t.toLowerCase() === "zero") {
        return "0".repeat(BLOCK_SIZE * 2);
      }
      // Interpret the textarea as a byte buffer: first line may be a header
      // like "ascii" or "hex"; simplest robust rule:
      //  - 8192 hex chars -> hex
      //  - 512 base64 chars -> base64
      //  - otherwise: encode UTF-8 text and zero-pad to 4096
      const compact = t.replace(/[ \t\r\n:_-]+/g, "");
      if (compact.length === BLOCK_SIZE * 2 && /^[0-9a-f]+$/i.test(compact)) return compact;
      const bytes = new TextEncoder().encode(text);
      const out = new Uint8Array(BLOCK_SIZE);
      out.set(bytes.subarray(0, BLOCK_SIZE));
      return Array.from(out, (b) => b.toString(16).padStart(2, "0")).join("");
    }
    if (mode === "hex") {
      const compact = text.replace(/[^0-9a-f]/gi, "");
      if (compact.length !== BLOCK_SIZE * 2) {
        throw new Error(`hex 需要 ${BLOCK_SIZE * 2} 个字符，当前 ${compact.length}`);
      }
      return compact;
    }
    if (mode === "base64") {
      const compact = text.replace(/\s+/g, "");
      if (compact.length !== BLOCK_SIZE / 2) {
        throw new Error(`base64 需要 ${BLOCK_SIZE / 2} 个字符，当前 ${compact.length}`);
      }
      // Validate via atob round-trip.
      const bin = atob(compact);
      let hex = "";
      for (let i = 0; i < bin.length; i++) {
        hex += bin.charCodeAt(i).toString(16).padStart(2, "0");
      }
      if (hex.length !== BLOCK_SIZE * 2) throw new Error("base64 解码后不是 4096 字节");
      return hex;
    }
    // "raw": generate from current text, pad with zeros
    const bytes = new TextEncoder().encode(text);
    const out = new Uint8Array(BLOCK_SIZE);
    out.set(bytes.subarray(0, BLOCK_SIZE));
    return Array.from(out, (b) => b.toString(16).padStart(2, "0")).join("");
  }

  // -------------------------------------------------------------- disk view
  async function refreshDisk() {
    const data = await api("/api/disk");
    state.disk = data.blocks;
    renderMap();
  }

  function renderMap() {
    const current = Number(ui.blockId.value) || 0;
    const cells = [];
    for (const b of state.disk) {
      let cls = "block-cell";
      if (b.rev === 0) cls += "";
      else if (b.dirty) cls += " dirty";
      else cls += " written";
      if (b.rev >= 2) cls += " hot";
      if (b.id === current) cls += " current";
      cells.push(`<div class="${cls}" data-id="${b.id}" title="块 ${b.id} · rev ${b.rev}${b.dirty ? " · 脏" : ""}">${b.id}</div>`);
    }
    ui.blockMap.innerHTML = cells.join("");
  }

  async function readBlock() {
    const id = Number(ui.blockId.value);
    if (!Number.isInteger(id) || id < 0 || id >= 128) {
      statusMsg("块号必须是 0–127 的整数", "error");
      return;
    }
    state.selected = id;
    const b = await api(`/api/block/${id}`);
    ui.blockState.textContent = b.rev === 0 ? "全零（未写入）" : b.dirty ? "已写 · 脏" : "已写 · 已备份";
    ui.blockRev.textContent = b.rev;
    ui.blockNonzero.textContent = `${b.non_zero_bytes} / ${BLOCK_SIZE}`;
    ui.blockUpdated.textContent = fmtTime(b.updated_at);
    ui.preview.textContent =
      `${b.preview}\nhex ${b.hex.slice(0, 96)}${b.hex.length > 96 ? "…" : ""}`;
    ui.blockBody.value = b.non_zero_bytes === 0 ? "zero" : printableHexToText(b.hex);
    renderMap();
  }

  function printableHexToText(hex) {
    let out = "";
    for (let i = 0; i < hex.length; i += 2) {
      const v = parseInt(hex.slice(i, i + 2), 16);
      if (v === 0 && i > 0) continue; // omit padding zeros
      out += v >= 32 && v < 127 || v === 10 || v === 13 || v === 9
        ? String.fromCharCode(v)
        : "·";
    }
    // Strip trailing padding markers.
    return out.replace(/·+$/g, "");
  }

  async function writeBlock(id, hex) {
    const res = await api(`/api/block/${id}`, {
      method: "PUT",
      body: JSON.stringify({ data: hex }),
    });
    return res;
  }

  async function writeSelected() {
    const id = Number(ui.blockId.value);
    const mode = ui.writeMode.value;
    let hex;
    try {
      hex = toBlockBytes(ui.blockBody.value, mode);
    } catch (err) {
      statusMsg(`写入失败：${err.message}`, "error");
      return;
    }
    const t0 = performance.now();
    await writeBlock(id, hex);
    const dt = performance.now() - t0;
    statusMsg(`块 ${id} 写入成功（客户端往返 ${dt.toFixed(1)} ms）`, "ok");
    await refreshDisk();
    await readBlock();
  }

  async function bulkWrite() {
    const n = Math.max(1, Math.min(128, Number(ui.bulkCount.value) || 1));
    const ids = [];
    while (ids.length < n) {
      const id = Math.floor(Math.random() * 128);
      if (!ids.includes(id)) ids.push(id);
    }
    for (const id of ids) {
      const tag = `bulk-${id}-${Date.now()}`;
      const bytes = new TextEncoder().encode(tag);
      const out = new Uint8Array(BLOCK_SIZE);
      out.set(bytes);
      const hex = Array.from(out, (b) => b.toString(16).padStart(2, "0")).join("");
      await writeBlock(id, hex);
    }
    statusMsg(`随机写入 ${ids.length} 块：${ids.join(", ")}`, "ok");
    await refreshDisk();
    await readBlock();
  }

  // ------------------------------------------------------------ backup view
  const PHASE_LABELS = {
    idle: ["空闲", "badge-idle"],
    running: ["导出中", "badge-running"],
    paused: ["已暂停", "badge-paused"],
    aborting: ["中止中", "badge-running"],
    success: ["成功", "badge-success"],
    aborted: ["已中止", "badge-aborted"],
    failed: ["失败", "badge-failed"],
  };

  async function refreshStatus() {
    const data = await api("/api/status");
    state.lastStatus = data;
    renderStatus(data);
  }

  function renderStatus(data) {
    const s = data.state;
    const [label, cls] = PHASE_LABELS[s.phase] || [s.phase, "badge-idle"];
    ui.phaseBadge.textContent = label;
    ui.phaseBadge.className = `badge ${cls}`;

    const total = s.total_blocks || 0;
    const done = s.exported_blocks || 0;
    const pct = total > 0 ? Math.min(100, (done / total) * 100) : 0;
    ui.barFill.style.width = `${pct}%`;
    ui.progressText.textContent = `${done} / ${total} 块`;
    ui.progressSub.textContent =
      s.current_block == null ? s.message : `当前块 ${s.current_block} · ${s.message}`;

    ui.mExport.textContent = fmtMs(s.export_ms);
    ui.mDiskwrite.textContent = fmtMs(s.disk_write_ms);
    ui.mPaused.textContent = fmtMs(s.paused_ms);
    ui.mRetained.textContent = s.peak_retained == null
      ? "—"
      : `${s.peak_retained} 块 · ${fmtBytes(s.peak_retained_bytes)}`;
    ui.mRetainedSub.textContent = `当前留存 ${s.retained_now || 0} 块（快照 + 内存批量）`;
    const rss = s.peak_rss_bytes;
    ui.mRss.textContent = fmtBytes(rss);
    ui.mRssSub.textContent = `起始 ${fmtBytes(s.rss_start_bytes)} · 含内存占用`;
    ui.mBlocks.textContent = `${s.exported_blocks ?? 0} / ${s.total_blocks ?? 0}`;

    const busy = s.busy;
    ui.btnStart.disabled = busy;
    ui.btnPause.disabled = !busy || s.paused || s.phase === "aborting";
    ui.btnDelay.disabled = !busy || s.phase === "aborting";
    ui.btnResume.disabled = !busy || !s.paused;
    ui.btnAbort.disabled = !busy || s.phase === "aborting";
    ui.btnRetry.disabled = busy || !canRetry(data);
    ui.delay.disabled = false;

    if (s.error) statusMsg(`错误：${s.error}`, "error");
    else if (s.phase === "success") statusMsg("备份成功，增量包已生成并发布。", "ok");
    else if (s.phase === "aborted") statusMsg("已中止：旧包仍可下载；重跑会按当前包链选择基准。", "info");
    else if (s.phase === "failed") statusMsg("导出失败：旧包仍可下载；重跑会按当前包链选择基准。", "error");
    else if (s.plan_message) statusMsg(s.plan_message, "info");
    else statusMsg(`状态：${s.phase} · ${s.message || ""}`, "info");

    renderChain(data.chain);
    renderDownload(data.download, s, data.chain);
    renderHistory(data.history || [], data.chain || null);

    // Keep polling while a worker is live.
    const shouldPoll = s.busy || s.phase === "aborting";
    if (shouldPoll && !state.pollTimer) {
      state.pollTimer = setInterval(() => refreshStatus().catch(() => {}), 400);
    } else if (!shouldPoll && state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
      refreshDisk().catch(() => {});
    }
  }

  function canRetry(data) {
    const h = data.history || [];
    if (!h.length) return false;
    return h[0].status === "aborted" || h[0].status === "failed";
  }

  // ----------------------------------------------------------- chain health
  function chainPathHtml(chain) {
    const nodes = (chain && chain.nodes) || [];
    return nodes.map((n) => {
      if (n.kind === "zero-disk") return `<span class="chain-node chain-zero">全零盘</span>`;
      if (n.reason) {
        const label = n.file ? `#${n.id} ${escapeHtml(n.file)}` : `#${n.id}`;
        return `<span class="chain-node chain-broken" title="${escapeHtml(n.reason_text || "")}">✗ ${label}</span>`;
      }
      return `<span class="chain-node chain-ok-node" title="${escapeHtml(n.package || "")}">#${n.id}${n.file ? " " + escapeHtml(n.file) : ""}</span>`;
    }).join('<span class="chain-arrow">→</span>');
  }

  function renderChain(chain) {
    if (!chain) {
      ui.chainBanner.className = "chain-banner chain-unknown";
      ui.chainBanner.textContent = "包链状态不可用。";
      ui.baselineHint.textContent = "";
      return;
    }
    const latestId = chain.latest_success_id;
    const lc = chain.latest_chain;
    const defaultId = chain.default_id;

    if (latestId == null) {
      ui.chainBanner.className = "chain-banner chain-neutral";
      ui.chainBanner.innerHTML =
        "<strong>尚无成功备份。</strong> 首次开始将以全零盘（基准 #0）为基准导出全部脏块。";
      ui.baselineHint.textContent = "当前无包链，自动策略等价于全零盘首备。";
      return;
    }

    if (lc && lc.complete) {
      const linkCount = lc.nodes.filter((n) => n.kind === "backup").length;
      ui.chainBanner.className = "chain-banner chain-ok";
      ui.chainBanner.innerHTML =
        `<strong>最近成功备份 #${latestId} 的包链完整。</strong>` +
        `链上 ${linkCount} 个登记 ZIP 均在，可从全零盘逐包还原。` +
        `<div class="chain-path">${chainPathHtml(lc)}</div>`;
      ui.baselineHint.textContent =
        `自动策略：以 #${latestId} 为基准，按原脏标记语义导出增量。`;
      return;
    }

    const missing = (lc && lc.missing) || [];
    const missingHtml = missing.map((m) => {
      const where = m.package
        ? `登记路径 <code>${escapeHtml(m.package)}</code>`
        : (m.reason_text || "登记记录缺失");
      return `<li><strong>缺包 #${m.id}</strong>${m.file ? `（${escapeHtml(m.file)}）` : ""}：${where}。${escapeHtml(m.reason_text || "")}</li>`;
    }).join("");

    let guidance;
    if (defaultId != null) {
      guidance =
        `<div class="chain-guidance">默认下载已改选为<strong>包链齐全的最新备份 #${defaultId}</strong>。` +
        `要修复断链：在下方“重建基准”保持 <strong>自动</strong> 或选择 <strong>最近完整链 #${defaultId}</strong> 后点“开始备份”，` +
        `新包将以 #${defaultId} 为实际基准，按块值差异补齐（含脏标记已清的差异）；也可选“全零盘”另起一条链。</div>`;
      ui.baselineHint.textContent = `断链：自动/完整链策略将以 #${defaultId} 为实际基准做差异重建。`;
    } else {
      guidance =
        `<div class="chain-guidance"><strong>当前没有任何包链完整的备份</strong>，默认下载不可用。` +
        `请在“重建基准”选择<strong>全零盘</strong>后开始，导出全部非零块另起新链。</div>`;
      ui.baselineHint.textContent = "无完整链：请选择“全零盘”另起新链。";
    }

    ui.chainBanner.className = "chain-banner chain-bad";
    ui.chainBanner.innerHTML =
      `<div class="chain-title">⚠ 最近一次成功备份 #${latestId} 的链上缺包，默认下载不会再给断链备份</div>` +
      `<ul class="chain-missing">${missingHtml}</ul>` +
      `<div class="chain-path">${chainPathHtml(lc)}</div>` +
      guidance;
  }

  function renderDownload(pkg, s, chain) {
    if (pkg) {
      const targetNote = chain && chain.latest_success_id != null &&
        chain.default_id !== chain.latest_success_id
        ? `（最新成功链已断，默认改选完整链 #${pkg.id}）`
        : "";
      ui.downloadInfo.innerHTML =
        `默认目标：备份 #${pkg.id} · 基准 ${pkg.base_id === 0 ? "全零盘" : "#" + pkg.base_id} · ` +
        `${pkg.exported_blocks} 块 · ${fmtBytes(pkg.package_bytes)} · 完成于 ${fmtTime(pkg.finished_at)} ` +
        `<span class="muted">${targetNote}</span>`;
      // The big button always hits the server-side default selector so the
      // choice is always "newest backup with a complete registered chain".
      ui.btnDownload.href = "/download";
      ui.btnDownload.classList.remove("disabled");
      ui.btnDownload.setAttribute("aria-disabled", "false");
    } else {
      ui.downloadInfo.textContent = chain && chain.latest_success_id != null
        ? "没有包链齐全的备份可默认下载（见上方链诊断）"
        : "暂无成功备份";
      ui.btnDownload.href = "/download";
      ui.btnDownload.classList.add("disabled");
      ui.btnDownload.setAttribute("aria-disabled", "true");
    }
  }

  function chainBadgeHtml(h, chain) {
    if (h.status !== "success") return '<span class="chain-badge chain-na">—</span>';
    const badge = chain && chain.chains ? chain.chains[String(h.id)] : null;
    if (!badge) return '<span class="chain-badge chain-na">?</span>';
    if (badge.complete) {
      return '<span class="chain-badge chain-ok" title="该备份的整条登记包链完整">链完整</span>';
    }
    const ids = (badge.missing_ids || []).map((i) => `#${i}`).join(", ");
    return `<span class="chain-badge chain-bad" title="链上缺失：${escapeHtml(ids)}">断链 缺${escapeHtml(ids)}</span>`;
  }

  function renderHistory(rows, chain) {
    if (!rows.length) {
      ui.historyBody.innerHTML = `<tr><td colspan="10" class="muted">暂无记录</td></tr>`;
      return;
    }
    ui.historyBody.innerHTML = rows.map((h) => {
      const base = h.base_id === 0 ? "全零盘" : `#${h.base_id}`;
      const note = h.error || (h.status === "success" ? "已发布增量包" : "—");
      const fileInfo = chain && chain.files ? chain.files[String(h.id)] : null;
      const dl = h.status === "success" && fileInfo && fileInfo.exists
        ? ` <a class="row-dl" href="/download?id=${h.id}">下载</a>`
        : "";
      return `<tr class="status-${h.status}">
        <td class="mono">#${h.id}</td>
        <td class="mono">${base}</td>
        <td>${chainBadgeHtml(h, chain)}</td>
        <td>${h.status}</td>
        <td class="num">${h.exported_blocks}</td>
        <td class="mono">${fmtMs(h.export_ms)}</td>
        <td class="mono">${h.peak_retained} 块 / ${fmtBytes(h.peak_retained_bytes)}</td>
        <td class="mono">${fmtBytes(h.peak_rss_bytes)}</td>
        <td>${escapeHtml(String(note))}${dl}</td>
      </tr>`;
    }).join("");
  }

  function escapeHtml(s) {
    return s.replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  async function doStart(retry) {
    const delay = Number(ui.delay.value) || 0;
    const baseline = ui.baselineMode.value || "auto";
    try {
      await api("/api/backup/start", {
        method: "POST",
        body: JSON.stringify({ delay_ms: delay, retry, baseline }),
      });
      statusMsg(
        retry
          ? "已重跑上次失败/中止的备份；基准按当前包链重新选择。"
          : "备份已启动；实际基准号见备份记录与状态。",
        "ok",
      );
    } catch (err) {
      statusMsg(`无法启动：${err.message}`, "error");
    }
    await refreshStatus();
  }

  async function doAction(path, label, payload = null) {
    try {
      await api(path, {
        method: "POST",
        body: payload ? JSON.stringify(payload) : undefined,
      });
      statusMsg(label, "ok");
    } catch (err) {
      statusMsg(`${label} 失败：${err.message}`, "error");
    }
    await refreshStatus();
  }

  // ----------------------------------------------------------------- wiring
  function bind() {
    ui.btnRead.addEventListener("click", () => readBlock().catch((e) => statusMsg(e.message, "error")));
    ui.btnWrite.addEventListener("click", () => writeSelected().catch((e) => statusMsg(e.message, "error")));
    ui.btnFillZero.addEventListener("click", () => { ui.blockBody.value = "zero"; });
    ui.btnBulk.addEventListener("click", () => bulkWrite().catch((e) => statusMsg(e.message, "error")));
    ui.btnRefresh.addEventListener("click", () => refreshDisk().catch((e) => statusMsg(e.message, "error")));

    ui.blockId.addEventListener("change", () => readBlock().catch((e) => statusMsg(e.message, "error")));
    ui.blockMap.addEventListener("click", (ev) => {
      const cell = ev.target.closest(".block-cell");
      if (!cell) return;
      ui.blockId.value = cell.dataset.id;
      readBlock().catch((e) => statusMsg(e.message, "error"));
    });

    ui.btnStart.addEventListener("click", () => doStart(false));
    ui.btnRetry.addEventListener("click", () => doStart(true));
    ui.btnDelay.addEventListener("click", () => doAction(
      "/api/backup/delay",
      "已应用放慢值",
      { delay_ms: Number(ui.delay.value) || 0 },
    ));
    ui.btnPause.addEventListener("click", () => doAction("/api/backup/pause", "已暂停导出"));
    ui.btnResume.addEventListener("click", () => doAction("/api/backup/resume", "已继续导出"));
    ui.btnAbort.addEventListener("click", () => doAction("/api/backup/abort", "已请求中止"));

    ui.btnDownload.addEventListener("click", (ev) => {
      if (ui.btnDownload.classList.contains("disabled")) ev.preventDefault();
    });
  }

  async function boot() {
    bind();
    try {
      await refreshDisk();
      await readBlock();
    } catch (e) { statusMsg(e.message, "error"); }
    try {
      await refreshStatus();
    } catch (e) { statusMsg(e.message, "error"); }
    // Idle refresh of disk map and chain verdict so external writes and
    // package loss/restore are reflected without a manual reload.
    setInterval(() => {
      if (state.lastStatus?.state?.busy) return;
      refreshDisk().catch(() => {});
      refreshStatus().catch(() => {});
    }, 5000);
  }

  boot();
})();
