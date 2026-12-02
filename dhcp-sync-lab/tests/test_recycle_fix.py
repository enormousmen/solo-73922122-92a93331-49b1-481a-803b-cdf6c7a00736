"""回收错误修复的回归测试。

覆盖题目要求的回收/同步语义：
* 回收地址 → 断联 → 再发给新设备后，推进时钟或释放旧租约都不得让
  仍在使用的地址重回可发列表（同一地址只有一份有效租约，列表只显示
  实际可发地址）；
* 本机自有地址空闲即可再发，历史租约可查，旧号续租仍拒绝；
* 断联时在原发放方续租/释放，变更重连后才进入对端租约表，且合并时
  保留发放方结果；
* 借用地址仍在使用时，归属方即使看到旧副本到期也不能发放；
* 断联中无法确认借用租约结束时延后回收，重连后保留发放方结果并把
  空闲借用地址归还归属方。
"""

import unittest

from app.routes import create_app
from app.sim import SERVERS, DhcpSimulation


class RecycleFixBase(unittest.TestCase):
    def setUp(self):
        self.sim = DhcpSimulation()

    def request(self, server, client):
        r = self.sim.request_lease(server, client)
        self.assertTrue(r["ok"], msg=r.get("detail"))
        return r["lease"]

    def free(self, server):
        return list(self.sim.servers[server].free_ips)

    def view(self, server, lease_id):
        return next(
            (l for l in self.sim.snapshot()["servers"][server]["leases"]
             if l["lease_id"] == lease_id),
            None,
        )

    def authoritative_active_ids(self, ip):
        return {
            lease.lease_id
            for lease in self.sim._authoritative_copies(ip)
            if lease.is_active(self.sim.now)
        }

    def assertFreeListsClean(self):
        """所有可发列表都不得包含权威上仍被有效租约占用的地址。"""
        for server in SERVERS:
            for ip in self.free(server):
                self.assertFalse(
                    self.sim._ip_busy(ip),
                    f"{server} 可发列表中的 {ip} 仍有有效租约："
                    f"{self.authoritative_active_ids(ip)}",
                )

    def assertSingleActiveLeasePerIp(self):
        for ip in self.sim.snapshot()["pool"]:
            ids = self.authoritative_active_ids(ip)
            self.assertLessEqual(len(ids), 1, f"{ip} 存在多份有效租约：{ids}")


