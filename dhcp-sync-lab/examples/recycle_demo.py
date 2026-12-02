"""回收修复剧情的 HTTP 端到端演示（与网页按钮调用的是同一套 JSON API）。

剧情 A（回收再发）：
    发空 dhcp-A 本机池 → 释放 L0001 回收 10.0.0.1 → 断开同步 →
    把 10.0.0.1 发给新设备 L0005 → 推进时钟 / 从对端释放旧号 L0001 →
    断言仍在使用的 10.0.0.1 不会重回 dhcp-A 可发列表，且同址只有一份
    有效租约；旧号续租被拒（地址已再次发放）。

剧情 B（借用续租）：
    dhcp-A 发空本机池后借用 dhcp-B 的 10.0.0.5（L0005）→ 断联 →
    t=30 在原发放方 A 续租（v2, t=90）→ 断言对端 B 仍持旧副本（隔离）→
    推进到 t=61 使 B 的旧副本到期 → 断言 B 的可发列表不含 .5、B 申请
    不会拿到 .5（池空时明确拒绝）→ 重连保留续租结果 → 再推进到 t=91
    租约真正到期 → 断言空闲借用地址 .5 归还 B。

剧情 C（旧借用租约释放触发）：
    借用 .5 后连通状态释放回收 → 断联 → B 把 .6/.7/.8 发出后再把 .5
    作为本机地址再发（L0009）→ 分别从 A/B 释放旧借用号 L0005 并推进
    时钟 → 断言在用的 .5 不复活。

用法：
    python examples/recycle_demo.py                 # 默认 http://127.0.0.1:8000
    BASE_URL=http://localhost:8000 python examples/recycle_demo.py
"""

import os
import sys

import requests

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")

failures = 0
checks = 0


def check(cond, label):
    global failures, checks
    checks += 1
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}")
    if not cond:
        failures += 1


def call(method, path, payload=None):
    resp = requests.request(method, BASE + path, json=payload or {}, timeout=5)
    try:
        data = resp.json()
    except ValueError:
        data = {"_raw": resp.text}
    return resp.status_code, data


def post(path, payload=None):
    return call("POST", path, payload)


def state():
    return requests.get(BASE + "/api/state", timeout=5).json()


def free(server, snap=None):
    snap = snap or state()
    return snap["servers"][server]["free_ips"]


def lease_view(server, lease_id, snap=None):
    snap = snap or state()
    return next((l for l in snap["servers"][server]["leases"]
                 if l["lease_id"] == lease_id), None)


def active_ids_for_ip(snap, ip):
    return sorted({
        l["lease_id"]
        for s in ("dhcp-A", "dhcp-B")
        for l in snap["servers"][s]["leases"]
        if l["ip"] == ip and l["status"] == "active"
    })


def banner(title):
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def story_a():
    banner("剧情 A · 回收再发：断联后旧副本不得复活在用地址")
    post("/api/reset")
    for i in range(4):
        code, r = post("/api/lease/request", {"server": "dhcp-A", "client": f"a-pc-{i}"})
        assert code == 200, r
    code, r = post("/api/lease/release", {"server": "dhcp-A", "lease_id": "L0001"})
    assert code == 200, r
    check(free("dhcp-A") == ["10.0.0.1"], f"释放 L0001 后 A 可发 = {free('dhcp-A')}")

    post("/api/link", {"connected": False})
    code, r = post("/api/lease/request", {"server": "dhcp-A", "client": "new-device"})
    assert code == 200, r
    new = r["lease"]
    check((new["ip"], new["lease_id"]) == ("10.0.0.1", "L0005"),
          f"断联后新设备领到 {new['ip']} / {new['lease_id']}")
    check("10.0.0.1" not in free("dhcp-A"), "再发后 .1 不在 A 可发列表")

    code, _ = post("/api/clock", {"seconds": 30})
    assert code == 200
    snap = state()
    check("10.0.0.1" not in snap["servers"]["dhcp-A"]["free_ips"],
          f"推进时钟 +30 后 A 可发 = {snap['servers']['dhcp-A']['free_ips']}（.1 未复活）")
    check(active_ids_for_ip(snap, "10.0.0.1") == ["L0005"],
          f".1 的有效租约仅 L0005：{active_ids_for_ip(snap, '10.0.0.1')}")

    code, r = post("/api/lease/release", {"server": "dhcp-B", "lease_id": "L0001"})
    assert code == 200, r
    snap = state()
    check("10.0.0.1" not in snap["servers"]["dhcp-A"]["free_ips"],
          "从 B 释放旧号 L0001 后 .1 仍不在 A 可发列表")

    code, r = post("/api/lease/renew", {"server": "dhcp-A", "lease_id": "L0001"})
    check(code == 409 and r.get("reason") == "地址已再次发放" and "L0005" in r.get("detail", ""),
          f"旧号 L0001 续租被拒：HTTP {code} {r.get('reason')}（{r.get('detail')}）")

    post("/api/link", {"connected": True})
    snap = state()
    check("10.0.0.1" not in snap["servers"]["dhcp-A"]["free_ips"],
          "恢复同步后 .1 仍由 L0005 使用，不在可发列表")


