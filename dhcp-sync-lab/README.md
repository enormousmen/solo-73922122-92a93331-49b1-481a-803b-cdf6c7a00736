# DHCP 双机同步演练（Flask）

模拟两台 DHCP 服务（`dhcp-A` / `dhcp-B`）共用一个小地址池（`10.0.0.1` ~
`10.0.0.8`，初始各持一半），在同步连通 / 断开 / 恢复三种状态下的地址发放、
续租与租约合并行为。所有时间由一个**共享虚拟时钟**驱动，租约默认 60 秒
（虚拟秒），可在页面上一键推进时钟让租约到期。

## 一、要演示的规则

| 规则 | 实现方式 |
| --- | --- |
| 两台各自记租约、共用地址池 | 每台服务独立持有 `leases` 与可发地址列表；地址按初始归属（home server）分池 |
| 连通时本机地址用完可向对端借用 | 申请时本机池空且链路连通，就从对端可发池摘一个地址，租约标记 `home_server` 为对端 |
| 断开后各自独立发放 | 断联后不再借用、不再实时同步，只能发手上的可用地址；无地址时明确拒绝 |
| 同一地址同时只有一份有效租约 | 发放即从可发池摘除；过期/释放才回收；续租前校验是否被更新的租约占用 |
| 恢复后双方都能查到断联期间未到期的租约 | 恢复时执行 `_reconcile()` 合并双方租约字典，同号取较新版本 |
| 过期租约号续租被拒 | 租约记录过期后保留，续租返回 `租约已过期`（HTTP 409） |
| 原地址已再次发放时旧号续租被拒 | 优先返回更具体的 `地址已再次发放`，并指明新租约号 |
| 页面显示可发地址与拒绝原因 | 页面展示两台可发 IP、全部租约（含过期态）与事件日志；API 返回结构化拒绝原因 |

## 二、目录结构

```
dhcp-sync-lab/
├── app/
│   ├── __init__.py        # create_app 工厂
│   ├── __main__.py        # python -m app 开发入口
│   ├── routes.py          # Flask 路由（页面 + JSON API）
│   ├── sim.py             # 核心仿真引擎（纯 Python，线程安全，可独立单测）
│   ├── templates/index.html
│   └── static/{app.js,style.css}
├── tests/                 # 15 个 unittest 用例（引擎 + HTTP 端到端）
├── examples/
│   ├── demo.py            # 端到端操作样例脚本（requests）
│   └── sample-output.txt  # 实测完整输出存档
├── wsgi.py                # gunicorn 入口
├── run.py                 # 本地开发入口
├── requirements.txt
├── Dockerfile
└── docker-compose.yml
```

## 三、用 Docker Compose 启动

```bash
cd dhcp-sync-lab
docker compose up --build -d
# 浏览器打开 http://localhost:8000
docker compose logs -f
docker compose down
```

> 容器用 gunicorn **单 worker + 多线程**运行。仿真状态保存在进程内存中，
> 多 worker 会各自持有一份状态导致不一致，因此固定单 worker；
> 引擎内部用 `RLock` 保证多线程安全。

不用 Docker 时的本地启动方式：

```bash
pip install -r requirements.txt
python run.py          # 或 python -m app，监听 0.0.0.0:8000
# 运行测试
python -m unittest discover -s tests -v
```

## 四、页面操作

顶部工具栏依次可以：

1. **申请地址**：选择服务（dhcp-A / dhcp-B）+ 填机器名，提交后显示领到的
   IP、租约号和到期时刻；被拒时红条显示拒绝原因。
2. **续租**：选择服务 + 填租约号；也可以直接点租约表行内的“续租”按钮。
3. **推进时钟**：填秒数（默认 30），让租约到期、地址回收。
4. **断开同步 / 恢复同步**：一个按钮按当前状态切换，恢复时自动合并租约。
5. **重置演练**：清空全部租约与日志，地址池恢复初始切分。

页面两张卡片分别显示每台服务的**可发地址**、有效租约数、断联代际和完整
租约表（含已过期记录，标注剩余 TTL、是否为借用地址）；底部事件日志记录
每一次发放、借用、同步、拒绝及具体原因。

## 五、JSON API 与 curl 操作样例

| 方法 & 路径 | 作用 |
| --- | --- |
| `GET  /api/state` | 两台服务的完整状态快照 |
| `POST /api/lease/request` | 申请地址，body: `{"server","client"}` |
| `POST /api/lease/renew` | 续租，body: `{"server","lease_id"}` |
| `POST /api/lease/release` | 手动释放租约（构造场景用） |
| `POST /api/link` | 断开/恢复同步，body: `{"connected": false|true}` |
| `POST /api/clock` | 推进时钟，body: `{"seconds": 30}` |
| `POST /api/reset` | 重置演练 |

成功返回 `{"ok": true, ...}`；业务拒绝返回 HTTP 409 与
`{"ok": false, "reason", "detail"}`。

