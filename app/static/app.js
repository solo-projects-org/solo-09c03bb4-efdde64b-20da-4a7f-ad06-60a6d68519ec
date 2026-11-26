/* 月度库容表交接复算分析 —— 前端逻辑
 *
 * 状态全部保存在本页内存：manifest、勾选的表、标记不可调阅的原档。
 * 任意勾选变化都会重新向 /api/compute 发起完整请求，服务端无状态，
 * 每次结果都按当前范围重算，不存在沿用旧清单的缓存。
 *
 * 省站总清单是对外的唯一持久化状态：/api/master 重启后仍可载入原复算区，
 * 换报提交失败时页面不替换当前清单，并明确提示「继续使用原总清单」。
 */
(function () {
  "use strict";

  const state = {
    manifest: null,
    nodes: [],
    selectedTables: new Set(),
    inaccessibleArchives: new Set(),
    debounceTimer: null,
    masterView: null,
  };

  const $ = (id) => document.getElementById(id);
  const esc = (s) =>
    String(s).replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
    );

  // --------------------------------------------------------------- 省站总清单
  function renderMaster(snapshot) {
    state.masterView = snapshot;
    const versionEl = $("masterVersion");
    const infoEl = $("masterInfo");
    if (!snapshot || !snapshot.has_master) {
      versionEl.textContent = "尚未生成总清单";
      infoEl.hidden = true;
      $("stationChips").innerHTML = "";
      $("mergeInfo").innerHTML = "";
      return;
    }

    versionEl.textContent =
      `版本 v${snapshot.version} · ${snapshot.meta.station_count} 个分站 · ` +
      `原档 ${snapshot.meta.archive_count} 份 / 表 ${snapshot.meta.table_count} 张`;
    infoEl.hidden = false;

    $("stationChips").innerHTML = snapshot.meta.stations
      .map(
        (s) => `
        <span class="station-chip">
          ${esc(s.name)}<span class="id-tag">${esc(s.station)}</span>
          <span class="chip-count">原档 ${s.archive_count} / 表 ${s.table_count}</span>
        </span>`
      )
      .join("");

    const merged = snapshot.meta.merged_archives || [];
    $("mergeInfo").innerHTML = merged.length
      ? `<h3>按相同 SHA-256 归并的原档</h3>` +
        merged
          .map(
            (m) => `
          <div class="merge-row">
            <span class="id-mono">${esc(m.master_id)}</span>
            <span class="merge-src">${m.sources
              .map((s) => `${esc(s.station)}:${esc(s.id)}`)
              .join(" + ")}</span>
            <span class="id-mono">sha256:${esc(m.sha256.slice(0, 12))}…</span>
          </div>`
          )
          .join("")
      : `<p class="hint" style="margin-top:14px">当前总清单没有按 SHA-256 归并的原档。</p>`;
  }

  async function fetchMaster() {
    try {
      const resp = await fetch("/api/master");
      const data = await resp.json();
      if (!resp.ok) {
        showErrors($("handoverErrors"), data.errors || ["读取总清单失败"]);
        return;
      }
      renderMaster(data);
    } catch (e) {
      showErrors($("handoverErrors"), [`读取总清单失败：${e.message}`]);
    }
  }

  async function submitHandover(payload, note) {
    const msg = $("handoverMessage");
    const errBox = $("handoverErrors");
    msg.hidden = true;
    errBox.hidden = true;
    try {
      const resp = await fetch("/api/handover", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await resp.json();
      if (!resp.ok || data.status !== "accepted") {
        showErrors(
          errBox,
          (data.errors || ["换报失败"]).concat([
            `${data.message || "整批拒收"}（当前版本 v${data.version ?? "?"}）`,
          ])
        );
        await fetchMaster();
        return;
      }
      msg.innerHTML =
        `<strong>已受理：</strong>${esc(data.message)}；总清单版本 v${data.version}。` +
        (note ? `<br /><span class="muted">${esc(note)}</span>` : "");
      msg.hidden = false;
      renderMaster({
        version: data.version,
        has_master: true,
        master: data.master,
        meta: data.meta,
      });
    } catch (e) {
      showErrors(errBox, [`换报请求失败：${e.message}`]);
    }
  }

  function loadMasterIntoRecompute() {
    if (!state.masterView || !state.masterView.has_master) {
      showErrors($("handoverErrors"), ["当前还没有总清单，请先上传一手换报"]);
      return;
    }
    loadManifest(state.masterView.master);
    $("loadErrors").hidden = true;
    $("handoverErrors").hidden = true;
    $("handoverMessage").innerHTML =
      `<strong>已载入：</strong>总清单 v${state.masterView.version} 已放入复算区（下方勾选与结果即按它计算）。`;
    $("handoverMessage").hidden = false;
  }

  async function loadHandoverSample(kind) {
    try {
      const resp = await fetch("/api/handover/samples");
      const data = await resp.json();
      const sample = data[kind];
      if (!sample) return;
      await submitHandover(sample.payload, sample.name);
    } catch (e) {
      showErrors($("handoverErrors"), [`样例加载失败：${e.message}`]);
    }
  }

  // --------------------------------------------------------------- 载入清单
  function loadManifest(manifest) {
    state.manifest = manifest;
    state.nodes = Array.isArray(manifest.items) ? manifest.items : [];
    state.selectedTables = new Set(
      state.nodes.filter((n) => n.type === "table").map((n) => n.id)
    );
    state.inaccessibleArchives = new Set();

    $("manifestName").textContent =
      (manifest.name || "未命名清单") +
      `（原档 ${state.nodes.filter((n) => n.type === "archive").length} 份 / 表 ${
        state.nodes.filter((n) => n.type === "table").length
      } 张）`;
    $("loadErrors").hidden = true;
    $("archiveCard").hidden = false;
    $("tableCard").hidden = false;
    $("resultCard").hidden = false;

    renderArchives();
    renderTables();
    scheduleRecompute();
  }

  function renderArchives() {
    const archives = state.nodes.filter((n) => n.type === "archive");
    $("archiveCount").textContent = `（共 ${archives.length} 份，上限 14 份）`;
    $("archiveList").innerHTML = archives
      .map((a) => {
        const checked = state.inaccessibleArchives.has(a.id);
        return `
          <label class="check-item ${checked ? "disabled-row" : ""}">
            <input type="checkbox" data-archive="${esc(a.id)}" ${checked ? "checked" : ""} />
            <span>
              <span class="node-archive">${esc(a.name)}</span>
              <span class="tag tag-archive">原档</span><br />
              <span class="id-tag">${esc(a.id)}</span>
              ${a.note ? `<span class="note"> — ${esc(a.note)}</span>` : ""}
            </span>
          </label>`;
      })
      .join("");

    $("archiveList").querySelectorAll("input[data-archive]").forEach((cb) => {
      cb.addEventListener("change", () => {
        const id = cb.dataset.archive;
        if (cb.checked) state.inaccessibleArchives.add(id);
        else state.inaccessibleArchives.delete(id);
        renderArchives();
        scheduleRecompute();
      });
    });
  }

  function renderTables() {
    const tables = state.nodes.filter((n) => n.type === "table");
    $("tableList").innerHTML = tables
      .map((t) => {
        const checked = state.selectedTables.has(t.id);
        const optCount = (t.options || []).length;
        return `
          <label class="check-item">
            <input type="checkbox" data-table="${esc(t.id)}" ${checked ? "checked" : ""} />
            <span>
              <span class="node-table">${esc(t.name)}</span>
              <span class="tag tag-table">表</span><br />
              <span class="id-tag">${esc(t.id)}</span>
              <span class="note"> — ${optCount} 个备选复算方案</span>
            </span>
          </label>`;
      })
      .join("");

    $("tableList").querySelectorAll("input[data-table]").forEach((cb) => {
      cb.addEventListener("change", () => {
        const id = cb.dataset.table;
        if (cb.checked) state.selectedTables.add(id);
        else state.selectedTables.delete(id);
        scheduleRecompute();
      });
    });
  }

  // --------------------------------------------------------------- 请求计算
  function scheduleRecompute() {
    if (!state.manifest) return;
    clearTimeout(state.debounceTimer);
    state.debounceTimer = setTimeout(recompute, 150);
  }

  async function recompute() {
    const errBox = $("computeErrors");
    errBox.hidden = true;
    try {
      const resp = await fetch("/api/compute", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          manifest: state.manifest,
          selected_table_ids: [...state.selectedTables],
          inaccessible_archive_ids: [...state.inaccessibleArchives],
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        showErrors(errBox, data.errors || ["计算失败"]);
        return;
      }
      renderResult(data);
    } catch (e) {
      showErrors(errBox, [`请求失败：${e.message}`]);
    }
  }

  function showErrors(box, errors) {
    box.innerHTML = "<ul>" + errors.map((e) => `<li>${esc(e)}</li>`).join("") + "</ul>";
    box.hidden = false;
  }

  // --------------------------------------------------------------- 结果渲染
  function renderTree(tree) {
    if (tree.kind === "archive") {
      return `<li><span class="node-archive">📄 ${esc(tree.name)}</span>
        <span class="id-tag">${esc(tree.id)}</span>
        <span class="leaf-note">（可调阅原档，复算依据终点）</span></li>`;
    }
    if (tree.kind === "ref") {
      return `<li><span class="node-ref">↩ ${esc(tree.name)}</span>
        <span class="id-tag">${esc(tree.id)}</span>
        <span class="leaf-note">（循环引用节点，在此截断）</span></li>`;
    }
    const children = tree.requires.map(renderTree).join("");
    return `<li>
        <span class="node-table">🧮 ${esc(tree.name)}</span>
        <span class="id-tag">${esc(tree.id)}</span>
        <span class="opt-badge">采用方案：${esc(tree.option)}</span>
        <ul class="tree">${children}</ul>
      </li>`;
  }

  function renderResult(r) {
    const hasSelection = r.selected_table_ids.length > 0;
    $("emptyResult").hidden = hasSelection;
    $("summary").hidden = !hasSelection;
    if (!hasSelection) {
      $("minimumBox").hidden = true;
      $("okBox").hidden = true;
      $("badBox").hidden = true;
      return;
    }

    $("numOk").textContent = r.recomputable.length;
    $("numBad").textContent = r.not_recomputable.length;
    $("numMin").textContent = r.minimum_archive_count;

    // 最小原档清单
    $("minimumBox").hidden = r.minimum_archives.length === 0;
    $("minimumBody").innerHTML = r.archive_usage
      .map(
        (u) => `
        <tr>
          <td>${esc(u.name)}</td>
          <td class="id-mono">${esc(u.id)}</td>
          <td>${
            u.used_by.length
              ? u.used_by.map(esc).join("、")
              : '<span class="muted">（无表使用）</span>'
          }</td>
        </tr>`
      )
      .join("");

    // 可复算表
    $("okBox").hidden = r.recomputable.length === 0;
    $("okList").innerHTML = r.recomputable
      .map(
        (t) => `
        <div class="result-block ok-block">
          <div class="result-title">✅ ${esc(t.name)}
            <span class="id-tag">${esc(t.id)}</span></div>
          <div class="option-line">采用方案：${esc(t.option)}</div>
          <div class="hint" style="margin:4px 0">分层材料（逐层展开至可调阅原档）：</div>
          <ul class="tree root">${renderTree(t.tree)}</ul>
          <div class="hint" style="margin-top:6px">
            本表追溯到的原档（${t.supporting_archives.length} 份）：
            ${t.supporting_archives.map((a) => esc(a.name)).join("、")}
          </div>
        </div>`
      )
      .join("");

    // 不可复算表
    $("badBox").hidden = r.not_recomputable.length === 0;
    $("badList").innerHTML = r.not_recomputable
      .map(
        (t) => `
        <div class="result-block bad-block">
          <div class="result-title">⛔ ${esc(t.name)}
            <span class="id-tag">${esc(t.id)}</span></div>
          ${t.blocked_options
            .map(
              (o) => `
            <div class="blocked-opt">
              <strong>方案「${esc(o.option)}」不成立</strong>
              <ul class="reasons">${o.reasons
                .map((x) => `<li>${esc(x)}</li>`)
                .join("")}</ul>
            </div>`
            )
            .join("")}
        </div>`
      )
      .join("");
  }

  // --------------------------------------------------------------- 事件绑定
  $("fileInput").addEventListener("change", async (ev) => {
    const file = ev.target.files[0];
    if (!file) return;
    try {
      const text = await file.text();
      loadManifest(JSON.parse(text));
    } catch (e) {
      const box = $("loadErrors");
      showErrors(box, [`JSON 解析失败：${e.message}`]);
    } finally {
      ev.target.value = "";
    }
  });

  $("sampleBtn").addEventListener("click", async () => {
    try {
      const resp = await fetch("/api/sample");
      const data = await resp.json();
      loadManifest(data);
    } catch (e) {
      showErrors($("loadErrors"), [`示例清单加载失败：${e.message}`]);
    }
  });

  $("selectAllBtn").addEventListener("click", () => {
    state.nodes
      .filter((n) => n.type === "table")
      .forEach((n) => state.selectedTables.add(n.id));
    renderTables();
    scheduleRecompute();
  });

  $("selectNoneBtn").addEventListener("click", () => {
    state.selectedTables.clear();
    renderTables();
    scheduleRecompute();
  });

  $("recomputeBtn").addEventListener("click", recompute);

  // --------------------------------------------------------------- 换报事件
  $("handoverInput").addEventListener("change", async (ev) => {
    const file = ev.target.files[0];
    if (!file) return;
    try {
      const text = await file.text();
      const payload = JSON.parse(text);
      await submitHandover(payload, `来自文件 ${file.name}`);
    } catch (e) {
      showErrors($("handoverErrors"), [`换报 JSON 解析失败：${e.message}`]);
    } finally {
      ev.target.value = "";
    }
  });

  $("handoverSampleInitial").addEventListener("click", () =>
    loadHandoverSample("initial")
  );
  $("handoverSampleRenumber").addEventListener("click", () =>
    loadHandoverSample("renumber")
  );
  $("handoverSampleDigest").addEventListener("click", () =>
    loadHandoverSample("digest_mismatch")
  );
  $("handoverSampleMissing").addEventListener("click", () =>
    loadHandoverSample("missing_material")
  );
  $("loadMasterBtn").addEventListener("click", loadMasterIntoRecompute);

  fetchMaster();
})();
