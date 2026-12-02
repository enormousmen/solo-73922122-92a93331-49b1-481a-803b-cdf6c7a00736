# 交付报告：DHCP 双机同步演练 · 回收错误修复

日期：2026-12-02 · 分支：`main`（工作区改动，未提交）

## 一、任务要求与缺陷复现

题目描述的故障：回收一个 DHCP 地址后断开同步，再把它发给新设备；此时推进时钟
或释放旧租约，**仍在使用的地址会重新出现在可发列表**。要求修复并保证：

1. 同一地址只有一份有效租约，可发列表只显示实际可发地址；
2. 本机自有地址空闲即可再发，历史租约可查，旧号续租仍拒绝；
3. 断联时在原发放方续租/释放，变更重连后才进入对端租约表，合并保留发放方结果；
4. 借用地址仍在使用时，归属方即使看到旧副本到期也不能发放；断联中无法确认
   借用结局时可等重连再回收；重连后空闲借用地址归还归属方；
5. 用 Docker Compose 启动，在原网页演示“回收再发”和“借用续租”；交付前核对自测。

修复前用独立复现脚本（`/tmp/dhcp-work/repro.py`，未放进仓库）对基线引擎
跑三条剧情，稳定复现：

- 剧情①：A 发空 4 个本机地址 → 释放 `L0001`（`10.0.0.1` 回收）→ 断联 →
  A 把 `.1` 发给新设备 `L0005` → 推进 30 秒后
  `dhcp-A free = ['10.0.0.1']`，而 `L0005` 仍有效 —— **在用地址复活**；
- 同时发现断联中 A 续租 `L0005`（借用 `.5`）后，因两台表共享同一
  `Lease` 对象，B 的视图立即变成 v2/t=90，**断联隔离被破坏**；
- 剧情 C 类场景（借用地址连通期回收 → 断联后归属方 B 再发为 `L0009` →
  释放旧借用号 `L0005`）在旧引擎下会把 `.5` 非法放回 B 可发池。

## 二、根因

`app/sim.py` 旧实现有三处叠加问题：

1. **对象共享**：连通同步（`request_lease`/`renew_lease`/`release_lease`）与
   `_reconcile()` 都把同一个 `Lease` 实例塞进两台服务的 `leases` 字典，
   断联后一方的修改直接被另一方看到/改动。
2. **回收只看本机副本**：`_purge_expired()` 遍历每台服务各自的租约副本，
   冲突检查也只扫本机表。断联期间新租约只存在于发放方表，对端表里的旧副本
   一旦过期/释放，就会把同一 IP 追加到归属方 `free_ips`——即使发放方已有
   更新的有效租约。
3. **合并顺序无“发放方权威”概念**：`_reconcile()` 对同号取
   `(version, expires_at)` 较大者；手动释放不递增 `version` 且把
   `expires_at` 收窄到当前时刻，发放方的释放结果可能被对端未到期旧副本盖过。

## 三、改动清单

| 文件 | 改动 |
| --- | --- |
| `app/sim.py` | 核心修复（重写回收/合并/副本模型，公共 API 与 JSON 结构保持兼容；`Lease` 新增 `released` 字段；保留 `_purge_expired` 兼容别名） |
| `tests/test_recycle_fix.py` | 新增 12 个回归测试（11 个引擎/HTTP 场景 + 1 个 HTTP 剧情），全部对应题目条款 |
| `app/templates/index.html` | 工具栏下新增“回收修复剧情 · 一键演示”面板与两个剧情按钮 |
| `app/static/app.js` | 新增两个剧情的前端编排（复用现有 JSON API，逐步刷新 + ✅/❌ 断言输出） |
| `app/static/style.css` | 剧情面板与 PASS/FAIL 行样式 |
| `examples/recycle_demo.py` | 新增带 23 项断言的 HTTP 端到端演示（剧情 A/B/C） |
| `examples/recycle-demo-output.txt` | 新增：对最终代码实测的 23/23 PASS 输出存档 |
| `examples/sample-output.txt` | 用修复后的服务重跑 `examples/demo.py`，刷新实测存档（新增 `released` 字段、新回收日志） |
| `README.md` | 更新规则表、目录结构、页面说明；新增“六、回收错误修复与网页演示剧情”；实测记录更新为 27 测试/23 HTTP 断言/jsdom 点击；未完成项如实更新 |
| `DELIVERY_REPORT.md` | 本报告 |

`app/routes.py`、`Dockerfile`、`docker-compose.yml`、`requirements.txt`
未改动（API 形状与容器启动方式不变）。

### 修复设计（`app/sim.py`）

- **独立副本**：`Lease.clone()`（`dataclasses.replace`）；发放时发放方表持有
  权威对象、对端存克隆；续租/释放后连通时把新状态克隆传播；`_reconcile()`
  合并后两边各存一份内容相同、对象独立的副本。
- **权威视图** `_authoritative_copies(ip)`：每个租约号只取
  `lease.server`（原发放方）表中的副本。断联期间发放方的续租/释放是权威
  状态，对端旧副本不再参与回收与冲突判断。
- **统一回收** `_recycle_locked()`（时钟推进、手动释放、恢复合并后调用）：
  1. 该 IP 存在权威有效租约 → 不在任何可发列表（若残留则剔除并记 warn 日志）；
  2. 无有效租约时取最新租约；
  3. 断联中最新租约是借用租约（`server != home_server`）→ 延后，等重连；
  4. 否则（本机自有地址空闲，或连通状态下借用结束）把 IP 追加到归属方
     `free_ips` 并记录回收/归还日志。