def story_b():
    banner("剧情 B · 借用续租：发放方断联续租，归属方旧副本到期也不发放")
    post("/api/reset")
    for i in range(4):
        code, r = post("/api/lease/request", {"server": "dhcp-A", "client": f"a-pc-{i}"})
        assert code == 200, r
    code, r = post("/api/lease/request", {"server": "dhcp-A", "client": "a-borrow"})
    assert code == 200, r
    bor = r["lease"]
    check((bor["ip"], bor["lease_id"], bor["home_server"]) == ("10.0.0.5", "L0005", "dhcp-B"),
          f"借用生效：{bor['lease_id']} / {bor['ip']} / 归属 {bor['home_server']}")

    post("/api/link", {"connected": False})
    post("/api/clock", {"seconds": 30})
    code, r = post("/api/lease/renew", {"server": "dhcp-A", "lease_id": "L0005"})
    assert code == 200, r
    ren = r["lease"]
    check(ren["version"] == 2 and ren["expires_at"] == 90,
          f"原发放方 A 断联续租 L0005：v{ren['version']}，到期 t={ren['expires_at']}")

    snap = state()
    stale = lease_view("dhcp-B", "L0005", snap)
    check(stale["version"] == 1 and stale["expires_at"] == 60,
          f"断联中变更不进对端表：B 视图仍为 v{stale['version']} / t={stale['expires_at']}")

    post("/api/clock", {"seconds": 31})  # t=61，B 的旧副本到期
    snap = state()
    check(lease_view("dhcp-B", "L0005", snap)["status"] == "expired",
          "B 视角的 L0005 旧副本已过期")
    check("10.0.0.5" not in snap["servers"]["dhcp-B"]["free_ips"],
          f"B 可发 = {snap['servers']['dhcp-B']['free_ips']}（旧副本到期也不得发放 .5）")

    code, r = post("/api/lease/request", {"server": "dhcp-B", "client": "b-pc-1"})
    check(code == 200 and r["lease"]["ip"] != "10.0.0.5",
          f"B 申请领到 {r.get('lease', {}).get('ip')}，不是在用的借用地址 .5")

    # B 把自己池里剩余 .7/.8 也发掉，再次申请必须被拒绝而非拿到 .5
    for name in ("b-pc-2", "b-pc-3"):
        post("/api/lease/request", {"server": "dhcp-B", "client": name})
    code, r = post("/api/lease/request", {"server": "dhcp-B", "client": "b-stranger"})
    check(code == 409 and r.get("reason") == "本地地址耗尽",
          f"B 自有池耗尽且断联 → HTTP {code} {r.get('reason')}（不借用/不发 .5）")

    post("/api/link", {"connected": True})
    snap = state()
    merged = lease_view("dhcp-B", "L0005", snap)
    check(merged["version"] == 2 and merged["expires_at"] == 90,
          f"重连后 B 保留发放方续租结果：v{merged['version']} / t={merged['expires_at']}")
    check("10.0.0.5" not in snap["servers"]["dhcp-B"]["free_ips"],
          "续租有效期间 .5 不归还归属方")

    post("/api/clock", {"seconds": 30})  # t=91 > 90
    snap = state()
    check("10.0.0.5" in snap["servers"]["dhcp-B"]["free_ips"],
          f"续租租约到期后，空闲借用地址 .5 归还 B：B 可发 = {snap['servers']['dhcp-B']['free_ips']}")


def story_c():
    banner("剧情 C · 旧借用租约释放触发：归属方再发后旧号操作不得复活地址")
    post("/api/reset")
    for i in range(4):
        post("/api/lease/request", {"server": "dhcp-A", "client": f"a-pc-{i}"})
    post("/api/lease/request", {"server": "dhcp-A", "client": "a-borrow"})  # L0005 .5
    post("/api/lease/release", {"server": "dhcp-A", "lease_id": "L0005"})   # 连通时回收 .5
    check(free("dhcp-B")[-1] == "10.0.0.5", f"连通释放后 .5 在 B 池尾：{free('dhcp-B')}")

    post("/api/link", {"connected": False})
    for i, ip in enumerate(("10.0.0.6", "10.0.0.7", "10.0.0.8"), start=1):
        code, r = post("/api/lease/request", {"server": "dhcp-B", "client": f"b-{i}"})
        assert code == 200 and r["lease"]["ip"] == ip, r
    code, r = post("/api/lease/request", {"server": "dhcp-B", "client": "b-new"})
    assert code == 200, r
    check((r["lease"]["ip"], r["lease"]["lease_id"]) == ("10.0.0.5", "L0009"),
          f"B 断联中把回收的 .5 作为自有地址再发：{r['lease']['lease_id']}")

    post("/api/lease/release", {"server": "dhcp-A", "lease_id": "L0005"})
    post("/api/lease/release", {"server": "dhcp-B", "lease_id": "L0005"})
    post("/api/clock", {"seconds": 30})
    snap = state()
    check("10.0.0.5" not in snap["servers"]["dhcp-B"]["free_ips"],
          f"释放旧借用号 + 推时钟后 B 可发 = {snap['servers']['dhcp-B']['free_ips']}（.5 未复活）")
    check(active_ids_for_ip(snap, "10.0.0.5") == ["L0009"],
          f".5 唯一有效租约为 L0009：{active_ids_for_ip(snap, '10.0.0.5')}")

    post("/api/link", {"connected": True})
    snap = state()
    check("10.0.0.5" not in snap["servers"]["dhcp-B"]["free_ips"],
          "重连合并后结论不变：.5 仍由 L0009 持有")


def main():
    try:
        requests.get(BASE + "/api/state", timeout=5).raise_for_status()
    except requests.RequestException as exc:
        print(f"无法连接 {BASE}：{exc}\n请先启动服务（docker compose up --build 或 "
              "gunicorn --workers 1 --threads 8 wsgi:app）", file=sys.stderr)
        return 2

    story_a()
    story_b()
    story_c()

    banner(f"结果：{checks - failures}/{checks} 项校验通过，{failures} 项失败")
    final = state()
    print(f"最终 t={final['now']}，同步={'连通' if final['connected'] else '断开'}")
    for name, srv in final["servers"].items():
        print(f"  {name}: 可发 {srv['free_ips']}，有效租约 {srv['active_count']} 份，"
              f"记录 {len(srv['leases'])} 条")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
