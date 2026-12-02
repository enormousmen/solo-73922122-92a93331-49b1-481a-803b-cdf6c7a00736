"""端到端操作样例：对运行中的演练页（默认 http://127.0.0.1:8000）走一遍完整剧情。

用法：
    python examples/demo.py                 # 默认地址
    BASE_URL=http://localhost:8000 python examples/demo.py

剧情：连通借用 → 断开同步 → 各自发放（含拒绝）→ 推进时钟 →
      恢复同步合并租约 → 过期旧号续租被拒 → 地址再发放后旧号续租再被拒 → 正常续租
"""

import os
import sys

import requests

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def call(title, method, path, **kwargs):
    print(f"\n>>> {title}  [{method} {path}] {kwargs.get('json', '')}")
    resp = requests.request(method, BASE + path, timeout=5, **kwargs)
    data = resp.json()
    print(f"    HTTP {resp.status_code} -> {data}")
    return data


def free_ips(state, server):
    return state["servers"][server]["free_ips"]


def main():
    s = call("重置演练，获得干净初始状态", "POST", "/api/reset")
    state = requests.get(BASE + "/api/state", timeout=5).json()
    print("\n初始地址池：", state["pool"])
    print("dhcp-A 可发：", free_ips(state, "dhcp-A"))
    print("dhcp-B 可发：", free_ips(state, "dhcp-B"))

    # 1) dhcp-A 发完本机 4 个地址，第 5 个必须向 dhcp-B 借用
    for i in range(5):
        call(f"dhcp-A 为 a-pc-{i} 申请地址", "POST", "/api/lease/request",
             json={"server": "dhcp-A", "client": f"a-pc-{i}"})
    state = requests.get(BASE + "/api/state", timeout=5).json()
    print("\n借用后 dhcp-A 可发：", free_ips(state, "dhcp-A"))
    print("借用后 dhcp-B 可发：", free_ips(state, "dhcp-B"), "（被借走的地址已从对端摘走）")

    # 2) 断开同步
    call("断开两台服务的同步连接", "POST", "/api/link", json={"connected": False})

    # 3) 断联后 dhcp-A 手上无地址，申请必须被拒绝并给出原因
    call("断联后 dhcp-A 继续申请（预期拒绝）", "POST", "/api/lease/request",
         json={"server": "dhcp-A", "client": "a-stranger"})

    # 4) dhcp-B 用手上剩余地址独立发放
    b_leases = []
    for name in ("b-pc-1", "b-pc-2"):
        r = call(f"断联期间 dhcp-B 独立为 {name} 发放", "POST", "/api/lease/request",
                 json={"server": "dhcp-B", "client": name})
        b_leases.append(r["lease"]["lease_id"])

    state = requests.get(BASE + "/api/state", timeout=5).json()
    a_view = {l["lease_id"] for l in state["servers"]["dhcp-A"]["leases"]}
    print("\n断联期间 dhcp-A 视角是否看得到对端新租约：",
          {lid: (lid in a_view) for lid in b_leases}, "（预期全为 False）")

    # 5) 推进 30 秒（租约 60 秒，均未到期），然后恢复同步
    call("推进虚拟时钟 30 秒", "POST", "/api/clock", json={"seconds": 30})
    call("恢复同步连接（触发租约合并）", "POST", "/api/link", json={"connected": True})
    state = requests.get(BASE + "/api/state", timeout=5).json()
    a_view = {l["lease_id"]: l for l in state["servers"]["dhcp-A"]["leases"]}
    print("\n恢复后 dhcp-A 对断联期间租约的视角：")
    for lid in b_leases:
        print("   ", lid, a_view[lid]["status"], "剩余", a_view[lid]["ttl"], "秒")

    # 6) 断联期间的租约在恢复后续租（从当前 t=30 重新计时 → t=90 到期）
    call(f"恢复后凭 {b_leases[0]} 正常续租", "POST", "/api/lease/renew",
         json={"server": "dhcp-A", "lease_id": b_leases[0]})

    # 7) 再推进 31 秒 → t=61，t=0 发放的第一批租约全部过期
    call("再推进 31 秒（第一批租约到期，地址回收）", "POST", "/api/clock",
         json={"seconds": 31})
    call("用过期租约号 L0001 续租（预期拒绝：租约已过期）", "POST",
         "/api/lease/renew", json={"server": "dhcp-A", "lease_id": "L0001"})

    # 8) 新机器申请，拿回最早回收的地址（同一地址再次发放，新租约号）
    r = call("新机器 new-pc 申请地址（拿到回收地址）", "POST", "/api/lease/request",
             json={"server": "dhcp-A", "client": "new-pc"})
    new_id = r["lease"]["lease_id"]
    reissued_ip = r["lease"]["ip"]
    print(f"\n{reissued_ip} 已再次发放，新租约号 {new_id}；旧租约 L0001 仍保留为过期记录")

    # 9) 再用旧号续租 → 拒绝原因变为“地址已再次发放”
    call("旧号 L0001 再次续租（预期拒绝：地址已再次发放）", "POST",
         "/api/lease/renew", json={"server": "dhcp-A", "lease_id": "L0001"})

    # 10) 推进 10 秒后凭新租约号续租成功（到期时刻顺延）
    call("推进虚拟时钟 10 秒", "POST", "/api/clock", json={"seconds": 10})
    call(f"凭新租约号 {new_id} 续租（预期成功）", "POST", "/api/lease/renew",
         json={"server": "dhcp-A", "lease_id": new_id})

    state = requests.get(BASE + "/api/state", timeout=5).json()
    print("\n===== 最终状态 t=%s，同步=%s =====" % (state["now"], state["connected"]))
    for name, srv in state["servers"].items():
        print(f"{name} 可发地址 {srv['free_ips']}，有效租约 {srv['active_count']} 份")
    print("\n最近事件日志：")
    for log in state["logs"][:12]:
        print(f"  t={log['t']} [{log['level']}] {log['message']}")


if __name__ == "__main__":
    try:
        main()
    except requests.RequestException as exc:
        print(f"无法连接 {BASE}：{exc}\n请先启动服务（docker compose up 或 python -m app）",
              file=sys.stderr)
        sys.exit(1)
