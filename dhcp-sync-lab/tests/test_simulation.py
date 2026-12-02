"""DHCP 双机同步演练 —— 核心引擎单元测试（纯标准库，运行：python -m unittest）。"""

import unittest

from app.sim import POOL, SERVERS, DhcpSimulation


class Base(unittest.TestCase):
    def setUp(self):
        self.sim = DhcpSimulation()

    def request(self, server, client):
        r = self.sim.request_lease(server, client)
        self.assertTrue(r["ok"], msg=r.get("detail"))
        return r["lease"]

    def free(self, server):
        return self.sim.snapshot()["servers"][server]["free_ips"]

    def lease_view(self, server, lease_id):
        """从某台服务的视角查找租约（含过期记录）。"""
        return next(
            (l for l in self.sim.snapshot()["servers"][server]["leases"]
             if l["lease_id"] == lease_id),
            None,
        )

    def active_ips(self, server):
        return {l["ip"] for l in self.sim.snapshot()["servers"][server]["leases"]
                if l["status"] == "active"}


class TestBasicAllocation(Base):
    def test_pool_split_and_allocation(self):
        snap = self.sim.snapshot()
        self.assertEqual(len(snap["pool"]), len(POOL))
        # 地址池一分为二，两台初始可发地址不重叠
        self.assertEqual(set(self.free("dhcp-A")) & set(self.free("dhcp-B")), set())

        lease = self.request("dhcp-A", "pc-1")
        self.assertEqual(lease["ip"], "10.0.0.1")
        self.assertEqual(lease["status"], "active")
        self.assertNotIn("10.0.0.1", self.free("dhcp-A"))

    def test_same_ip_only_one_active_lease(self):
        # 先把 dhcp-A 的 4 个地址全部发出去，再释放其中一份，使该地址成为唯一可发地址
        held = [self.request("dhcp-A", f"pc-{i}") for i in range(4)]
        first = held[0]
        self.sim.release_lease("dhcp-A", first["lease_id"])
        second = self.request("dhcp-A", "pc-new")
        self.assertEqual(second["ip"], first["ip"])  # 同一地址再次发放
        self.assertNotEqual(second["lease_id"], first["lease_id"])
        active = [l for s in SERVERS for l in self.sim.snapshot()["servers"][s]["leases"]
                  if l["status"] == "active" and l["ip"] == first["ip"]]
        self.assertEqual(len(active), 2)  # 两台各持一份副本，但指向同一租约号
        self.assertEqual({l["lease_id"] for l in active}, {second["lease_id"]})


class TestBorrowWhileConnected(Base):
    def test_borrow_from_peer_when_local_exhausted(self):
        # dhcp-A 初始持有 4 个地址，全部发完
        for i in range(4):
            self.request("dhcp-A", f"a-pc-{i}")
        self.assertEqual(self.free("dhcp-A"), [])
        peer_before = list(self.free("dhcp-B"))

        # 第 5 个申请：连通时从对端借用空闲地址
        borrowed = self.request("dhcp-A", "a-pc-4")
        self.assertIn(borrowed["ip"], peer_before)
        self.assertEqual(borrowed["home_server"], "dhcp-B")
        self.assertEqual(borrowed["server"], "dhcp-A")
        self.assertNotIn(borrowed["ip"], self.free("dhcp-B"))
        # 借用发出的租约立即同步，双方都查得到
        self.assertIsNotNone(self.lease_view("dhcp-B", borrowed["lease_id"]))

    def test_exhausted_when_pool_empty(self):
        for i in range(8):
            self.request("dhcp-A", f"pc-{i}")
        r = self.sim.request_lease("dhcp-A", "pc-9")
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "地址池耗尽")