```bash
# 1) dhcp-A 连发 5 个：第 5 个本机池已空，连通时自动借用 dhcp-B 的地址
for i in 0 1 2 3 4; do
  curl -s -X POST localhost:8000/api/lease/request \
    -H 'Content-Type: application/json' \
    -d "{\"server\":\"dhcp-A\",\"client\":\"a-pc-$i\"}"
done

# 2) 断开同步后，dhcp-A 无地址可发 → 409，reason=本地地址耗尽
curl -s -X POST localhost:8000/api/link -H 'Content-Type: application/json' -d '{"connected":false}'
curl -s -X POST localhost:8000/api/lease/request \
  -H 'Content-Type: application/json' -d '{"server":"dhcp-A","client":"stranger"}'

# 3) dhcp-B 用手上的地址独立发放
curl -s -X POST localhost:8000/api/lease/request \
  -H 'Content-Type: application/json' -d '{"server":"dhcp-B","client":"b-pc-1"}'

# 4) 推进 30 秒后恢复同步，断联期间的租约合并到双方
curl -s -X POST localhost:8000/api/clock -H 'Content-Type: application/json' -d '{"seconds":30}'
curl -s -X POST localhost:8000/api/link -H 'Content-Type: application/json' -d '{"connected":true}'

# 5) 旧号续租两类拒绝
curl -s -X POST localhost:8000/api/clock -H 'Content-Type: application/json' -d '{"seconds":31}'
curl -s -X POST localhost:8000/api/lease/renew \
  -H 'Content-Type: application/json' -d '{"server":"dhcp-A","lease_id":"L0001"}'
# -> 409 reason=租约已过期
curl -s -X POST localhost:8000/api/lease/request \
  -H 'Content-Type: application/json' -d '{"server":"dhcp-A","client":"new-pc"}'
curl -s -X POST localhost:8000/api/lease/renew \
  -H 'Content-Type: application/json' -d '{"server":"dhcp-A","lease_id":"L0001"}'
# -> 409 reason=地址已再次发放，detail 中给出新租约号
```

也可以直接跑 Python 样例脚本（完整剧情，输出见 `examples/sample-output.txt`）：

```bash
pip install requests
python examples/demo.py
# 服务不在本机默认端口时：
BASE_URL=http://localhost:8000 python examples/demo.py
```

## 六、实测记录（交付前核对）

环境无法安装 Docker（无 docker 二进制），因此容器链路以
**gunicorn 同款启动命令**在本地验证；引擎与 HTTP 行为由 15 个 unittest
覆盖并全部通过，端到端剧情由 `examples/demo.py` 对真实 HTTP 服务执行。

1. `python -m unittest discover -s tests` → **15/15 通过**，覆盖：
   基础发放与同址唯一有效租约、连通借用与池耗尽、借用→断联→独立发放→
   恢复合并、断联期间续租的合并、过期号拒绝、再发放后旧号拒绝、
   未知号（含断联视角）拒绝、过期地址回收到归属服务、释放、链路幂等切换、
   HTTP 状态码与重置。
2. gunicorn（`--workers 1 --threads 8 wsgi:app`）启动后 API 冒烟通过。
3. `demo.py` 实测要点（完整输出见 `examples/sample-output.txt`）：
   - `L0005` 由 dhcp-A 发放但 `home_server=dhcp-B`、IP `10.0.0.5` 从对端
     可发池摘除 —— 借用生效；
   - 断联后 dhcp-A 申请被拒：`reason=本地地址耗尽`，detail 说明无法借用；
   - 断联期间 dhcp-B 发的 `L0006/L0007` 在 dhcp-A 视角不可见；恢复同步后
     两台均可见且为 active、TTL 正确；
   - t=61 用过期号 `L0001` 续租 → 409 `租约已过期`；
   - 同地址再次发放为 `L0008` 后再用 `L0001` 续租 → 409
     `地址已再次发放`，detail 指向 `L0008`；
   - 新号 `L0008` 续租成功，到期时刻 t=121 → t=131。

## 七、模型边界与未完成事项

- **单机内存仿真，不是真正的两台机器/两个进程**：题目要求的“两台服务”在
  本演练中是同一进程内的两个服务对象 + 一个可切换的链路开关，没有实现真实
  的网络协议与跨主机复制；Docker Compose 也只编排一个容器。这样设计是为了
  让断联/恢复/时钟推进在一个页面上完全可控、可复现。
- 时钟是**共享虚拟时钟**，不接系统时间；刷新页面不会丢状态，但重启容器
  会重置（无持久化）。
- 未实现真实 DHCP 报文（DISCOVER/OFFER/REQUEST/ACK）、MAC 地址绑定、
  租约持久化存储与冲突自动重试；机器名仅作为展示用客户端标识。
- 本环境无 Docker，未实际执行 `docker compose build/up`；Dockerfile 与
  compose 文件已按 gunicorn 本地验证过的命令编写，需在有 Docker 的环境
  再跑一次确认。
