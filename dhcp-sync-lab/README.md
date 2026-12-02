# DHCP 双机同步演练（Flask）

模拟两台 DHCP 服务（`dhcp-A` / `dhcp-B`）共用一个小地址池（`10.0.0.1` ~
`10.0.0.8`，初始各持一半），在同步连通 / 断开 / 恢复三种状态下的地址发放、
续租与租约合并行为。所有时间由一个**共享虚拟时钟**驱动，租约默认 60 秒
（虚拟秒），可在页面上一键推进时钟让租约到期。

## 一、要演示的规则

| 规则 | 实现方式 |
| --- | --- |
| 两台各自记租约、共用地址池 | 每台服务独立持有 `leases`（**独立 Lease 副本**）与可发地址列表；地址按初始归属（home server）分池 |
| 连通时本机地址用完可向对端借用 | 申请时本机池空且链路连通，就从对端可发池摘一个地址，租约标记 `home_server` 为对端 |
| 断开后各自独立发放 | 断联后不再借用、不再实时同步，只能发手上的可用地址；无地址时明确拒绝 |
| 同一地址同时只有一份有效租约 | 发放即从可发池摘除；回收以**原发放方副本**的权威状态为准并做全局占用校验；过期/释放才回收；续租前校验是否被更新的租约占用 |
| 断联变更重连后才进对端表 | 同步/合并都是复制独立副本而非共享对象；断联时在原发放方续租或释放只改发放方表，`_reconcile()` 按租约号取**原发放方副本**合并，保留续租与释放结果 |
| 本机自有地址空闲即可再发 | 归属方自己发放的地址，过期/释放且无更新有效租约时立即回收到本机可发池（断联中也一样）；历史记录保留，旧号续租仍拒绝 |
| 借用地址在用时归属方不得发放 | 回收每个地址时只采信原发放方副本：发放方续租后其副本仍有效，归属方看到的旧副本即使已到期，地址也不会进入可发列表，发放边界还有兜底校验 |
| 断联中借用结局不明可延后回收 | 断联期间最新租约是借用租约（发放方≠归属方）时暂不回收；重连合并发放方结果后，空闲借用地址才归还归属方 |
| 恢复后双方都能查到断联期间未到期的租约 | 恢复时执行 `_reconcile()` 合并双方租约字典，同号以原发放方副本为准，随后统一 `_recycle_locked()` 复核并归还空闲借用地址 |
| 过期租约号续租被拒 | 租约记录过期后保留，续租返回 `租约已过期`（HTTP 409） |
| 原地址已再次发放时旧号续租被拒 | 优先返回更具体的 `地址已再次发放`，并指明新租约号 |
| 页面显示可发地址与拒绝原因 | 页面展示两台可发 IP、全部租约（含过期态）与事件日志；API 返回结构化拒绝原因；可发列表保证不含权威上仍在用的地址 |

## 二、目录结构

