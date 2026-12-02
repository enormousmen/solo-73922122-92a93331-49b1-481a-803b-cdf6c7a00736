// DHCP 双机同步演练前端：所有操作走 JSON API，操作后整体刷新状态。
const $ = (sel, root = document) => root.querySelector(sel);
const api = async (path, payload) => {
  const resp = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload || {}),
  });
  return resp.json();
};

let state = null;

function showBanner(ok, text) {
  const el = $("#banner");
  el.className = `banner ${ok ? "ok" : "err"}`;
  el.textContent = text;
  clearTimeout(showBanner._t);
  showBanner._t = setTimeout(() => el.classList.add("hidden"), 8000);
}

function render() {
  $("#clock").textContent = `t=${state.now}`;
  $("#lifetime").textContent = `${state.lifetime}s`;
  const chip = $("#link-chip");
  chip.className = `chip ${state.connected ? "up" : "down"}`;
  $("#link-state").textContent = state.connected ? "连通" : "断开";
  $("#btn-link").textContent = state.connected ? "断开同步" : "恢复同步";

  document.querySelectorAll(".card").forEach((card) => {
    const srv = state.servers[card.dataset.server];
    $(".free-count", card).textContent = srv.free_ips.length;
    $(".active-count", card).textContent = srv.active_count;
    $(".epoch", card).textContent = srv.epoch;

    const ipBox = $(".free-ips", card);
    ipBox.innerHTML = "";
    if (srv.free_ips.length === 0) {
      const span = document.createElement("span");
      span.className = "ip empty";
      span.textContent = "（手上已无可用地址）";
      ipBox.appendChild(span);
    } else {
      srv.free_ips.forEach((ip) => {
        const span = document.createElement("span");
        span.className = "ip";
        span.textContent = ip;
        ipBox.appendChild(span);
      });
    }

    const tbody = $("tbody", card);
    tbody.innerHTML = "";
    srv.leases.forEach((l) => {
      const tr = document.createElement("tr");
      if (l.status === "expired") tr.className = "expired-row";
      tr.innerHTML = `
        <td class="mono">${l.lease_id}${l.version > 1 ? ` v${l.version}` : ""}</td>
        <td class="mono">${l.ip}</td>
        <td>${l.client}</td>
        <td>${l.server}${l.home_server !== l.server ? "（借）" : ""}</td>
        <td class="mono">t=${l.issued_at} → t=${l.expires_at}</td>
        <td class="mono">${l.status === "active" ? l.ttl + "s" : "—"}</td>
        <td><span class="tag ${l.status}">${l.status === "active" ? "有效" : "过期"}</span></td>
        <td></td>`;
      const ops = tr.lastElementChild;
      const renewBtn = document.createElement("button");
      renewBtn.className = "mini";
      renewBtn.textContent = "续租";
      renewBtn.onclick = () => {
        $("#renew-server").value = srv.name;
        $("#renew-id").value = l.lease_id;
        $("#renew-form").requestSubmit();
      };
      const releaseBtn = document.createElement("button");
      releaseBtn.className = "mini danger";
      releaseBtn.textContent = "释放";
      releaseBtn.onclick = async () => {
        const r = await api("/api/lease/release", { server: srv.name, lease_id: l.lease_id });
        showBanner(r.ok, r.ok ? `租约 ${l.lease_id} 已释放` : `${r.reason}：${r.detail}`);
        refresh();
      };
      ops.append(renewBtn, releaseBtn);
      tbody.appendChild(tr);
    });
  });

  const logList = $("#log-list");
  logList.innerHTML = "";
  state.logs.forEach((log) => {
    const li = document.createElement("li");
    li.className = log.level;
    li.innerHTML = `<span class="t">t=${log.t}</span>${log.message}`;
    logList.appendChild(li);
  });
}

async function refresh() {
  state = await (await fetch("/api/state")).json();
  render();
}

