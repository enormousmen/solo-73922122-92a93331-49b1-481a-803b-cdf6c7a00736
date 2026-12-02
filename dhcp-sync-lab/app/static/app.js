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

refresh();