class TestHeadlineRecycleBug(RecycleFixBase):
    def test_recycle_native_then_partition_reissue_clock_does_not_revive(self):
        # 发空 dhcp-A 的 4 个本机地址，释放 L0001（10.0.0.1）完成回收
        for i in range(4):
            self.request("dhcp-A", f"a-pc-{i}")
        self.assertEqual(self.free("dhcp-A"), [])  # 4 个本机地址全部发出
        rel = self.sim.release_lease("dhcp-A", "L0001")
        self.assertTrue(rel["ok"])
        self.assertEqual(self.free("dhcp-A"), ["10.0.0.1"])

        # 断联后把回收地址发给新设备 → L0005 持有 10.0.0.1（仅 A 表）
        self.sim.set_link(False)
        new = self.request("dhcp-A", "new-device")
        self.assertEqual(new["ip"], "10.0.0.1")
        self.assertEqual(new["lease_id"], "L0005")
        self.assertEqual(self.free("dhcp-A"), [])

        # 推进时钟触发过期回收扫描（B 仍持有 L0001 的旧副本）
        self.sim.advance_clock(30)
        self.assertEqual(self.free("dhcp-A"), [])
        self.assertNotIn("10.0.0.1", self.free("dhcp-A"))
        self.assertEqual(self.authoritative_active_ids("10.0.0.1"), {"L0005"})
        self.assertFreeListsClean()
        self.assertSingleActiveLeasePerIp()

        # 再从对端视角释放旧租约号 L0001，仍不得把在用地址放回
        r = self.sim.release_lease("dhcp-B", "L0001")
        self.assertTrue(r["ok"])
        self.assertNotIn("10.0.0.1", self.free("dhcp-A"))
        self.assertEqual(self.authoritative_active_ids("10.0.0.1"), {"L0005"})
        self.assertFreeListsClean()

    def test_release_old_id_after_partition_reissue_without_clock(self):
        for i in range(4):
            self.request("dhcp-A", f"a-pc-{i}")
        self.sim.release_lease("dhcp-A", "L0001")
        self.sim.set_link(False)
        new = self.request("dhcp-A", "new-device")
        self.assertEqual(new["lease_id"], "L0005")

        # 不推进时钟，分别从两台服务释放旧号 L0001
        self.assertTrue(self.sim.release_lease("dhcp-B", "L0001")["ok"])
        self.assertTrue(self.sim.release_lease("dhcp-A", "L0001")["ok"])
        self.assertNotIn("10.0.0.1", self.free("dhcp-A"))
        self.assertEqual(self.authoritative_active_ids("10.0.0.1"), {"L0005"})
        self.assertFreeListsClean()

    def test_native_address_free_immediately_reissuable_during_partition_by_expiry(self):
        # 发空 A 的本机池，L0001=10.0.0.1 到期后回收，成为池中唯一可发地址
        for i in range(4):
            self.request("dhcp-A", f"pc-{i}")
        self.assertEqual(self.free("dhcp-A"), [])
        self.sim.set_link(False)
        self.sim.advance_clock(61)  # 本机自有租约过期 → 立即回收，不等重连
        self.assertEqual(self.free("dhcp-A"),
                         ["10.0.0.1", "10.0.0.2", "10.0.0.3", "10.0.0.4"])
        # 池头是 .1（按归属池顺序回收），新申请拿回 L0001 的地址
        again = self.request("dhcp-A", "pc-2")
        self.assertEqual(again["ip"], "10.0.0.1")
        self.assertNotEqual(again["lease_id"], "L0001")
        self.assertFreeListsClean()

    def test_native_release_during_partition_recycles_immediately_despite_peer_stale_copy(self):
        # 发空 A 本机池（L0001=.1 … L0004=.4，连通时均已同步给 B 独立副本）
        for i in range(4):
            self.request("dhcp-A", f"pc-{i}")
        self.sim.set_link(False)
        # A 在断联中释放自己发放的 L0001；B 的旧副本此刻仍显示有效
        self.assertTrue(self.sim.release_lease("dhcp-A", "L0001")["ok"])
        self.assertEqual(self.view("dhcp-B", "L0001")["status"], "active")  # 变更未泄漏
        # 本机自有地址一旦空闲即可再发：.1 是唯一可发地址
        self.assertEqual(self.free("dhcp-A"), ["10.0.0.1"])
        again = self.request("dhcp-A", "pc-new")
        self.assertEqual(again["ip"], "10.0.0.1")
        self.assertEqual(again["lease_id"], "L0005")
        self.assertFreeListsClean()

    def test_history_leases_still_queryable_and_old_id_renew_rejected(self):
        for i in range(4):
            self.request("dhcp-A", f"a-pc-{i}")
        self.sim.release_lease("dhcp-A", "L0001")
        self.sim.set_link(False)
        new = self.request("dhcp-A", "new-pc")  # L0005 再次持有 10.0.0.1
        # 历史租约记录两台都保留可查
        old_a = self.view("dhcp-A", "L0001")
        old_b = self.view("dhcp-B", "L0001")
        self.assertIsNotNone(old_a)
        self.assertIsNotNone(old_b)
        self.assertEqual(old_a["status"], "expired")
        # 旧号续租 → 更具体的“地址已再次发放”，并指明新租约号
        r = self.sim.renew_lease("dhcp-A", "L0001")
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "地址已再次发放")
        self.assertIn(new["lease_id"], r["detail"])
        # 新号续租仍成功
        ok = self.sim.renew_lease("dhcp-A", new["lease_id"])
        self.assertTrue(ok["ok"], msg=ok.get("detail"))


class TestPartitionIsolationAndReconcile(RecycleFixBase):
    def test_renew_at_issuer_stays_local_until_reconnect(self):
        self.request("dhcp-A", "pc-1")  # L0001
        self.sim.set_link(False)
        self.sim.advance_clock(20)
        ok = self.sim.renew_lease("dhcp-A", "L0001")
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["lease"]["version"], 2)
        self.assertEqual(ok["lease"]["expires_at"], 80)

        # 断联中对端 B 仍持有独立旧副本：v1、t=60 到期、TTL=40
        peer_view = self.view("dhcp-B", "L0001")
        self.assertEqual(peer_view["version"], 1)
        self.assertEqual(peer_view["expires_at"], 60)
        self.assertEqual(peer_view["ttl"], 40)

        # 重连合并后 B 保留发放方的续租结果
        self.sim.set_link(True)
        peer_view = self.view("dhcp-B", "L0001")
        self.assertEqual(peer_view["version"], 2)
        self.assertEqual(peer_view["expires_at"], 80)
        self.assertEqual(peer_view["ttl"], 60)

    def test_release_at_issuer_preserved_on_reconnect(self):
        self.request("dhcp-A", "pc-1")  # L0001
        self.sim.set_link(False)
        self.assertTrue(self.sim.release_lease("dhcp-A", "L0001")["ok"])

        # 断联中 B 的副本未被修改，仍显示有效
        self.assertEqual(self.view("dhcp-B", "L0001")["status"], "active")
        # A 本机已回收该自有地址
        self.assertIn("10.0.0.1", self.free("dhcp-A"))

        self.sim.set_link(True)
        merged = self.view("dhcp-B", "L0001")
        self.assertEqual(merged["status"], "expired")
        self.assertTrue(merged["released"])
        # 合并后旧号续租仍被拒绝
        r = self.sim.renew_lease("dhcp-A", "L0001")
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "租约已过期")