$("#request-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const r = await api("/api/lease/request", {
    server: $("#req-server").value,
    client: $("#req-client").value,
  });
  if (r.ok) {
    showBanner(true, `申请成功：${r.lease.client} 获得 ${r.lease.ip}，租约号 ${r.lease.lease_id}，t=${r.lease.expires_at} 到期`);
    $("#req-client").value = "";
  } else {
    showBanner(false, `申请被拒绝（${r.reason}）：${r.detail}`);
  }
  refresh();
});

$("#renew-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const r = await api("/api/lease/renew", {
    server: $("#renew-server").value,
    lease_id: $("#renew-id").value,
  });
  if (r.ok) {
    showBanner(true, `续租成功：${r.lease.lease_id}（${r.lease.ip}）新到期时刻 t=${r.lease.expires_at}`);
  } else {
    showBanner(false, `续租被拒绝（${r.reason}）：${r.detail}`);
  }
  refresh();
});

$("#btn-advance").addEventListener("click", async () => {
  const r = await api("/api/clock", { seconds: Number($("#advance-seconds").value) });
  if (!r.ok) showBanner(false, `${r.reason}：${r.detail}`);
  refresh();
});

$("#btn-link").addEventListener("click", async () => {
  const connected = state.connected; // 当前为连通则点按后断开
  const r = await api("/api/link", { connected: !connected });
  if (r.ok && r.changed) showBanner(true, connected ? "同步已断开，两台开始独立发放" : "同步已恢复，双方租约已合并");
  refresh();
});

$("#btn-reset").addEventListener("click", async () => {
  await api("/api/reset", {});
  showBanner(true, "演练已重置");
  refresh();
});

// ------------------------------------------------------------------
// 回收修复剧情一键演示：每一步都走上面同一套 JSON API（等价于人工点按钮），
// 关键不变量在前端对照 /api/state 做 PASS/FAIL 校验，输出到剧情面板。
// ------------------------------------------------------------------
const storyOutput = $("#story-output");
let storyBusy = false;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function storyLine(text, kind = "info") {
  const line = document.createElement("div");
  line.className = `story-line ${kind}`;
  line.textContent = text;
  storyOutput.appendChild(line);
  storyOutput.classList.remove("hidden");
  storyOutput.scrollTop = storyOutput.scrollHeight;
}

function storyCheck(cond, label) {
  storyLine(`${cond ? "  ✅ PASS" : "  ❌ FAIL"}  ${label}`, cond ? "pass" : "fail");
  return cond;
}

async function storyStep(title, payload) {
  storyLine(`▶ ${title}`, "info");
  const result = await api(payload.path, payload.body || {});
  await refresh();
  await sleep(240);  // 让两张卡片/日志的变化在页面上可跟随
  return result;
}

function setStoryButtonsDisabled(disabled) {
  document.querySelectorAll(".story-btn").forEach((b) => { b.disabled = disabled; });
}

