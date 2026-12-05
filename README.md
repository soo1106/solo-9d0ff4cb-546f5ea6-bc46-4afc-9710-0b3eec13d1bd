# ACME DNS-01 双权威 DNS 编排

同一校验域名可以同时挂着多笔证书订单；每笔订单的 DNS-01 TXT 值必须一直保留，
直到所有用到它的订单都结束。本仓库实现这套编排，并提供三台独立的权威 DNS
节点（FastAPI 控制面 + dnslib 数据面），用 Docker Compose 一键起服务；其中
ns1、ns2 在役服务，ns3 作为空闲备机，可通过编排器 API 预同步并替换 ns2。

## 结构

```
app/dns_node.py    一台权威 DNS 节点：dnslib UDP/TCP 服务 + POST /zone 控制面
app/planner.py     编排器：订单、发布、就绪探测、重试、合并发布、权威节点替换
scripts/demo.py    通过 HTTP API 演示：节点不同步、节点下发失败、迟到旧更新、合并发布
scripts/demo_replace.py  通过 HTTP API 演示：备机预同步、提交换机、拒绝/恢复/重试
tests/             端到端测试（真实 DNS socket + 真实 HTTP）
```

### 编排器 API（默认 `http://127.0.0.1:8000`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/orders` | `{order_id, name, txt_value}` 登记订单；相同订单重复登记幂等返回 200 |
| GET | `/orders?status=open` | 列出订单 |
| GET | `/orders/{id}` | 单笔订单 |
| GET | `/orders/{id}/readiness` | 查**当前在役节点**的实际 TXT；都含该值才 `ready=true`，否则 `missing_nodes` 指明是哪台 |
| POST | `/orders/{id}/close` | 结束订单；只撤下其他未结束订单用不到的值 |
| POST | `/retry` | 按**当前未结束订单**重新下发到在役节点；预同步期间同时刷新备机，绝不回放旧快照 |
| POST | `/publish` | 立即下发当前待同步的域名 |
| POST | `/mode` | `{mode: immediate|coalesced, coalesce_ms}` 逐次发布 / 短暂合并连续变更 |
| GET | `/state` | 订单、期望值、每台节点（含 `active`/`role`）与发布事件、换机进度 |
| POST | `/replace/presync` | `{spare_node: ns3, replace_node: ns2}` 对空闲备机预同步 TXT；在役两台不变 |
| POST | `/replace/sync` | 重推一次备机并重新核对（备机恢复后可用） |
| GET | `/replace/status` | 换机阶段、在役节点、备机实查结果与不一致明细 |
| POST | `/replace/commit` | 提交换机；备机实际 DNS 应答必须与未结束订单所需 TXT 集合一致，否则 409 并保留原组合 |
| POST | `/replace/abort` | 取消预同步，备机回到空闲 |

### 节点 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/zone` | `{name, values, ttl, generation}` 用完整值集替换该名记录 |
| GET | `/zone` | 当前 zone 快照 |
| GET | `/health` | 健康信息 |
| POST | `/admin/fail?after=N` | 演示/测试钩子：接受 N 次后开始返回 503（`-1` 关闭） |
| POST | `/admin/delay?ms=N` | 演示/测试钩子：把后续下发延迟 N 毫秒应用（`0` 关闭） |

DNS 数据面在容器内是 53/udp 和 53/tcp；宿主机映射为 ns1 `5301`、ns2 `5302`、
ns3 `5303`。控制面分别是 `8053`、`8054`、`8055`。

## 关键语义

- **共享校验域名的值不提前删除**：每次发布的值 = 所有 `open` 订单在该名下的
  值的并集。结束订单后重算并集，只撤下没有其他 open 订单引用的值。
- **就绪以 DNS 实际结果为准**：`/readiness` 直接向**当前在役节点**发 TXT 查询（UDP，
  被截断则走 TCP），只有所有在役节点都查到该订单的 TXT 值才报可校验；否则列出
  `missing_nodes` 与原因（无记录 / 只有别的值 / 不可达）。
- **迟到旧更新不能覆盖新记录**：每次发布携带单调递增的 `generation`；节点按
  **同名** 记录比较，较旧的 generation 返回 `stale` 并丢弃。不同名的更新互不影响。
  节点还支持延迟应用，用来复现"旧更新迟到"。
- **单台失败不影响另一台**：下发逐台进行并各自记录确认状态。一台 503 时另一台
  已生效的记录照常可查，`/readiness` 会准确指出失败的那台。`/retry` 按当前
  open 订单重新下发（含刚结束订单的撤下动作），不会复活已撤下的值。
- **逐次 / 合并发布**：`immediate` 每次变更立即下发；`coalesced` 在
  `coalesce_ms` 窗口内合并连续变更（防抖，窗口内再有变更会重置计时），
  窗口结束一次性下发。