class TestBorrowedAddressRules(RecycleFixBase):
    def _borrow_one(self):
        """A 发完 4 个本机地址后借用 B 的 10.0.0.5（L0005）。"""
        for i in range(4):
            self.request("dhcp-A", f"a-pc-{i}")
        borrowed = self.request("dhcp-A", "a-borrow")
        self.assertEqual(borrowed["ip"], "10.0.0.5")
        self.assertEqual(borrowed["home_server"], "dhcp-B")
        self.assertEqual(borrowed["lease_id"], "L0005")
        return borrowed

    def test_borrowed_renewal_blocks_owner_stale_expiry(self):
        self._borrow_one()
        self.sim.set_link(False)

        # t=30 在原发放方 A 续租借用租约 → 新到期 t=90、v2（仅 A 表）
        self.sim.advance_clock(30)
        ren = self.sim.renew_lease("dhcp-A", "L0005")
        self.assertTrue(ren["ok"])
        self.assertEqual(ren["lease"]["expires_at"], 90)
        self.assertEqual(ren["lease"]["version"], 2)
        # 归属方 B 的旧副本仍是 v1 / t=60
        stale = self.view("dhcp-B", "L0005")
        self.assertEqual(stale["version"], 1)
        self.assertEqual(stale["expires_at"], 60)

        # 推进到 t=61：B 看到旧副本已到期，但 A 的续租副本仍有效（到 t=90）
        self.sim.advance_clock(31)
        self.assertEqual(self.view("dhcp-B", "L0005")["status"], "expired")
        self.assertTrue(self.sim._ip_busy("10.0.0.5"))
        self.assertEqual(self.authoritative_active_ids("10.0.0.5"), {"L0005"})

        # 归属方 B 的可发列表绝不能出现仍在使用的借用地址
        self.assertNotIn("10.0.0.5", self.free("dhcp-B"))
        self.assertNotIn("10.0.0.5", self.free("dhcp-A"))
        self.assertFreeListsClean()

        # B 用自己的 .6/.7/.8 独立发放三份，任何一份都不是 .5
        got = [self.request("dhcp-B", f"b-pc-{i}")["ip"] for i in range(3)]
        self.assertEqual(set(got), {"10.0.0.6", "10.0.0.7", "10.0.0.8"})
        self.assertEqual(self.free("dhcp-B"), [])
        # B 手上彻底无地址且断联 → 明确拒绝，而不是把在用的借用地址发出去
        denied = self.sim.request_lease("dhcp-B", "b-stranger")
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["reason"], "本地地址耗尽")
        self.assertSingleActiveLeasePerIp()

        # 重连后 B 看到发放方的续租结果；地址继续保留在借用方
        self.sim.set_link(True)
        merged = self.view("dhcp-B", "L0005")
        self.assertEqual(merged["version"], 2)
        self.assertEqual(merged["expires_at"], 90)
        self.assertNotIn("10.0.0.5", self.free("dhcp-B"))

    def test_borrowed_expiry_during_partition_deferred_until_reconnect(self):
        self._borrow_one()
        self.sim.set_link(False)
        self.sim.advance_clock(61)  # 借用租约按原期限到期，A 未续租

        # 断联中归属方 B 无法确认借用结局 → 不回收 .5
        self.assertNotIn("10.0.0.5", self.free("dhcp-B"))
        # A 的本机自有地址 .1-.4 正常回收
        self.assertEqual(self.free("dhcp-A"),
                         ["10.0.0.1", "10.0.0.2", "10.0.0.3", "10.0.0.4"])

        # 重连合并后，空闲借用地址归还归属方
        self.sim.set_link(True)
        self.assertIn("10.0.0.5", self.free("dhcp-B"))

        # B 先消耗池头 .6/.7/.8，再申请即可拿回归还的 .5
        for i in range(3):
            self.request("dhcp-B", f"b-{i}")
        rehome = self.request("dhcp-B", "b-rehome")
        self.assertEqual(rehome["ip"], "10.0.0.5")
        self.assertEqual(rehome["home_server"], "dhcp-B")
        self.assertEqual(rehome["server"], "dhcp-B")
        self.assertFreeListsClean()

    def test_borrowed_release_at_issuer_during_partition_returns_on_reconnect(self):
        self._borrow_one()
        self.sim.set_link(False)
        self.assertTrue(self.sim.release_lease("dhcp-A", "L0005")["ok"])

        # 断联中延后回收：B 列表暂无 .5
        self.assertNotIn("10.0.0.5", self.free("dhcp-B"))
        # 重连保留发放方释放结果，并把空闲借用地址归还 B
        self.sim.set_link(True)
        self.assertIn("10.0.0.5", self.free("dhcp-B"))
        merged = self.view("dhcp-B", "L0005")
        self.assertEqual(merged["status"], "expired")
        self.assertTrue(merged["released"])
        self.assertFreeListsClean()

    def test_borrowed_recycled_before_partition_owner_reissues_old_release_safe(self):
        # 连通时借用 .5 后又释放回收（.5 回到 B 池尾）
        self._borrow_one()
        self.assertTrue(self.sim.release_lease("dhcp-A", "L0005")["ok"])
        self.assertEqual(self.free("dhcp-B"),
                         ["10.0.0.6", "10.0.0.7", "10.0.0.8", "10.0.0.5"])

        # 断联后 B 依次发出 .6/.7/.8，最后把 .5 作为本机自有地址再发（L0009）
        self.sim.set_link(False)
        self.assertEqual(self.request("dhcp-B", "b-1")["ip"], "10.0.0.6")
        self.assertEqual(self.request("dhcp-B", "b-2")["ip"], "10.0.0.7")
        self.assertEqual(self.request("dhcp-B", "b-3")["ip"], "10.0.0.8")
        reissue = self.request("dhcp-B", "b-new")
        self.assertEqual(reissue["ip"], "10.0.0.5")
        self.assertEqual(reissue["lease_id"], "L0009")
        self.assertEqual(self.free("dhcp-B"), [])

        # 此时释放旧借用租约 L0005（分别从原发放方 A 和归属方 B 操作）
        self.assertTrue(self.sim.release_lease("dhcp-A", "L0005")["ok"])
        self.assertTrue(self.sim.release_lease("dhcp-B", "L0005")["ok"])
        # 推进时钟再次触发扫描
        self.sim.advance_clock(30)

        # 在用量的 .5 绝不能因旧租约的释放/过期而复活进 B 可发列表
        self.assertNotIn("10.0.0.5", self.free("dhcp-B"))
        self.assertEqual(self.authoritative_active_ids("10.0.0.5"), {"L0009"})
        self.assertFreeListsClean()
        self.assertSingleActiveLeasePerIp()

        # 重连后新租约同步，结论不变
        self.sim.set_link(True)
        self.assertNotIn("10.0.0.5", self.free("dhcp-B"))
        self.assertEqual(self.authoritative_active_ids("10.0.0.5"), {"L0009"})


