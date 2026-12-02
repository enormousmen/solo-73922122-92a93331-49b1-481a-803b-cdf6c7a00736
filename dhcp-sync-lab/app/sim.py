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
* 同一地址同一时刻只允许存在一份有效（未过期）租约：发放/续租前都会校验，
  回收地址时以“原发放方副本”的权威状态为准。

回收正确性（本次修复的核心）
----------------------------
* 两台服务的租约表各自保存**独立的 Lease 副本**：连通时的同步、恢复时的合并
  都是把状态复制一份给对端，而不是共享同一个对象。断联期间在原发放方做的
  续租 / 释放只修改发放方自己的副本，重连合并后才进入对端租约表。
* 地址回收（``_recycle_locked``）按地址逐个决策：对每个租约号只采信
  ``lease.server``（原发放方）表里的副本——断联时发放方的续租会延长它、
  释放会把它置为结束；对端的旧副本过期不代表地址真的空闲。
* 只要某个地址存在一份权威有效租约，它就绝不会出现在任何可发列表中；
  发放时还会再做一次权威占用校验，保证“列表只显示实际可发的地址”。
* 本机自有地址（最新租约由归属方自己发放）一旦空闲（过期或释放、且无更新
  有效租约）立即回收，断联中也能马上再发；历史租约记录保留可查，旧号续租
  仍按“地址已再次发放 / 租约已过期”拒绝。
* 借用地址（发放方 != 地址归属方）在断联期间归属方只有旧副本，无法确认借用
  租约是否已在发放方结束，因此**暂不回收**，等重连合并、保留发放方的续租 /
  释放结果后，再把空闲的借用地址归还归属方；若发放方已续租、地址仍在用，
  即使归属方看到旧副本到期也不会发放。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from typing import Optional

SERVERS = ("dhcp-A", "dhcp-B")
POOL = [f"10.0.0.{i}" for i in range(1, 9)]  # 共用小地址池：8 个地址
LEASE_LIFETIME = 60  # 默认租约时长（虚拟秒）


@dataclass
class Lease:
    lease_id: str
    ip: str
    client: str
    server: str  # 实际发放该租约的服务（原发放方，合并/回收时的权威方）
    home_server: str  # 地址的初始归属服务（用于到期回收）
    issued_at: int
    expires_at: int
    version: int = 1  # 续租次数（每次续租 +1）
    released: bool = False  # 是否经 release 接口手动释放

    def clone(self) -> "Lease":
        """返回一份字段独立的副本（Lease 字段均为不可变标量）。"""
        return replace(self)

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
            "released": self.released,
        }