```
dhcp-sync-lab/
├── app/
│   ├── __init__.py        # create_app 工厂
│   ├── __main__.py        # python -m app 开发入口
│   ├── routes.py          # Flask 路由（页面 + JSON API）
│   ├── sim.py             # 核心仿真引擎（纯 Python，线程安全，可独立单测；含权威回收）
│   ├── templates/index.html
│   └── static/{app.js,style.css}   # 页面 + 两个“回收修复剧情”一键演示按钮
├── tests/                 # 27 个 unittest 用例（引擎 + HTTP 端到端 + 回收修复回归 12 个）
├── examples/
│   ├── demo.py            # 端到端操作样例脚本（requests，完整基础剧情）
│   ├── sample-output.txt  # demo.py 实测完整输出存档（修复后重跑）
│   ├── recycle_demo.py    # 回收再发 / 借用续租修复剧情（带 23 项断言的 HTTP 演示）
│   └── recycle-demo-output.txt  # recycle_demo.py 实测输出存档（23/23 PASS）
├── DELIVERY_REPORT.md     # 本次回收修复的交付说明（改动、实测结果、未完成项）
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
租约表（含已过期记录，标注剩余 TTL、是否为借用地址、是否已释放）；底部事件
日志记录每一次发放、借用、同步、回收、拒绝及具体原因。

工具栏下方新增**「回收修复剧情 · 一键演示」**面板，两个绿色按钮分别自动跑完
“剧情① 回收再发”和“剧情② 借用续租”（每一步都调用上面同一套 JSON API，
并在面板里逐条打印 ✅/❌ 校验结果，页面表格与事件日志同步变化）。也可以按
下面第六节的手动步骤在原网页上逐键操作。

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

## 六、回收错误修复与网页演示剧情

### 6.1 原 bug 与修复要点

原实现有三处共同导致“在用地址重回可发列表”：

1. 连通同步 / 恢复合并时两台服务的租约表**共享同一个 `Lease` 对象**，断联后
   在一方的续租/释放会立刻被另一方看到，破坏断联隔离；
2. 过期回收 `_purge_expired()` 逐台遍历各自的租约副本，只在**本机表**内
   检查同址更新租约。断联期间地址被回收再发（新租约只在发放方表中）后，
   对端表里的旧副本到期/被释放时仍会把该 IP 追加到归属方可发池；
3. 恢复合并按 `(version, expires_at)` 取较新副本，而手动释放不递增
   `version`、只把 `expires_at` 收窄，发放方的释放结果可能被对端尚未到期的
   旧副本“盖过”。

修复后的 `app/sim.py`：

- 每份租约在两台表中各存**独立副本**（`Lease.clone()`）；同步、续租传播、
  释放传播、合并结果全部复制，断联变更只改发放方表，重连合并后才进入对端表。
- 新增 `_recycle_locked()` 统一回收：对每个地址按租约号只采信
  **原发放方（`lease.server`）表中的权威副本**；存在权威有效租约的地址
  绝不进入可发列表，残留在列表中的 busy 地址会被剔除并记日志；发放取址时
  `_pop_issuable()` 再做一次权威占用兜底。
- 断联中最新租约是**借用租约**（发放方 ≠ 归属方）时延后回收，等重连
  `_reconcile()` 以原发放方副本为准合并（保留续租 v2/新到期时刻与释放
  标记）后，再由回收扫描把空闲借用地址归还归属方。
- 本机自有地址（最新租约由归属方自己发放）空闲即回收，断联中也能立即再发；
  `Lease` 新增 `released` 字段，快照与 API 返回中可见。

### 6.2 在原网页上演示（启动后 http://localhost:8000）

- **最简单**：打开页面，点击工具栏下方绿色按钮
  **「剧情① 回收再发…」** 或 **「剧情② 借用续租…」**，面板会逐步打印
  `✅ PASS/❌ FAIL`，两张卡片的可发地址、租约表和底部日志同步变化。
- **手动逐键演示剧情①（回收再发）**：重置 → dhcp-A 连续申请 4 次
  （`a-pc-0..3`，发空 `.1~.4`）→ 在 `L0001` 行点「释放」（`.1` 回到
  dhcp-A 可发列表）→ 点「断开同步」→ dhcp-A 为 `new-device` 申请
  （领到 `10.0.0.1 / L0005`）→ 推进时钟 `30` 秒 → 观察 dhcp-A 可发列表
  **不含 `.1`**（修复前这里会重新出现 `10.0.0.1`）→ 在 dhcp-B 卡片的
  `L0001` 行点「释放」（或续租框填 `L0001` 选 dhcp-A 续租，得到
  `地址已再次发放 … L0005`）→ 点「恢复同步」。
- **手动逐键演示剧情②（借用续租）**：重置 → dhcp-A 申请 4 次发空本机池 →
  第 5 次为 `a-borrow` 申请，得到借用地址 `10.0.0.5 / L0005`
  （行内显示 `dhcp-A（借）`）→ 断开同步 → 推进 30 秒 → 在 **dhcp-A 卡片**
  的 `L0005` 行点「续租」（v2，到期 t=90；此时 dhcp-B 卡片里的 L0005
  仍是 v1 / t=60 旧副本）→ 再推进 31 秒（t=61，dhcp-B 视角旧副本已过期）
  → 观察 **dhcp-B 可发列表仍没有 `10.0.0.5`**，dhcp-B 申请只拿到 `.6`；
  把 `.7/.8` 也发掉后再申请会得到 `本地地址耗尽` 409（不会发放在用的 `.5`）
  → 恢复同步，dhcp-B 的 L0005 变为 v2 / t=90 → 再推进 30 秒（t=91）→
  空闲的 `.5` 出现在 dhcp-B 可发列表（归还归属方）。

也可以运行带断言的 HTTP 演示脚本（输出存档 `examples/recycle-demo-output.txt`）：

```bash
pip install requests
python examples/recycle_demo.py                 # 默认 http://127.0.0.1:8000
BASE_URL=http://localhost:8000 python examples/recycle_demo.py
```

该脚本含 A（回收再发）、B（借用续租）、C（旧借用号释放触发）三段剧情、
23 项断言，任一失败以非零码退出。

## 七、实测记录（交付前核对）

本环境**没有 Docker 二进制、无 root/sudo，且 user namespace 被禁用
（`unshare -Urn` → Operation not permitted）**，无法运行 Docker 守护进程，
因此 `docker compose up` 未能在本机实际执行；作为等价验证，使用与
Dockerfile `CMD` **完全相同的 gunicorn 命令**（`--workers 1 --threads 8
--timeout 60 wsgi:app`）在 Python 3.11 虚拟环境中启动（依赖按
`requirements.txt` 钉版安装：flask 3.1.3 / gunicorn 23.0.0），并通过真实
HTTP 与 DOM 点击完成自测。Dockerfile 与 `docker-compose.yml` 已用 YAML
解析与构建上下文文件逐项核对。

1. `python -m unittest discover -s tests` → **27/27 通过**
   （原 15 个 + 新增 `tests/test_recycle_fix.py` 12 个）。新增回归覆盖：
   回收→断联→再发后推时钟/释放旧号不复活（原生地址与借用地址两种）、
   无时钟时释放旧号、自有地址断联中到期/释放立即再发、历史记录可查与
   旧号两类拒绝、断联续租/释放的表隔离与重连保留、借用续租拦截归属方
   旧副本到期、借用到期/释放断联延后与重连归还、借用先回收再被归属方
   再发后旧号释放安全、可发列表不变量与同址唯一有效租约，以及一条
   HTTP 端到端标题剧情。
2. **回归有效性反向验证**：把新增 12 个测试放到 git HEAD 的旧版
   `app/sim.py` 上运行 → **9 failures + 2 errors**（标题 HTTP 测试直接
   复现 `'10.0.0.1' unexpectedly found in ['10.0.0.1']`）；在修复后的
   引擎上 12/12 通过、全套 27/27 通过。
3. gunicorn 同款命令启动后：
   - `examples/recycle_demo.py` 对真实 HTTP 服务执行 → **23/23 断言
     PASS、0 FAIL**（输出见 `examples/recycle-demo-output.txt`）；
   - 原 `examples/demo.py` 完整剧情 → 退出码 0，3 个预期 409
     （`本地地址耗尽`、`租约已过期`、`地址已再次发放`）均出现，
     `L0008` 拿到 `10.0.0.1`、旧号 L0001 指向 L0008、L0008 续租
     t=121→t=131（输出已刷新至 `examples/sample-output.txt`）；
   - 用 jsdom 加载**真实 served 的 index.html + app.js**，模拟点击两个
     一键剧情按钮 → 剧情① 9/9、剧情② 8/8 前端校验通过，控制台
     **无 JS 错误**；`node --check app.js` 语法通过；首页与静态资源
     HTTP 200。
4. 关键修复点的实测快照（节选）：剧情① t=30 时
   `dhcp-A free=[]`、`10.0.0.1` 唯一有效租约为 `L0005`；剧情② t=61
   时 B 视图 L0005 为过期 v1/t=60，而权威有效副本是 A 的 v2/t=90，
   `dhcp-B free=['10.0.0.6','10.0.0.7','10.0.0.8']`（无 `.5`），
   B 池耗尽后申请返回 409 `本地地址耗尽`；t=91 后 `.5` 归还 B。

## 八、模型边界与未完成事项

- **Docker Compose 未在本环境实际启动**：环境无 docker/podman 二进制、
  无 sudo/root、user namespace 被禁，无法安装或运行容器守护进程；
  `docker-compose.yml` / `Dockerfile` 仅完成静态核对，容器内链路（构建、
  健康检查、端口映射）需在有 Docker 的环境执行 `docker compose up --build -d`
  做最后一次确认。应用启动命令、Python 版本与依赖版本已用 gunicorn 同款
  方式在本机等价验证。
- **未做真实浏览器截图/人工点击**：网页剧情以 jsdom 加载真实页面与脚本
  并模拟点击完成 DOM 级验证（17/17 校验、无 JS 错误），但未在 Chrome/
  Firefox 中做视觉与交互人工验收；页面为原生 JS + 简单 DOM，无构建步骤。
- **单机内存仿真，不是真正的两台机器/两个进程**：题目要求的“两台服务”在
  本演练中是同一进程内的两个服务对象 + 一个可切换的链路开关，没有实现真实
  的网络协议与跨主机复制；Docker Compose 也只编排一个容器（固定单 worker
  以保证内存状态唯一）。回收正确性由引擎在锁内以双表权威视图强制。
- 时钟是**共享虚拟时钟**，不接系统时间；刷新页面不会丢状态，但重启容器
  会重置（无持久化）。
- 未实现真实 DHCP 报文（DISCOVER/OFFER/REQUEST/ACK）、MAC 地址绑定、
  租约持久化存储与冲突自动重试；机器名仅作为展示用客户端标识。
- 断联期间若用户在**非原发放方**的卡片上对同一租约号做续租/释放，本地
  副本会变更，但恢复合并按题目要求以原发放方副本为准（该侧变更不并入）；
  页面剧情与脚本均按“在原发放方操作”的规定路径演示。
