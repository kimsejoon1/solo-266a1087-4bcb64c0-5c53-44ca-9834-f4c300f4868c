/* Preemption drill UI: polls /api/state, plans and starts drills. */
(function () {
  "use strict";

  const engineState = JSON.parse(document.getElementById("initial-state").textContent);
  let state = engineState;
  let selected = new Set();
  let planSeq = 0;
  let planCache = null;
  let lastPodsSignature = "";
  let pollTimer = null;

  const $ = (id) => document.getElementById(id);
  const partitionSelect = $("partition-select");
  const needCores = $("need-cores");
  const needPages = $("need-hugepages");
  const maxRedrain = $("max-redrain");
  const planPreview = $("plan-preview");
  const startBtn = $("start-btn");
  const startHint = $("start-hint");
  const flash = $("flash");

  const STATUS_LABEL = {
    running: "演练中",
    succeeded: "成功启动紧急 Pod",
    cancelled: "已取消启动",
  };
  const POD_STATE_LABEL = {
    running: "运行中",
    draining: "停机中",
    succeeded: "已停机",
    failed: "停机失败",
  };
  const RESULT_LABEL = {
    queued: "排队中",
    in_flight: "等待回执",
    success: "成功",
    failed: "失败",
    cancelled: "已取消",
  };

  function esc(value) {
    return String(value).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function fmt(n) {
    if (n === null || n === undefined) return "—";
    const num = Number(n);
    if (!Number.isFinite(num)) return "—";
    return num % 1 === 0 ? String(num) : num.toFixed(1);
  }

  function showError(message) {
    flash.hidden = false;
    flash.textContent = message;
    flash.className = "flash flash-error";
  }
  function showInfo(message) {
    flash.hidden = false;
    flash.textContent = message;
    flash.className = "flash flash-info";
  }
  function clearFlash() {
    flash.hidden = true;
    flash.textContent = "";
  }

  async function api(method, url, body) {
    const options = { method, headers: {} };
    if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    const response = await fetch(url, options);
    let payload = null;
    try { payload = await response.json(); } catch (_) { /* non-JSON */ }
    if (!response.ok) {
      throw new Error((payload && payload.error) || `请求失败（HTTP ${response.status}）`);
    }
    return payload;
  }

  // ---------------------------------------------------------------- rendering
  function partitionOf(index) {
    return state.partitions.find((p) => p.index === index);
  }

  function renderPartitions() {
    const rows = state.partitions.map((p) => {
      const corePct = p.total_cores ? (p.cores_in_use / p.total_cores) * 100 : 0;
      const pagePct = p.total_hugepages ? (p.hugepages_in_use / p.total_hugepages) * 100 : 0;
      return `
        <div class="partition-row ${p.index === Number(partitionSelect.value) ? "is-selected" : ""}">
          <div class="partition-name">
            <strong>NUMA ${p.index}</strong>
            <span class="muted">${p.index === Number(partitionSelect.value) ? "演练分区" : ""}</span>
          </div>
          <div class="meter">
            <div class="meter-label">核 <b>${p.free_cores}</b> 空闲 / ${p.total_cores}
              <span class="muted">（已用 ${p.cores_in_use}）</span></div>
            <div class="meter-track"><span style="width:${corePct}%"></span></div>
          </div>
          <div class="meter">
            <div class="meter-label">大页 <b>${p.free_hugepages}</b> 空闲 / ${p.total_hugepages}
              <span class="muted">（已用 ${p.hugepages_in_use}）</span></div>
            <div class="meter-track"><span style="width:${pagePct}%"></span></div>
          </div>
        </div>`;
    });
    $("partition-table").innerHTML = rows.join("");
  }

  function podSignature(pods) {
    return pods.map((p) => [p.uid, p.state, p.stop_seconds, p.will_succeed,
      p.name, p.numa_partition, p.cores, p.hugepages].join(":")).join("|");
  }

  function renderPods(force) {
    const signature = podSignature(state.pods);
    if (!force && signature === lastPodsSignature) return;
    const activeElement = document.activeElement;
    if (!force && activeElement && $("pod-groups").contains(activeElement)) return;
    lastPodsSignature = signature;

    const chosen = Number(partitionSelect.value);
    const groups = state.partitions.map((part) => {
      const pods = state.pods.filter((p) => p.numa_partition === part.index);
      const rows = pods.map((pod) => {
        const selectable = pod.priority === "low" && pod.state === "running"
          && pod.numa_partition === chosen;
        const checked = selected.has(pod.uid);
        if (!selectable && checked) selected.delete(pod.uid);
        const reason = pod.priority !== "low" ? "高优先级，禁止抢占"
          : pod.numa_partition !== chosen ? "不在所选分区"
          : pod.state !== "running" ? "当前状态不可停机" : "";
        return `
          <tr class="pod-row ${checked ? "is-checked" : ""} ${selectable ? "" : "is-disabled"}">
            <td class="cell-check">
              <input type="checkbox" class="pod-check" data-uid="${esc(pod.uid)}"
                ${selectable ? "" : "disabled"} ${checked ? "checked" : ""}
                aria-label="选择 ${esc(pod.name)}">
            </td>
            <td>
              <div class="pod-name">${esc(pod.name)}</div>
              <div class="muted">${esc(pod.uid)} · ${esc(reason)}</div>
            </td>
            <td><span class="pill pill-${esc(pod.priority)}">${pod.priority === "low" ? "低优先级" : "紧急"}</span></td>
            <td class="num">${pod.cores} 核 / ${pod.hugepages} 页</td>
            <td><span class="state state-${esc(pod.state)}">${POD_STATE_LABEL[pod.state] || pod.state}</span></td>
            <td>
              <div class="sim-controls">
                <label class="mini">耗时
                  <input type="number" class="pod-seconds" data-uid="${esc(pod.uid)}"
                    min="0" step="0.5" value="${pod.stop_seconds}"
                    ${pod.state === "running" ? "" : "disabled"}> 秒
                </label>
                <label class="mini">结果
                  <select class="pod-outcome" data-uid="${esc(pod.uid)}"
                    ${pod.state === "running" ? "" : "disabled"}>
                    <option value="true" ${pod.will_succeed ? "selected" : ""}>成功</option>
                    <option value="false" ${pod.will_succeed ? "" : "selected"}>失败</option>
                  </select>
                </label>
              </div>
            </td>
          </tr>`;
      });
      return `
        <div class="pod-group ${part.index === chosen ? "is-selected" : ""}">
          <div class="group-head">
            <h3>NUMA 分区 ${part.index}</h3>
            <span class="muted">空闲 ${part.free_cores} 核 / ${part.free_hugepages} 大页</span>
          </div>
          <table class="pod-table">
            <thead><tr>
              <th></th><th>Pod</th><th>优先级</th><th>资源</th><th>状态</th><th>模拟停机</th>
            </tr></thead>
            <tbody>${rows.join("")}</tbody>
          </table>
        </div>`;
    });
    $("pod-groups").innerHTML = groups.join("");
    attachPodHandlers();
  }

  function attachPodHandlers() {
    document.querySelectorAll(".pod-check").forEach((el) => {
      el.addEventListener("change", (event) => {
        const uid = event.target.dataset.uid;
        if (event.target.checked) selected.add(uid); else selected.delete(uid);
        event.target.closest("tr").classList.toggle("is-checked", event.target.checked);
        schedulePreview();
      });
    });
    document.querySelectorAll(".pod-seconds").forEach((el) => {
      el.addEventListener("change", () => savePodSetting(el.dataset.uid, { stop_seconds: el.value }));
    });
    document.querySelectorAll(".pod-outcome").forEach((el) => {
      el.addEventListener("change", () => savePodSetting(el.dataset.uid, { will_succeed: el.value }));
    });
  }

  // ------------------------------------------------------------------- plan
  function formPayload() {
    return {
      partition_index: partitionSelect.value,
      need_cores: needCores.value,
      need_hugepages: needPages.value,
      max_redrain_seconds: maxRedrain.value,
      pod_uids: Array.from(selected),
    };
  }

  let previewTimer = null;
  function schedulePreview() {
    renderSelectedSummary();
    clearTimeout(previewTimer);
    previewTimer = setTimeout(loadPreview, 180);
  }

  function renderSelectedSummary() {
    const chosen = Array.from(selected).map((uid) => state.pods.find((p) => p.uid === uid)).filter(Boolean);
    const seconds = chosen.reduce((sum, p) => sum + Number(p.stop_seconds || 0), 0);
    const cores = chosen.reduce((sum, p) => sum + p.cores, 0);
    const pages = chosen.reduce((sum, p) => sum + p.hugepages, 0);
    if (!chosen.length) {
      planPreview.className = "plan-preview";
      planPreview.innerHTML = "勾选拟停 Pod 后显示校验结果。";
      return;
    }
    planPreview.className = "plan-preview";
    planPreview.innerHTML = `已选 <b>${chosen.length}</b> 个 Pod，预计重转合计
      <b>${fmt(seconds)}</b> 秒，将释放 <b>${cores}</b> 核 / <b>${pages}</b> 大页。
      <span class="muted">正在校验…</span>`;
  }

  async function loadPreview() {
    if (startBtn.disabled && state.has_active_drill) return;
    if (!selected.size) { renderSelectedSummary(); return; }
    const seq = ++planSeq;
    try {
      const result = await api("POST", "/api/drills/plan", formPayload());
      if (seq !== planSeq) return;
      planCache = result;
      planPreview.className = "plan-preview plan-ok";
      planPreview.innerHTML = `✓ 校验通过。预计重转合计 <b>${fmt(result.total_seconds)}</b> 秒
        （上限 ${fmt(result.max_redrain_seconds)} 秒）；停机后分区余量 <b>${result.remaining_cores_after}</b> 核 /
        <b>${result.remaining_hugepages_after}</b> 大页，可满足所需的
        ${result.need_cores} 核 / ${result.need_hugepages} 大页。`;
    } catch (error) {
      if (seq !== planSeq) return;
      planCache = null;
      planPreview.className = "plan-preview plan-bad";
      planPreview.innerHTML = `✗ ${esc(error.message)}`;
    }
  }

  // ------------------------------------------------------------------ start
  async function savePodSetting(uid, changes) {
    try {
      await api("POST", `/api/pods/${uid}/settings`, changes);
      await refresh();
      schedulePreview();
    } catch (error) {
      showError(error.message);
      await refresh();
    }
  }

  async function startDrill(event) {
    event.preventDefault();
    clearFlash();
    if (state.has_active_drill) {
      showError("已有演练尚未结束，请等待回执全部到齐。");
      return;
    }
    if (!selected.size) {
      showError("请至少勾选一个拟停 Pod。");
      return;
    }
    startBtn.disabled = true;
    try {
      const payload = formPayload();
      await api("POST", "/api/drills", payload);
      selected.clear();
      showInfo("演练已开始，停机信号已发出。");
      await refresh();
      renderPods(true);
    } catch (error) {
      showError(error.message);
    } finally {
      startBtn.disabled = false;
      updateStartAvailability();
    }
  }

  function updateStartAvailability() {
    const active = state.has_active_drill;
    startBtn.disabled = active;
    startHint.textContent = active ? "等待当前演练回执全部到齐后才可再次发起。" : "";
  }

  // ---------------------------------------------------------------- progress
  function latestDrill() {
    return state.drills.length ? state.drills[state.drills.length - 1] : null;
  }

  function renderProgress() {
    const drill = latestDrill();
    const box = $("drill-progress");
    if (!drill) {
      box.className = "progress-empty";
      box.innerHTML = "尚未发起演练。";
      return;
    }
    const podByUid = Object.fromEntries(state.pods.map((p) => [p.uid, p]));
    const elapsed = drill.elapsed;
    const total = drill.request_count;
    const pct = total ? Math.round((drill.delivered_count / total) * 100) : 100;

    const rows = drill.requests.map((req) => {
      const pod = podByUid[req.pod_uid];
      const name = pod ? pod.name : req.pod_uid;
      const result = RESULT_LABEL[req.result] || req.result;
      return `
        <div class="req-row result-${esc(req.result)}">
          <span class="req-name">${esc(name)}</span>
          <span class="req-sub muted">${req.issued ? `已发出，预计 ${fmt(req.duration)} 秒` : "未发出"}</span>
          <span class="req-bar"><span style="width:${req.delivered ? 100 : req.issued ? 45 : 0}%"></span></span>
          <span class="req-result">${result}</span>
          <span class="req-note muted">${esc(pod ? pod.receipt_note : "")}</span>
        </div>`;
    }).join("");

    const part = partitionOf(drill.partition_index);
    const reserve = part
      ? `分区 ${part.index} 当前余量：<b>${part.free_cores}</b> 核 / <b>${part.free_hugepages}</b> 大页
         （演练需求 ${drill.need_cores} 核 / ${drill.need_hugepages} 页）`
      : "";

    const badgeClass = drill.status === "succeeded" ? "badge-ok"
      : drill.status === "cancelled" ? "badge-bad" : "badge-run";

    let emergency;
    if (drill.emergency_state === "running") {
      const pod = state.pods.find((p) => p.uid === drill.emergency_pod_uid);
      emergency = `<div class="emergency-banner ok">紧急 Pod 已启动：${esc(pod ? pod.name : drill.emergency_pod_uid)}
        （${esc(pod ? pod.uid : "")}），占用 ${drill.need_cores} 核 / ${drill.need_hugepages} 大页。</div>`;
    } else if (drill.emergency_state === "cancelled") {
      emergency = `<div class="emergency-banner bad">紧急 Pod 启动已取消。</div>`;
    } else {
      emergency = `<div class="emergency-banner">紧急 Pod 待命，等待全部停机成功回执。</div>`;
    }

    box.className = "progress";
    box.innerHTML = `
      <div class="progress-head">
        <div>
          <h3>${esc(drill.drill_id)} · NUMA 分区 ${drill.partition_index}</h3>
          <span class="badge ${badgeClass}">${STATUS_LABEL[drill.status] || drill.status}</span>
        </div>
        <div class="timing">
          <span>演练用时 <b>${fmt(elapsed)}</b> 秒</span>
          <span class="muted">重转预算 ${fmt(drill.planned_seconds)} / ${fmt(drill.max_redrain_seconds)} 秒</span>
        </div>
      </div>
      <div class="progress-summary">
        <span>需停机 ${total} 个</span>
        <span>已发出 ${drill.issued_count}</span>
        <span>已收到回执 ${drill.delivered_count}</span>
        <span>等待回执 ${drill.in_flight_count}</span>
        <span>失败 ${drill.failed_count}</span>
      </div>
      <div class="progress-track"><span style="width:${pct}%"></span></div>
      <div class="req-list">${rows}</div>
      ${emergency}
      <div class="reserve-line">${reserve}</div>
      <div class="note-line">${esc(drill.note)}</div>`;
  }

  function renderHistory() {
    const box = $("drill-history");
    if (!state.drills.length) {
      box.className = "history-empty";
      box.innerHTML = "还没有演练记录。";
      return;
    }
    const rows = state.drills.slice().reverse().map((drill) => {
      const cls = drill.status === "succeeded" ? "ok" : drill.status === "cancelled" ? "bad" : "";
      return `<tr>
        <td>${esc(drill.drill_id)}</td>
        <td>NUMA ${drill.partition_index}</td>
        <td>${drill.need_cores} 核 / ${drill.need_hugepages} 页</td>
        <td>${fmt(drill.planned_seconds)} / ${fmt(drill.max_redrain_seconds)} 秒</td>
        <td><span class="state ${cls ? "state-" + cls : ""}">${STATUS_LABEL[drill.status] || drill.status}</span></td>
        <td>${fmt(drill.elapsed)} 秒</td>
      </tr>`;
    }).join("");
    box.className = "";
    box.innerHTML = `<table class="history-table">
      <thead><tr><th>演练</th><th>分区</th><th>需求</th><th>重转预算/上限</th><th>结果</th><th>用时</th></tr></thead>
      <tbody>${rows}</tbody></table>`;
  }

  // ------------------------------------------------------------------- sync
  async function refresh() {
    try {
      state = await api("GET", "/api/state");
      $("conn-badge").className = "badge badge-ok";
      $("conn-badge").textContent = "已连接";
    } catch (error) {
      $("conn-badge").className = "badge badge-bad";
      $("conn-badge").textContent = "连接断开，正在重试…";
      schedulePoll(2000);
      return;
    }
    renderPartitions();
    renderPods(false);
    renderProgress();
    renderHistory();
    updateStartAvailability();
    if (state.has_active_drill) {
      schedulePoll(500);
    } else {
      schedulePoll(2000);
    }
  }

  let pollScheduled = false;
  function schedulePoll(delay) {
    if (pollScheduled) return;
    pollScheduled = true;
    clearTimeout(pollTimer);
    pollTimer = setTimeout(async () => {
      pollScheduled = false;
      await refresh();
    }, delay);
  }

  function applyState(next) {
    state = next;
    renderPartitions();
    renderPods(true);
    renderProgress();
    renderHistory();
    updateStartAvailability();
  }

  // ----------------------------------------------------------------- events
  partitionSelect.addEventListener("change", () => {
    selected.clear();
    renderPods(true);
    renderPartitions();
    schedulePreview();
  });
  [needCores, needPages, maxRedrain].forEach((el) => {
    el.addEventListener("input", schedulePreview);
  });
  $("drill-form").addEventListener("submit", startDrill);

  $("reset-btn").addEventListener("click", async () => {
    if (!confirm("恢复模拟节点到初始状态？将清空演练记录和所有 Pod 状态。")) return;
    try {
      const next = await api("POST", "/api/reset");
      selected.clear();
      planCache = null;
      clearFlash();
      applyState(next);
      showInfo("模拟节点已恢复初始状态。");
    } catch (error) {
      showError(error.message);
    }
  });

  // -------------------------------------------------------------- bootstrap
  applyState(engineState);
  schedulePreview();
  schedulePoll(1000);
})();
