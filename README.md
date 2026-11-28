# 支路复电 API

机柜停电后，值班员在一条支路的电流上限内逐个恢复服务器。本服务用 FastAPI
维护支路额度：先设置上限，再按插座提交启动峰值/稳态电流，随时查询各插座进度与
支路余量。

## 额度规则（实现要点）

1. **先设上限**：`PUT /branch/limit`。未设上限时上电请求返回 `409 branch_limit_not_set`。
2. **按峰值占额**：从发起上电（命令发出）那一刻起，立刻按 `peak_amps` 占用支路额度。
3. **回执超时照占**：如果 PDU 上电回执超时/连接中断，而插座仍显示断开，状态为
   `ack_timeout`，峰值额度**继续占用**——命令仍可能执行，不能假设失败。
4. **确认稳定后改计稳态**：仅当 PDU 报告插座已带电且 `stable=true`，且该插座最新
   命令就是本次命令时，才把占用从峰值降为 `steady_amps`，状态变为 `stable`。
5. **确认未执行才全额退回**：仅当 PDU 明确返回命令 `terminal=true` 且
   `executed=false`（包括轮询命令记录后得知）时，释放全部额度，状态
   `released_not_executed`。此状态不占用额度，可重新发起新的上电尝试。
6. **有额度就放行**：只要当前剩余额度够本次峰值，即使前面有插座在
   `waiting_capacity` 排队，或有插座处于 `ack_timeout` / `starting`，也立即上电。
7. **重复申请只回原进度**：插座处于 `waiting_capacity`、`starting`、`ack_timeout`
   或 `stable` 时再次提交，返回 `200` 和**原有进度**，不重复占额、不重复下发命令。
8. **额度不足时排队**：默认 `wait_for_capacity=true` 进入 `waiting_capacity`（不占额）；
   置 `false` 则立即返回 `409 insufficient_capacity`，且不留任何记录。
9. **上限不能低于已占额度**：返回 `409 limit_below_usage`，避免出现负余量。

## 状态机

| 状态 | 含义 | 占用额度 |
| --- | --- | --- |
| `waiting_capacity` | 已受理，额度不足，命令未下发 | 0 |
| `starting` | 命令已下发，等待回执或等待稳定 | `peak_amps` |
| `ack_timeout` | 回执丢失/超时，结果未定 | `peak_amps` |
| `stable` | PDU 确认带电且稳定 | `steady_amps` |
| `released_not_executed` | PDU 确认终态且未执行 | 0 |

服务内部有后台协调器按 `RECONCILE_INTERVAL_S` 轮询 PDU 插座状态与命令记录；
额度释放/降档后会自动按先来后到唤醒排队插座。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `PUT` | `/branch/limit` | 设/改支路上限，body `{"limit_amps": 20}` |
| `GET` | `/branch` | 支路汇总：已用、剩余、峰值/稳态占用、排队插座、全部插座进度 |
| `POST` | `/outlets/{outlet_id}/power-on` | 上电申请，body `{"peak_amps": 9, "steady_amps": 3, "wait_for_capacity": true}` |
| `GET` | `/outlets/{outlet_id}` | 单个插座进度 |
| `GET` | `/outlets` | 所有插座进度 |
| `GET` | `/healthz` | 健康检查 |

`POST` 状态码：`202` 新建申请；`200` 重复申请、返回原进度；`409` 未设上限 /
额度不足 / 上限低于已占额度；`404` 查询不存在的插座。

交互式文档：服务启动后访问 `http://localhost:8000/docs`。

## 用 Docker Compose 启动

```bash
docker compose up --build -d
docker compose ps
curl -s localhost:8000/healthz      # {"status":"ok"}
curl -s localhost:8001/healthz      # PDU 替身
```

- `restoration`：复电 API，`localhost:8000`
- `pdu-stub`：本地 PDU 替身，`localhost:8001`，可模拟延迟上电、回执丢失、命令被拒

演示脚本（需要先启动 Compose）：

```bash
python examples/demo.py
```

脚本依次演示：延迟上电（峰值→稳态）、回执丢失但仍占峰值、回执丢失且命令被拒后
全额退回、以及在别的插座排队/回执超时时并行放行。

手动调用示例见 [examples/API.md](examples/API.md)。

### PDU 替身用法

```bash
# 让 A1 延迟 1.5s 上电，再 0.5s 后稳定
curl -X PUT localhost:8001/pdu/outlets/A1/settings \
  -H 'content-type: application/json' \
  -d '{"mode":"ok","power_on_delay_s":1.5,"stable_delay_s":0.5}'

# 回执丢失（命令仍会执行）
curl -X PUT localhost:8001/pdu/outlets/B1/settings \
  -H 'content-type: application/json' \
  -d '{"mode":"lost_ack","ack_delay_s":30,"power_on_delay_s":2}'

# 回执丢失且命令被拒（终态未执行）
curl -X PUT localhost:8001/pdu/outlets/C1/settings \
  -H 'content-type: application/json' \
  -d '{"mode":"lost_ack_rejected"}'
```

## 测试与自测

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

测试用进程内 PDU 替身覆盖：峰值占额与稳态降档、排队与唤醒、重复申请幂等、
回执丢失/拒绝、PDU 不可达时保持峰值、并发申请不超限、外部命令干扰等。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `PDU_BASE_URL` | `http://localhost:8001` | PDU 地址 |
| `PDU_ACK_TIMEOUT_S` | `1.0` | 上电回执等待时间 |
| `PDU_HTTP_TIMEOUT_S` | `2.0` | 状态/命令查询超时 |
| `RECONCILE_INTERVAL_S` | `0.1` | 后台协调周期 |
| `ENABLE_ADMIN_RESET` | 关闭 | 开启 `POST /admin/reset`（仅供演示/测试） |

## 已知限制 / 剩余工作

- 额度与进度只存在内存中，进程重启后丢失；生产需要持久化（并考虑多副本下的
  单写者或分布式锁）。
- 当前是“单支路”模型；多支路/多机柜需要把额度键扩展为支路 ID。
- 排队没有超时/取消接口，长期排队的插座需要人工处理；可按需增加 `DELETE`。
- 未处理“上电后需人工驳接”的物理确认，只依赖 PDU 的 `stable` 信号。
- 回执超时后的判定依赖 PDU 提供命令级状态查询；若真实 PDU 不支持，需要改用
  电流采样或人工确认作为正向证据。