@dataclass
class _Server:
    name: str
    free_ips: list[str] = field(default_factory=list)  # 当前可发放的地址（均为本机归属池）
    leases: dict[str, Lease] = field(default_factory=dict)  # 本服务持有的租约副本（独立对象）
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
        # 每个归属服务的静态归属地址（保持池顺序，回收时按此顺序入池尾）
        self.home_pool: dict[str, list[str]] = {name: list(ips) for name, ips in homes.items()}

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

    def _authoritative_copies(self, ip: str) -> list[Lease]:
        """某地址上每个租约号的**权威副本**：原发放方（``lease.server``）表里那份。

        断联期间两台的租约表互不共享对象：发放方本地续租/释放只改自己的副本，
        对端仍持有旧副本。回收与占用判断一律以原发放方副本为准，避免对端的
        过期旧副本把“仍在使用”的地址错误放回可发池。
        """
        authoritative: dict[str, Lease] = {}
        for name in SERVERS:
            for lease in self.servers[name].leases.values():
                if lease.ip == ip and name == lease.server:
                    authoritative[lease.lease_id] = lease
        return list(authoritative.values())

    def _ip_busy(self, ip: str, now: Optional[int] = None) -> bool:
        """该地址是否存在一份权威有效租约（同号在对端的旧副本不算）。"""
        now = self.now if now is None else now
        return any(lease.is_active(now) for lease in self._authoritative_copies(ip))

    def _remove_free(self, srv: _Server, ip: str) -> None:
        if ip in srv.free_ips:
            srv.free_ips.remove(ip)

    def _pop_issuable(self, srv: _Server) -> Optional[str]:
        """从某服务可发池头部取一个**当前确实空闲**的地址。

        若池中残留了被有效租约占用的地址（理论上回收校验已阻止，这里是发放
        边界的兜底），剔除并跳过，保证不会把在用地址再次发出。
        """
        while srv.free_ips:
            ip = srv.free_ips.pop(0)
            if not self._ip_busy(ip):
                return ip
            self._log("warn",
                      f"{srv.name} 可发列表中的 {ip} 仍被有效租约占用，已将其从可发列表剔除")
        return None

    def _recycle_locked(self) -> list[str]:
        """按归属逐地址回收确认空闲的地址，返回本次新回收的 IP 列表。

        决策规则见模块文档；本方法在时钟推进、手动释放、恢复合并之后调用，
        并自带可发列表修复（busy 地址不得留在列表中）。
        """
        recycled: list[str] = []
        for home in SERVERS:
            home_srv = self.servers[home]
            for ip in self.home_pool[home]:
                auth = self._authoritative_copies(ip)

                # 1) 仍有权威有效租约 → 地址在用，绝不能出现在可发列表
                active = [lease for lease in auth if lease.is_active(self.now)]
                if active:
                    if ip in home_srv.free_ips:
                        self._remove_free(home_srv, ip)
                        self._log("warn",
                                  f"可发列表中的 {ip} 仍有有效租约 {active[0].lease_id}"
                                  f"（{active[0].client}），已从 {home} 可发列表剔除")
                    continue

                # 2) 已无有效租约。取最新一份租约（租约号零填充，字典序即发放先后）
                latest = max(auth, key=lambda lease: lease.lease_id, default=None)

                # 3) 断联中最新租约是借用租约（发放方是对端）：归属方只有旧副本，
                #    无法确认借用结局 → 暂不回收，等重连合并发放方结果后再处理。
                if latest is not None and latest.server != home and not self.connected:
                    continue

                # 4) 本机自有地址空闲即可再发；连通时借用租约结束则归还归属方。
                if ip not in home_srv.free_ips:
                    home_srv.free_ips.append(ip)
                    if latest is not None and latest.server != home:
                        self._log("sync",
                                  f"借用地址 {ip} 的租约 {latest.lease_id} 已结束，"
                                  f"归还归属方 {home} 的可发列表（t={self.now}）")
                    else:
                        self._log("info",
                                  f"地址 {ip} 的租约已结束，回收至 {home} 可发列表"
                                  f"（t={self.now}）")
                    recycled.append(ip)
        return recycled

    def _purge_expired(self) -> None:
        """旧版内部入口的兼容别名：过期回收统一走 ``_recycle_locked``。"""
        self._recycle_locked()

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

            ip = self._pop_issuable(srv)
            borrowed_from = None
            if ip is None:
                if self.connected:
                    peer = self.servers[self._other(server)]
                    ip = self._pop_issuable(peer)
                    if ip is not None:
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
            # 发放方表持有权威对象；连通时给对端一份独立副本
            srv.leases[lease.lease_id] = lease
            if self.connected:
                self.servers[self._other(server)].leases[lease.lease_id] = lease.clone()

            if borrowed_from:
                self._log("info",
                          f"{server} 本机地址用完，向 {borrowed_from} 借用空闲地址 "
                          f"{ip}，发放租约 {lease.lease_id}（{client}）")
                self._log("sync",
                          f"租约 {lease.lease_id} 已同步至 {self._other(server)}")
            else:
                self._log("info",
                          f"{server} 发放地址 {ip}，租约 {lease.lease_id}（{client}），"
                          f"{self.lifetime} 秒后到期")
                if self.connected:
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

            # 连通时允许用对端副本中的租约号操作（同步后双方本就各有副本）；
            # 断联时不跨链路查询，对端断联期间发出的租约在本机查无此号。
            if lease is None and self.connected:
                peer_lease = self.servers[self._other(server)].leases.get(lease_id)
                if peer_lease is not None:
                    lease = peer_lease.clone()
                    srv.leases[lease_id] = lease

            # 1) 租约号不存在（可能是对端断联期间发出、本机尚不知道的号）
            if lease is None:
                msg = (f"租约号 {lease_id or '(空)'} 不存在：{server} 查无此租约"
                       + ("" if self.connected else "（同步断开中，无法向对端查询）"))
                self._log("error", f"续租拒绝：{msg}")
                return self._fail("租约不存在", msg)

            # 2) 原地址已经被一份更新的有效租约占用（同一地址只能一份有效租约）。
            #    以原发放方权威副本为准，跨断联的再发放也能发现。
            #    即使旧租约同时已过期，也优先报更具体的“地址已再次发放”。
            conflict = next(
                (other for other in self._authoritative_copies(lease.ip)
                 if other.lease_id != lease.lease_id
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
            lease.released = False
            srv.leases[lease_id] = lease
            if self.connected:
                # 连通：把续租后的独立副本同步给对端
                self.servers[self._other(server)].leases[lease_id] = lease.clone()
            self._log(
                "info",
                f"租约 {lease_id}（{lease.client} / {lease.ip}）续租成功，"
                f"到期时刻 t={old_expiry} → t={lease.expires_at}"
                + ("" if self.connected else "（同步断开，仅在原发放方本机生效，恢复后合并）"),
            )
            return {"ok": True, "lease": lease.to_dict(self.now)}

    def release_lease(self, server: str, lease_id: str) -> dict:
        """释放租约（演练辅助操作，便于构造“地址已再次发放”等场景）。"""
        with self._lock:
            if server not in self.servers:
                return self._fail("未知服务", f"服务 {server} 不存在")
            lease_id = (lease_id or "").strip()
            srv = self.servers[server]
            lease = srv.leases.get(lease_id)
            if lease is None and self.connected:
                peer_lease = self.servers[self._other(server)].leases.get(lease_id)
                if peer_lease is not None:
                    lease = peer_lease.clone()
                    srv.leases[lease_id] = lease
            if lease is None:
                msg = f"租约号 {lease_id or '(空)'} 不存在，无法释放"
                self._log("error", msg)
                return self._fail("租约不存在", msg)

            # 置为立即结束并打 released 标记：记录保留（旧号续租仍会被明确拒绝），
            # 合并时原发放方的释放结果以此标记/到期时刻为准。
            lease.released = True
            lease.expires_at = min(lease.expires_at, self.now)
            if self.connected:
                self.servers[self._other(server)].leases[lease_id] = lease.clone()

            # 统一走权威回收：同址若已有更新的有效租约（如旧号在再发放后被释放），
            # 地址不会被放回可发池。
            self._recycle_locked()
            self._log("info",
                      f"租约 {lease_id}（{lease.ip}，{lease.client}）已手动释放，"
                      "已按权威租约状态校验回收")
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
                returned = self._recycle_locked()
                self._log("sync",
                          "同步恢复：合并双方断联期间的租约（"
                          f"{merged} 个租约号），以原发放方副本为准保留续租/释放结果；"
                          f"{len(returned)} 个空闲地址归还归属方可发池"
                          + (f"：{', '.join(returned)}" if returned else ""))
            else:
                for name in SERVERS:
                    self.servers[name].epoch += 1
                self._log("warn",
                          "同步连接已断开：两台服务开始独立发放，"
                          "只能使用各自手上的可用地址；断联期间的变更暂不同步")
            return {"ok": True, "changed": True}

    def _reconcile(self) -> int:
        """恢复同步时合并双方租约。

        每个租约号取**原发放方表里的副本**作为合并结果——断联期间在原发放方
        做的续租（version/expires_at 更新）或释放（released/expires_at 收窄）
        都必须保留；断联期间对端新发出的租约号只存在于一方，直接并入。
        合并后两边持有的是内容相同但互相独立的副本对象。
        """
        a, b = self.servers[SERVERS[0]], self.servers[SERVERS[1]]
        merged_ids = set(a.leases) | set(b.leases)
        for lease_id in merged_ids:
            la, lb = a.leases.get(lease_id), b.leases.get(lease_id)
            if la is not None and lb is not None:
                issuer = la.server  # server 字段在两份副本上一致，记录原发放方
                chosen = la if issuer == SERVERS[0] else lb
                if chosen is None:  # 防御性兜底
                    chosen = la if (la.version, la.expires_at) >= (lb.version, lb.expires_at) else lb
            else:
                chosen = la or lb
            a.leases[lease_id] = chosen.clone()
            b.leases[lease_id] = chosen.clone()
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
            recycled = self._recycle_locked()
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
                      f"当前有效租约 {active} 份，累计过期 {expired} 份"
                      + (f"；本次回收地址：{', '.join(recycled)}" if recycled else ""))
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