async function runStoryRecycle() {
  if (storyBusy) return;
  storyBusy = true;
  setStoryButtonsDisabled(true);
  storyOutput.innerHTML = "";
  let allPass = true;
  try {
    await api("/api/reset", {});
    await refresh();
    storyLine("剧情① 回收再发：回收地址 → 断开同步 → 发给新设备 → 推进时钟/释放旧号，在用地址不得复活", "title");

    for (let i = 0; i < 4; i++) {
      await storyStep(`dhcp-A 为 a-pc-${i} 申请（发空本机池 10.0.0.1~.4）`,
        { path: "/api/lease/request", body: { server: "dhcp-A", client: `a-pc-${i}` } });
    }
    const rel = await storyStep("释放 L0001，回收 10.0.0.1",
      { path: "/api/lease/release", body: { server: "dhcp-A", lease_id: "L0001" } });
    allPass &= storyCheck(rel.ok, "L0001 释放成功");
    allPass &= storyCheck(state.servers["dhcp-A"].free_ips.includes("10.0.0.1"),
      "回收后 dhcp-A 可发列表含 10.0.0.1");

    await storyStep("断开同步（两台开始独立发放）",
      { path: "/api/link", body: { connected: false } });
    const re = await storyStep("断联后 dhcp-A 把 10.0.0.1 发给新设备 new-device",
      { path: "/api/lease/request", body: { server: "dhcp-A", client: "new-device" } });
    allPass &= storyCheck(re.ok && re.lease.ip === "10.0.0.1" && re.lease.lease_id === "L0005",
      `新设备领到 ${re.lease ? `${re.lease.ip} / ${re.lease.lease_id}` : "（被拒绝）"}`);
    allPass &= storyCheck(!state.servers["dhcp-A"].free_ips.includes("10.0.0.1"),
      "再发后 10.0.0.1 已从 dhcp-A 可发列表摘除");

    await storyStep("推进时钟 30 秒（触发过期回收扫描，B 仍持 L0001 旧副本）",
      { path: "/api/clock", body: { seconds: 30 } });
    allPass &= storyCheck(!state.servers["dhcp-A"].free_ips.includes("10.0.0.1"),
      "推进时钟后，仍被 L0005 使用的 10.0.0.1 没有被旧副本放回可发列表");

    const relOld = await storyStep("从 dhcp-B 视角释放旧租约号 L0001",
      { path: "/api/lease/release", body: { server: "dhcp-B", lease_id: "L0001" } });
    allPass &= storyCheck(relOld.ok, "旧号 L0001 的释放请求被接受（记录保留）");
    allPass &= storyCheck(!state.servers["dhcp-A"].free_ips.includes("10.0.0.1"),
      "释放旧租约后 10.0.0.1 仍不在可发列表");
    const active01 = state.servers["dhcp-A"].leases
      .filter((l) => l.ip === "10.0.0.1" && l.status === "active")
      .map((l) => l.lease_id);
    allPass &= storyCheck(active01.length === 1 && active01[0] === "L0005",
      `10.0.0.1 只有一份有效租约：${active01.join(", ") || "无"}`);

    const renewOld = await api("/api/lease/renew", { server: "dhcp-A", lease_id: "L0001" });
    allPass &= storyCheck(!renewOld.ok && renewOld.reason === "地址已再次发放",
      `旧号 L0001 续租被拒（${renewOld.reason}）并指向新租约`);

    await storyStep("恢复同步（合并并复核回收）",
      { path: "/api/link", body: { connected: true } });
    storyLine(allPass ? "剧情① 全部校验通过：回收错误已修复，列表只显示实际可发地址。"
                       : "剧情① 存在未通过校验，请查看上方 ❌ 行与事件日志。",
      allPass ? "title" : "fail");
    showBanner(allPass, allPass ? "剧情① 演示完成：断联后回收再发不再让在用地址复活"
                               : "剧情① 有校验未通过，见剧情输出面板");
  } finally {
    storyBusy = false;
    setStoryButtonsDisabled(false);
    refresh();
  }
}