class TestPartitionAndReconnect(Base):
    def test_borrow_then_disconnect_independent_issue_then_reconcile(self):
        # 1) 连通时借用：dhcp-A 发完 4 个本机地址，再借走 dhcp-B 的两个
        for i in range(6):
            self.request("dhcp-A", f"a-pc-{i}")
        self.assertEqual(self.free("dhcp-A"), [])
        self.assertEqual(len(self.free("dhcp-B")), 2)

        # 2) 断开同步
        r = self.sim.set_link(False)
        self.assertTrue(r["changed"])
        self.assertFalse(self.sim.snapshot()["connected"])

        # 3) 断联后 dhcp-A 无地址、无法借用 → 拒绝且有明确原因
        denied = self.sim.request_lease("dhcp-A", "a-stranger")
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["reason"], "本地地址耗尽")
        self.assertIn("同步已断开", denied["detail"])

        # 4) dhcp-B 用手上剩余地址独立发放两份租约
        b1 = self.request("dhcp-B", "b-pc-1")
        b2 = self.request("dhcp-B", "b-pc-2")
        self.assertEqual(self.free("dhcp-B"), [])
        # 断联期间的租约不会出现在 dhcp-A 的视图中
        self.assertIsNone(self.lease_view("dhcp-A", b1["lease_id"]))
        self.assertIsNone(self.lease_view("dhcp-A", b2["lease_id"]))

        # 5) 推进 30 秒（租约时长 60，均不过期）后恢复同步
        self.sim.advance_clock(30)
        self.sim.set_link(True)
        # 恢复后两台都能查到断联期间发出且未到期的租约
        for lid in (b1["lease_id"], b2["lease_id"]):
            view_a = self.lease_view("dhcp-A", lid)
            view_b = self.lease_view("dhcp-B", lid)
            self.assertIsNotNone(view_a)
            self.assertIsNotNone(view_b)
            self.assertEqual(view_a["status"], "active")
            self.assertEqual(view_b["status"], "active")
            self.assertEqual(view_a["ttl"], 30)

        # 6) 断联前的历史租约同样仍可查、仍有效
        old = self.lease_view("dhcp-A", "L0001")
        self.assertEqual(old["status"], "active")

    def test_reconcile_keeps_renewal_during_partition(self):
        lease = self.request("dhcp-A", "pc-1")
        self.sim.set_link(False)
        # 断联期间推进 20 秒后在 dhcp-A 续租：从当前时刻重新计时
        self.sim.advance_clock(20)
        ok = self.sim.renew_lease("dhcp-A", lease["lease_id"])
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["lease"]["version"], 2)
        self.assertEqual(ok["lease"]["expires_at"], 20 + 60)
        self.sim.set_link(True)
        # 合并后对端看到的是续租后的新版本
        view = self.lease_view("dhcp-B", lease["lease_id"])
        self.assertEqual(view["version"], 2)
        self.assertEqual(view["expires_at"], 20 + 60)


class TestRenewalRejection(Base):
    def test_expired_lease_id_renewal_rejected(self):
        lease = self.request("dhcp-A", "pc-1")
        self.sim.advance_clock(61)  # 租约过期
        r = self.sim.renew_lease("dhcp-A", lease["lease_id"])
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "租约已过期")
        self.assertIn(lease["lease_id"], r["detail"])

    def test_renewal_rejected_after_ip_reissued(self):
        # 发空 dhcp-A 后释放第一份租约，其地址成为唯一可发地址并被再次发放
        held = [self.request("dhcp-A", f"pc-{i}") for i in range(4)]
        first = held[0]
        self.sim.release_lease("dhcp-A", first["lease_id"])
        second = self.request("dhcp-A", "pc-2")
        self.assertEqual(second["ip"], first["ip"])
        r = self.sim.renew_lease("dhcp-A", first["lease_id"])
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "地址已再次发放")
        self.assertIn(second["lease_id"], r["detail"])

    def test_unknown_lease_id_rejected(self):
        r = self.sim.renew_lease("dhcp-A", "L9999")
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "租约不存在")

    def test_valid_renewal_extends_expiry(self):
        lease = self.request("dhcp-A", "pc-1")
        self.sim.advance_clock(20)
        r = self.sim.renew_lease("dhcp-A", lease["lease_id"])
        self.assertTrue(r["ok"])
        self.assertEqual(r["lease"]["expires_at"], 20 + 60)
        self.assertEqual(r["lease"]["version"], 2)
        # 连通时续租同步到对端
        self.assertEqual(self.lease_view("dhcp-B", lease["lease_id"])["version"], 2)

    def test_renewal_unknown_id_while_disconnected(self):
        # 断联期间 dhcp-B 发的租约，dhcp-A 凭该号续租应被拒绝
        self.sim.set_link(False)
        lease = self.request("dhcp-B", "b-pc")
        r = self.sim.renew_lease("dhcp-A", lease["lease_id"])
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "租约不存在")
        self.assertIn("同步断开", r["detail"])


class TestClockAndRelease(Base):
    def test_expiry_returns_ip_to_home_server(self):
        # 借用地址过期后应回到归属服务 dhcp-B 的可发池
        for i in range(4):
            self.request("dhcp-A", f"a-{i}")
        borrowed = self.request("dhcp-A", "a-borrow")
        self.assertNotIn(borrowed["ip"], self.free("dhcp-B"))
        self.sim.advance_clock(61)
        self.assertIn(borrowed["ip"], self.free("dhcp-B"))
        self.assertNotIn(borrowed["ip"], self.free("dhcp-A"))

    def test_release_recycles_ip(self):
        lease = self.request("dhcp-A", "pc-1")
        self.sim.release_lease("dhcp-A", lease["lease_id"])
        self.assertIn(lease["ip"], self.free("dhcp-A"))
        # 已释放（过期态）的租约号续租同样被拒
        r = self.sim.renew_lease("dhcp-A", lease["lease_id"])
        self.assertFalse(r["ok"])

    def test_idempotent_link_toggle(self):
        self.assertTrue(self.sim.set_link(True)["ok"])  # 已连通，不报错
        self.assertTrue(self.sim.set_link(False)["changed"])
        self.assertFalse(self.sim.set_link(False)["changed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
