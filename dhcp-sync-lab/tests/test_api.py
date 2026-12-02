"""Flask API 端到端冒烟测试（使用测试客户端，无需监听端口）。"""

import unittest

from app.routes import create_app


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.client = self.app.test_client()

    def post(self, path, payload):
        return self.client.post(path, json=payload)

    def get_state(self):
        return self.client.get("/api/state").get_json()

    def test_full_flow_over_http(self):
        # 页面可渲染
        self.assertEqual(self.client.get("/").status_code, 200)

        # 申请 5 个：第 5 个触发跨机借用
        for i in range(5):
            r = self.post("/api/lease/request", {"server": "dhcp-A", "client": f"pc-{i}"})
            self.assertEqual(r.status_code, 200)
        borrowed = r.get_json()["lease"]
        self.assertEqual(borrowed["home_server"], "dhcp-B")

        # 断联 → 无地址的 dhcp-A 再申请被拒（HTTP 409 + 原因）
        self.post("/api/link", {"connected": False})
        denied = self.post("/api/lease/request", {"server": "dhcp-A", "client": "x"})
        self.assertEqual(denied.status_code, 409)
        self.assertEqual(denied.get_json()["reason"], "本地地址耗尽")

        # 对端独立发放
        ok = self.post("/api/lease/request", {"server": "dhcp-B", "client": "b1"})
        lid = ok.get_json()["lease"]["lease_id"]

        # 恢复同步后双方可见
        self.post("/api/link", {"connected": True})
        state = self.get_state()
        self.assertIn(lid, [l["lease_id"] for l in state["servers"]["dhcp-A"]["leases"]])

        # 过期旧号续租被拒
        self.post("/api/clock", {"seconds": 61})
        r = self.post("/api/lease/renew", {"server": "dhcp-A", "lease_id": lid})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["reason"], "租约已过期")

        # 参数错误
        bad = self.post("/api/clock", {"seconds": -3})
        self.assertEqual(bad.status_code, 400)

        # 重置
        self.assertEqual(self.post("/api/reset", {}).status_code, 200)
        state = self.get_state()
        self.assertEqual(state["now"], 0)
        self.assertEqual(len(state["servers"]["dhcp-A"]["leases"]), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