class TestRecycleStoryOverHttp(unittest.TestCase):
    """通过与网页完全相同的 JSON API 走一遍标题剧情。"""

    def setUp(self):
        self.client = create_app().test_client()

    def post(self, path, payload):
        return self.client.post(path, json=payload)

    def state(self):
        return self.client.get("/api/state").get_json()

    def free(self, server):
        return self.state()["servers"][server]["free_ips"]

    def test_headline_story_over_http(self):
        self.post("/api/reset", {})
        # A 发空本机池
        for i in range(4):
            r = self.post("/api/lease/request", {"server": "dhcp-A", "client": f"a-{i}"})
            self.assertEqual(r.status_code, 200)
        # 回收 L0001 → 断联 → 再发给新设备
        self.assertEqual(self.post("/api/lease/release",
                                   {"server": "dhcp-A", "lease_id": "L0001"}).status_code, 200)
        self.assertEqual(self.post("/api/link", {"connected": False}).status_code, 200)
        r = self.post("/api/lease/request", {"server": "dhcp-A", "client": "new-device"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["lease"]["ip"], "10.0.0.1")
        self.assertEqual(r.get_json()["lease"]["lease_id"], "L0005")

        # 推进时钟 + 从 B 释放旧号：在用地址不得复活
        self.assertEqual(self.post("/api/clock", {"seconds": 30}).status_code, 200)
        self.assertEqual(self.post("/api/lease/release",
                                   {"server": "dhcp-B", "lease_id": "L0001"}).status_code, 200)
        state = self.state()
        self.assertNotIn("10.0.0.1", state["servers"]["dhcp-A"]["free_ips"])
        active_01 = [
            l["lease_id"]
            for s in ("dhcp-A", "dhcp-B")
            for l in state["servers"][s]["leases"]
            if l["ip"] == "10.0.0.1" and l["status"] == "active"
        ]
        # 两台各一份 L0005 副本（连通前仅 A 有；此处仍断联，只有 A）
        self.assertEqual(active_01, ["L0005"])

        # 页面仍可渲染
        self.assertEqual(self.client.get("/").status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