- **发放兜底** `_pop_issuable()`：从可发池取址时跳过并剔除任何权威上仍被
  有效租约占用的 IP，保证“列表只显示实际可发地址”在发放边界也成立。
- **合并保留发放方结果**：`_reconcile()` 对双方都有的租约号选择
  `lease.server` 所在表的副本（续租 v2/新到期、释放标记都保留）；仅一方
  有的租约号直接并入；合并后立即 `_recycle_locked()` 复核，归还空闲借用地址。
- **续租冲突检测全局化**：`renew_lease()` 的“地址已再次发放”冲突改在权威
  副本集合上判定，跨断联的再发放也能给出具体新租约号；检查顺序与拒绝文案
  （先 `地址已再次发放` 后 `租约已过期`、409 与 reason）保持不变。

## 四、自测结果（均在本环境实际执行）

环境：Python 3.11.2（与 `python:3.11-slim` 同小版本），在 `/tmp/dhcp-venv`
按 `requirements.txt` 钉版安装 flask 3.1.3 / gunicorn 23.0.0 / requests。

1. **单元/接口测试**：`python -m unittest discover -s tests`
   → **Ran 27 tests … OK**（原 15 个全部保持通过 + 新增 12 个全部通过）。
2. **回归测试反向验证**：把 `tests/test_recycle_fix.py` 放到 git HEAD 旧版
   `app/sim.py` 的隔离副本 `/tmp/dhcp-old` 上运行 →
   **9 failures + 2 errors**，标题 HTTP 测试直接复现
   `'10.0.0.1' unexpectedly found in ['10.0.0.1']`；同一套件在修复后 12/12
   通过 —— 证明新测试能抓住该 bug。
3. **同款容器启动命令**：
   `gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 --timeout 60 wsgi:app`
   （与 Dockerfile `CMD` 一致）启动成功，`GET /api/state` 200；最终代码
   另在 127.0.0.1:8001 起了一份复核。
4. **HTTP 剧情脚本**：`examples/recycle_demo.py` 对真实 gunicorn 执行
   → **23/23 PASS，0 FAIL，退出码 0**（存档 `examples/recycle-demo-output.txt`）。
   关键实测：t=30 时 `.1` 唯一有效租约 `L0005`、A 可发为空；t=61 时 B 视图
   `L0005` 为过期 v1/t=60 而权威副本为 A 的 v2/t=90，B 可发为
   `[.6,.7,.8]` 不含 `.5`，B 池耗尽申请返回 409 `本地地址耗尽`；重连后 B
   看到 v2/t=90；t=91 后 `.5` 归还 B。
5. **原剧情回归**：`examples/demo.py` 重跑退出码 0，16 次 HTTP 200、
   3 个预期 HTTP 409（`本地地址耗尽` / `租约已过期` / `地址已再次发放`
   且 detail 指向 `L0008`），`L0008` 续租 t=121→t=131；存档已刷新。
6. **网页 DOM 点击验证**：用 jsdom 加载真实 served 的 `index.html` 与
   `app/static/app.js`（Node 22），模拟点击两个一键剧情按钮：
   剧情① 9/9、剧情② 8/8 校验通过，**无 JS 错误**；`node --check app.js`
   通过；`/`、`/static/app.js`、`/static/style.css` 均 HTTP 200。
7. **静态核对**：`python -m compileall app tests examples` 通过；
   `docker-compose.yml` YAML 解析通过，服务名/镜像/端口/构建上下文正确；
   Dockerfile 的 `COPY requirements.txt/app/wsgi.py` 与健康检查引用文件
   均存在；`.dockerignore` 正确排除 `tests/`、`examples/`、`*.md`。

## 五、网页演示方式（交付后在有 Docker 的环境）

```bash
cd dhcp-sync-lab
docker compose up --build -d
# 浏览器打开 http://localhost:8000
# 方式 A：点工具栏下方绿色按钮「剧情① 回收再发」「剧情② 借用续租」，
#         剧情输出面板逐条显示 PASS/FAIL，卡片/日志同步变化；
# 方式 B：按 README 第六节的手动步骤逐键操作；
# 方式 C：python examples/recycle_demo.py（或 BASE_URL=http://localhost:8000 ...）
docker compose down
```

## 六、未完成项与限制

- **本机无法实际运行 Docker Compose**：环境中没有 `docker`/`podman` 二进制，
  当前用户 uid=1000 且无 `sudo`，`unshare -Urn` 被禁止（user namespace
  不可用），也无法安装/启动容器守护进程；后台启动的验证用 gunicorn 进程受
  任务超时管理已停止。容器链路仅做了文件/配置静态核对，并用 Dockerfile
  同款 gunicorn 命令 + 同版本 Python/依赖做了等价实测；**`docker compose
  up --build` 仍需在有 Docker 的环境最终确认一次**（预期无需改动即可运行）。
- 网页未做真实浏览器（Chrome/Firefox）人工视觉验收；以 jsdom + 真实页面
  资源的点击级 DOM 测试替代（17/17 断言、无 JS 错误）。
- 仿真仍是单进程内双服务对象 + 逻辑链路开关，非两台真实主机；无真实 DHCP
  报文/MAC 绑定/持久化。
- 断联中若在**非原发放方**卡片对同一租约号操作，本地副本会变更，但重连合并
  按题目“保留发放方结果”的规则以原发放方副本为准；规定演示路径均为在原
  发放方（A 的 L0005、A 的 L0001/L0005）操作。
- 未执行 git commit（用户未要求）；改动均在工作区，`git status` 中
  `dhcp-sync-lab/` 为未跟踪目录（与交付前快照一致的归档形态）。