- **换机先预同步、后按实际应答提交**：`/replace/presync` 只向空闲备机推送
  当前 open 订单的 TXT 并集；在役两台照常登记、结束、查验。预同步期间新增/
  结束的订单会自动镜像到备机。`/replace/commit` 先重推再**逐名向备机发真实
  TXT 查询**，实际应答必须与当时未结束订单所需的值集完全一致才切换；否则
  返回 409、给出 `mismatches` 与原因，在役组合保持不变。备机每条预同步推送
  都带单调递增的 generation，延迟到达的旧更新会被备机丢弃，因此不会把已撤下
  的值带回。
- **换机后原组合退役**：提交成功后 `active_nodes` 变为 `ns1+ns3`（或指定组合），
  `/readiness`、发布与 `/retry` 只针对新的在役两台；原 ns2 停掉也不影响查验、
  下发和重试。

## 运行

### Docker Compose

```bash
docker compose up --build -d
# 编排器 http://127.0.0.1:8000/docs ，ns1 8053，ns2 8054，ns3（备机）8055
python scripts/demo.py            # 基线演示，默认指向 8000/8053/8054
python scripts/demo_replace.py --ns2 http://127.0.0.1:8054 --ns3 http://127.0.0.1:8055
```

在 `/docs` 里依次调用：`POST /replace/presync`（body
`{"spare_node":"ns3","replace_node":"ns2"}`）→ 查看 `GET /replace/status`
→ `POST /replace/commit`（409 时先修复备机，再 `POST /retry` 或
`POST /replace/sync` 后重试）。换机成功后可用
`docker compose stop ns2` 验证新组合独立工作。

### 不用 Docker（本机 Python）

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m app.dns_node --node ns1 --dns-port 5301 --api-port 8053 &
python -m app.dns_node --node ns2 --dns-port 5302 --api-port 8054 &
python -m app.dns_node --node ns3 --dns-port 5303 --api-port 8055 &
NODE1_API=http://127.0.0.1:8053 NODE1_DNS=127.0.0.1:5301 \
NODE2_API=http://127.0.0.1:8054 NODE2_DNS=127.0.0.1:5302 \
NODE3_API=http://127.0.0.1:8055 NODE3_DNS=127.0.0.1:5303 \
python -m app.planner &
python scripts/demo.py
python scripts/demo_replace.py --ns2 http://127.0.0.1:8054 --ns3 http://127.0.0.1:8055
```

### 测试

```bash
pip install -r requirements.txt pytest
pytest -q
```

## 演示脚本覆盖

`scripts/demo.py` 依次演示并自检：

1. 同一 `_acme-challenge.demo.example.com` 下两笔订单，两台节点都能查到各自值。
2. 让 ns2 延迟应用：`/readiness` 报不可校验且只列 ns2，同时显示 ns1 已生效。
3. 结束其中一笔：另一笔的值仍在两台节点上，仍可校验。
4. ns2 拒绝下发：ns1 继续服务，`/readiness` 指出 ns2；恢复后 `/retry` 使两台收敛。
5. 直接向节点发送旧 generation：返回 `stale`，新记录保持不变。
6. 切到 `coalesced` 模式登记新订单：窗口结束一次下发，两台节点都可查。

`scripts/demo_replace.py` 依次演示并自检：

1. 登记两笔订单，原 `ns1+ns2` 可校验。
2. 对空备机 ns3 预同步：备机拿到两值，在役组合仍是 `ns1+ns2`。
3. 预同步期间新增一笔、结束一笔：备机自动镜像，新增订单在役两台可校验。
4. 让 ns3 拒绝下发并新增订单：提交换机返回 409、列出不一致、原组合保留。
5. 恢复 ns3 后 `/retry`，再提交：`active_nodes` 变为 `ns1+ns3`。
6. 新组合继续登记/查验；ns3 失败时 readiness 指出 ns3，恢复后重试收敛。
   （实际停掉 ns2 的行为由 `tests/test_replacement.py` 覆盖。）

## 已知限制

- 节点的 zone 是内存态，进程重启即清空；没有持久化或真正的 zone transfer。
  换机依赖备机为**空**且只由编排器写入；若备机带着旧数据加入，提交前的实查会
  拒绝直到它收敛。
- 换机状态与在役组合只存在编排器内存里；编排器重启后回到配置的初始两台。
- 编排器与节点的控制面没有鉴权（用于本地演示）。
- `/admin/fail` 与 `/admin/delay` 是演示钩子，会改变节点行为，生产部署应移除。
- 没有实现 TXT 值的逐字符 ACME 校验（如 digest 大小写），只做原值比对。
- 合并发布的定时器是进程内的；进程崩溃会丢失未下发的合并批次。
- 未做多编排器实例的分布式协调（单实例假设）。
- 换机一次只处理一组「空闲备机 → 在役节点」；完成后要再换需重新配置空闲节点。
