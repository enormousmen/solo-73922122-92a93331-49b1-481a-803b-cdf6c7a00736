"""DHCP 双机同步演练 —— 核心仿真引擎（纯 Python，不依赖 Flask，便于单测）。

模型说明
========
* 两台 DHCP 服务 ``dhcp-A`` / ``dhcp-B`` 共用一个小地址池，地址池按初始归属
  （home server）一分为二；本机地址发完且同步连通时，可向对端借用空闲地址。
* 全场景使用一个共享虚拟时钟（单位：秒），页面上的“推进时钟”会同时推进两台
  服务，使租约到期行为可控、可复现。
* 每份租约有全局唯一租约号（L0001…）。租约记录即使过期也保留在 ``leases``
  字典中，这样“用过期的租约号续租”可以被明确拒绝并给出原因，而不是得到一个
  含义模糊的“租约不存在”。
* 同一地址同一时刻只允许存在一份有效（未过期）租约：发放/续租前都会校验。
* 断开同步期间两台独立发放；恢复同步时合并双方在断联期间产生的租约，合并后
  两台都能查到对方发出且尚未到期的租约。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Optional

SERVERS = ("dhcp-A", "dhcp-B")
POOL = [f"10.0.0.{i}" for i in range(1, 9)]  # 共用小地址池：8 个地址
LEASE_LIFETIME = 60  # 默认租约时长（虚拟秒）


@dataclass
class Lease:
    lease_id: str
    ip: str
    client: str
    server: str  # 实际发放该租约的服务
    home_server: str  # 地址的初始归属服务（用于到期回收）
    issued_at: int
    expires_at: int
    version: int = 1  # 续租次数（每次续租 +1）

    def is_active(self, now: int) -> bool:
        return now < self.expires_at

    def to_dict(self, now: int) -> dict:
        return {
            "lease_id": self.lease_id,
            "ip": self.ip,
            "client": self.client,
            "server": self.server,
            "home_server": self.home_server,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "ttl": max(0, self.expires_at - now),
            "status": "active" if self.is_active(now) else "expired",
            "version": self.version,
        }


@dataclass
class _Server:
    name: str
    free_ips: list[str] = field(default_factory=list)  # 当前可发放的地址
    leases: dict[str, Lease] = field(default_factory=dict)  # 本服务持有的租约副本
    epoch: int = 0  # 断联代际：每次断开 +1，页面用于提示独立发放轮次


class DhcpSimulation:
    """线程安全的双机 DHCP 仿真器。"""

    def __init__(self, pool: Optional[list[str]] = None,
                 lifetime: int = LEASE_LIFETIME):
        pool = list(pool if pool is not None else POOL)
        self._lock = threading.RLock()
        self.now = 0
        self.lifetime = lifetime
        self.connected = True
        self._counter = 0
        self.logs: list[dict] = []
        half = (len(pool) + 1) // 2
        homes = {SERVERS[0]: pool[:half], SERVERS[1]: pool[half:]}
        self.servers: dict[str, _Server] = {}
        for name in SERVERS:
            self.servers[name] = _Server(name=name, free_ips=list(homes[name]))
        self.home_of = {ip: srv for srv, ips in homes.items() for ip in ips}

    # ------------------------------------------------------------------ #
    # 内部工具
    # ------------------------------------------------------------------ #
    def _other(self, server: str) -> str:
        return SERVERS[1] if server == SERVERS[0] else SERVERS[0]

    def _next_lease_id(self) -> str:
        self._counter += 1
        return f"L{self._counter:04d}"

    def _log(self, level: str, message: str) -> None:
        self.logs.append({"t": self.now, "level": level, "message": message})
        # 仅保留最近 300 条，避免演练页面无限增长
        if len(self.logs) > 300:
            self.logs = self.logs[-300:]

    def _purge_expired(self) -> None:
        """过期租约的地址回收到地址归属服务的可发池。

        过期记录本身保留在 leases 中（标记为 expired），用于旧租约号续租校验。
        回收前再次确认该地址没有更新的有效租约，保证同址唯一有效租约。
        """
        for name in SERVERS:
            srv = self.servers[name]
            for lease in list(srv.leases.values()):
                if lease.is_active(self.now):
                    continue
                if any(other.is_active(self.now) and other.ip == lease.ip
                       and other.lease_id != lease.lease_id
                       for other in srv.leases.values()):
                    continue
                home = self.servers[lease.home_server]
                if lease.ip not in home.free_ips:
                    # 按过期顺序回收到池尾：先到期的地址优先参与再次发放
                    home.free_ips.append(lease.ip)

    # ------------------------------------------------------------------ #
    # 对外操作
    # ------------------------------------------------------------------ #
    def request_lease(self, server: str, client: str) -> dict:
        """机器向指定服务申请新地址。"""
        with self._lock:
            if server not in self.servers:
                return self._fail("未知服务", f"服务 {server} 不存在")
            client = (client or "").strip()
            if not client:
                return self._fail("参数错误", "机器名称不能为空")
            srv = self.servers[server]

            ip = srv.free_ips.pop(0) if srv.free_ips else None
            borrowed_from = None
            if ip is None:
                if self.connected:
                    peer = self.servers[self._other(server)]
                    if peer.free_ips:
                        ip = peer.free_ips.pop(0)
                        borrowed_from = peer.name
                    else:
                        msg = (f"{server} 地址已用完，对端 {peer.name} 也没有空闲地址，"
                               "整个地址池耗尽")
                        self._log("error", f"申请拒绝：{msg}")
                        return self._fail("地址池耗尽", msg)
                else:
                    msg = (f"{server} 手上可用地址已用完，且同步已断开，"
                           "无法从对端借用地址")
                    self._log("error", f"申请拒绝：{msg}")
                    return self._fail("本地地址耗尽", msg)

            lease = Lease(
                lease_id=self._next_lease_id(),
                ip=ip,
                client=client,
                server=server,
                home_server=self.home_of[ip],
                issued_at=self.now,
                expires_at=self.now + self.lifetime,
            )
            srv.leases[lease.lease_id] = lease

            if borrowed_from:
                self._log("info",
                          f"{server} 本机地址用完，向 {borrowed_from} 借用空闲地址 "
                          f"{ip}，发放租约 {lease.lease_id}（{client}）")
            else:
                self._log("info",
                          f"{server} 发放地址 {ip}，租约 {lease.lease_id}（{client}），"
                          f"{self.lifetime} 秒后到期")

            # 连通时立即同步给对端，保证双方都能查到
            if self.connected:
                self.servers[self._other(server)].leases[lease.lease_id] = lease
                self._log("sync",
                          f"租约 {lease.lease_id} 已同步至 {self._other(server)}")
            return {"ok": True, "lease": lease.to_dict(self.now)}

    def renew_lease(self, server: str, lease_id: str) -> dict:
        """凭租约号续租。过期租约号、地址已再次发放的租约号一律拒绝。"""
        with self._lock:
            if server not in self.servers:
                return self._fail("未知服务", f"服务 {server} 不存在")
            lease_id = (lease_id or "").strip()
            srv = self.servers[server]
            lease = srv.leases.get(lease_id)

            # 1) 租约号不存在（可能是对端断联期间发出、本机尚不知道的号）
            if lease is None:
                if self.connected:
                    peer = self.servers[self._other(server)]
                    lease = peer.leases.get(lease_id)
                if lease is None:
                    msg = (f"租约号 {lease_id or '(空)'} 不存在：{server} 查无此租约"
                           + ("" if self.connected else "（同步断开中，无法向对端查询）"))
                    self._log("error", f"续租拒绝：{msg}")
                    return self._fail("租约不存在", msg)

            # 2) 原地址已经被一份更新的有效租约占用（同一地址只能一份有效租约）。
            #    即使旧租约同时已过期，也优先报更具体的“地址已再次发放”。
            conflict = next(
                (other for other in srv.leases.values()
                 if other.ip == lease.ip
                 and other.lease_id != lease.lease_id
                 and other.is_active(self.now)),
                None,
            )
            if conflict is not None:
                msg = (f"原地址 {lease.ip} 已再次发放给租约 {conflict.lease_id}"
                       f"（机器 {conflict.client}），租约 {lease_id} 不能续租")
                self._log("error", f"续租拒绝：{msg}")
                return self._fail("地址已再次发放", msg)

            # 3) 租约已过期（地址尚未再次发放时）
            if not lease.is_active(self.now):
                msg = (f"租约 {lease_id} 已过期（到期时刻 t={lease.expires_at}，"
                       f"当前 t={self.now}），过期租约号不能续租，请重新申请地址")
                self._log("error", f"续租拒绝：{msg}")
                return self._fail("租约已过期", msg)

            old_expiry = lease.expires_at
            lease.expires_at = self.now + self.lifetime
            lease.version += 1
            srv.leases[lease_id] = lease
            if self.connected:
                self.servers[self._other(server)].leases[lease_id] = lease
            self._log(
                "info",
                f"租约 {lease_id}（{lease.client} / {lease.ip}）续租成功，"
                f"到期时刻 t={old_expiry} → t={lease.expires_at}"
                + ("" if self.connected else "（同步断开，仅本机生效，恢复后合并）"),
            )
            return {"ok": True, "lease": lease.to_dict(self.now)}

    def release_lease(self, server: str, lease_id: str) -> dict:
        """释放租约（演练辅助操作，便于构造“地址已再次发放”等场景）。"""
        with self._lock:
            if server not in self.servers:
                return self._fail("未知服务", f"服务 {server} 不存在")
            srv = self.servers[server]
            lease = srv.leases.get(lease_id)
            if lease is None and self.connected:
                lease = self.servers[self._other(server)].leases.get(lease_id)
            if lease is None:
                msg = f"租约号 {lease_id or '(空)'} 不存在，无法释放"
                self._log("error", msg)
                return self._fail("租约不存在", msg)

            home = self.servers[lease.home_server]
            if lease.ip not in home.free_ips and not any(
                o.is_active(self.now) and o.ip == lease.ip and o.lease_id != lease.lease_id
                for o in self.servers[lease.server].leases.values()
            ):
                home.free_ips.append(lease.ip)
            # 置为立即过期，记录保留（旧号续租仍会被明确拒绝）
            lease.expires_at = min(lease.expires_at, self.now)
            for name in SERVERS:
                if lease_id in self.servers[name].leases:
                    self.servers[name].leases[lease_id] = lease
            self._log("info", f"租约 {lease_id}（{lease.ip}）已手动释放，地址回到可发池")
            return {"ok": True, "lease": lease.to_dict(self.now)}

    def set_link(self, connected: bool) -> dict:
        """断开 / 恢复两台服务之间的同步连接。"""
        with self._lock:
            if connected == self.connected:
                state = "连通" if connected else "断开"
                self._log("warn", f"同步连接已是{state}状态，操作无变化")
                return {"ok": True, "changed": False}
            self.connected = connected
            if connected:
                merged = self._reconcile()
                self._log("sync",
                          "同步恢复：合并双方断联期间的租约，"
                          f"合并后各持有 {merged} 份租约副本")
            else:
                for name in SERVERS:
                    self.servers[name].epoch += 1
                self._log("warn",
                          "同步连接已断开：两台服务开始独立发放，"
                          "只能使用各自手上的可用地址")
            return {"ok": True, "changed": True}

    def _reconcile(self) -> int:
        """恢复同步时合并双方租约：未过期的租约两边都要能查到。"""
        a, b = self.servers[SERVERS[0]], self.servers[SERVERS[1]]
        merged_ids = set(a.leases) | set(b.leases)
        for lease_id in merged_ids:
            la, lb = a.leases.get(lease_id), b.leases.get(lease_id)
            if la is not None and lb is not None:
                # 同一租约两边都有（含续租），取较新的版本
                chosen = la if (la.version, la.expires_at) >= (lb.version, lb.expires_at) else lb
            else:
                chosen = la or lb
            a.leases[lease_id] = chosen
            b.leases[lease_id] = chosen
        return len(merged_ids)

    def advance_clock(self, seconds: int) -> dict:
        """推进共享虚拟时钟，并回收过期租约的地址。"""
        with self._lock:
            try:
                seconds = int(seconds)
            except (TypeError, ValueError):
                return self._fail("参数错误", "推进秒数必须是整数")
            if seconds <= 0:
                return self._fail("参数错误", "推进秒数必须大于 0")
            self.now += seconds
            self._purge_expired()
            # 两台各持一份租约副本，按租约号去重后统计，避免份数翻倍
            unique_leases = {
                lease_id: lease
                for name in SERVERS
                for lease_id, lease in self.servers[name].leases.items()
            }
            active = sum(1 for lease in unique_leases.values()
                         if lease.is_active(self.now))
            expired = sum(1 for lease in unique_leases.values()
                          if not lease.is_active(self.now))
            self._log("info",
                      f"虚拟时钟推进 {seconds} 秒 → t={self.now}；"
                      f"当前有效租约 {active} 份，累计过期 {expired} 份，"
                      "过期地址已回收到归属服务")
            return {"ok": True, "now": self.now}

    def reset(self) -> dict:
        """重置整个演练。"""
        with self._lock:
            self.__init__(list(self.home_of.keys()), self.lifetime)
            self._log("info", "演练已重置，地址池与租约全部清空")
            return {"ok": True}

    def _fail(self, reason: str, detail: str) -> dict:
        return {"ok": False, "reason": reason, "detail": detail}

    # ------------------------------------------------------------------ #
    # 状态快照（供页面/API 使用）
    # ------------------------------------------------------------------ #
    def snapshot(self) -> dict:
        with self._lock:
            servers = {}
            for name in SERVERS:
                srv = self.servers[name]
                leases = sorted(
                    (lease.to_dict(self.now) for lease in srv.leases.values()),
                    key=lambda d: d["lease_id"],
                )
                servers[name] = {
                    "name": name,
                    "free_ips": list(srv.free_ips),
                    "leases": leases,
                    "active_count": sum(1 for d in leases if d["status"] == "active"),
                    "epoch": srv.epoch,
                }
            return {
                "now": self.now,
                "connected": self.connected,
                "lifetime": self.lifetime,
                "pool": list(self.home_of.keys()),
                "servers": servers,
                "logs": list(reversed(self.logs[:120])),
            }