async function runStoryBorrow() {
  if (storyBusy) return;
  storyBusy = true;
  setStoryButtonsDisabled(true);
  storyOutput.innerHTML = "";
  let allPass = true;
  try {
    await api("/api/reset", {});
    await refresh();
    storyLine("剧情② 借用续租：A 借用 B 的 10.0.0.5；断联中在原发放方 A 续租；B 的旧副本到期也不得发放该地址", "title");

    for (let i = 0; i < 4; i++) {
      await storyStep(`dhcp-A 为 a-pc-${i} 申请（本机池 .1~.4 发空）`,
        { path: "/api/lease/request", body: { server: "dhcp-A", client: `a-pc-${i}` } });
    }
    const bor = await storyStep("连通时 dhcp-A 借用 dhcp-B 的空闲地址 10.0.0.5（L0005）",
      { path: "/api/lease/request", body: { server: "dhcp-A", client: "a-borrow" } });
    allPass &= storyCheck(bor.ok && bor.lease.ip === "10.0.0.5"
      && bor.lease.home_server === "dhcp-B" && bor.lease.lease_id === "L0005",
      `借用生效：${bor.lease ? `${bor.lease.lease_id} / ${bor.lease.ip} / 归属 ${bor.lease.home_server}` : "失败"}`);

    await storyStep("断开同步",
      { path: "/api/link", body: { connected: false } });
    await storyStep("推进时钟 30 秒（t=30，租约均未到期）",
      { path: "/api/clock", body: { seconds: 30 } });
    const ren = await storyStep("在原发放方 dhcp-A 续租 L0005（t=60 → t=90，v2）",
      { path: "/api/lease/renew", body: { server: "dhcp-A", lease_id: "L0005" } });
    allPass &= storyCheck(ren.ok && ren.lease.version === 2 && ren.lease.expires_at === 90,
      `发放方续租成功：v${ren.lease?.version}，到期 t=${ren.lease?.expires_at}`);

    const bStale = state.servers["dhcp-B"].leases.find((l) => l.lease_id === "L0005");
    allPass &= storyCheck(bStale.version === 1 && bStale.expires_at === 60,
      `断联中变更不进对端表：dhcp-B 仍持旧副本 v${bStale.version} / 到期 t=${bStale.expires_at}`);

    await storyStep("再推进 31 秒（t=61：dhcp-B 的 L0005 旧副本已到期）",
      { path: "/api/clock", body: { seconds: 31 } });
    allPass &= storyCheck(!state.servers["dhcp-B"].free_ips.includes("10.0.0.5"),
      "归属方 dhcp-B 即使看到旧副本到期，可发列表也没有 10.0.0.5（仍被 A 续租使用）");

    const bReq = await storyStep("dhcp-B 申请地址（只能用自己池里的 .6）",
      { path: "/api/lease/request", body: { server: "dhcp-B", client: "b-pc-1" } });
    allPass &= storyCheck(bReq.ok && bReq.lease.ip !== "10.0.0.5",
      `dhcp-B 领到 ${bReq.lease ? bReq.lease.ip : bReq.reason}，未发放在用的借用地址 .5`);

    await storyStep("恢复同步（合并并保留发放方 A 的续租结果）",
      { path: "/api/link", body: { connected: true } });
    const bMerged = state.servers["dhcp-B"].leases.find((l) => l.lease_id === "L0005");
    allPass &= storyCheck(bMerged.version === 2 && bMerged.expires_at === 90,
      `重连后 dhcp-B 看到续租结果：v${bMerged.version} / 到期 t=${bMerged.expires_at}`);
    allPass &= storyCheck(!state.servers["dhcp-B"].free_ips.includes("10.0.0.5"),
      "续租有效期间 10.0.0.5 仍不归还给归属方");

    await storyStep("推进时钟 30 秒（t=91：续租后的借用租约到期）",
      { path: "/api/clock", body: { seconds: 30 } });
    allPass &= storyCheck(state.servers["dhcp-B"].free_ips.includes("10.0.0.5"),
      "空闲的借用地址 10.0.0.5 已在恢复同步后归还归属方 dhcp-B");

    storyLine(allPass ? "剧情② 全部校验通过：借用地址在用时绝不发放；断联续租重连保留；空闲借用地址归还。"
                       : "剧情② 存在未通过校验，请查看上方 ❌ 行与事件日志。",
      allPass ? "title" : "fail");
    showBanner(allPass, allPass ? "剧情② 演示完成：借用续租、旧副本到期拦截与归还语义正确"
                               : "剧情② 有校验未通过，见剧情输出面板");
  } finally {
    storyBusy = false;
    setStoryButtonsDisabled(false);
    refresh();
  }
}

$("#btn-story-recycle").addEventListener("click", runStoryRecycle);
$("#btn-story-borrow").addEventListener("click", runStoryBorrow);
$("#btn-story-clear").addEventListener("click", () => {
  storyOutput.innerHTML = "";
  storyOutput.classList.add("hidden");
});

refresh();
