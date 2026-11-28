# API 示例

以下示例假设 `docker compose up -d` 已启动，API 在 `localhost:8000`，
PDU 替身在 `localhost:8001`。

## 0. 健康检查与设置上限

```bash
curl -s localhost:8000/healthz
curl -s -X PUT localhost:8000/branch/limit \
  -H 'content-type: application/json' -d '{"limit_amps": 20}'
```

```json
{"limit_amps":20.0,"used_amps":0.0,"remaining_amps":20.0,
 "peak_reserved_amps":0.0,"steady_reserved_amps":0.0,
 "waiting_outlets":[],"outlets":[]}
```

## 1. 延迟上电：峰值占额 → 稳定后改计稳态

```bash
# 让 A1 1.5s 后才真正带电，带电 0.5s 后判定稳定
curl -s -X PUT localhost:8001/pdu/outlets/A1/settings \
  -H 'content-type: application/json' \
  -d '{"mode":"ok","power_on_delay_s":1.5,"stable_delay_s":0.5}'

curl -s -X POST localhost:8000/outlets/A1/power-on \
  -H 'content-type: application/json' \
  -d '{"peak_amps":9,"steady_amps":3}'
```

返回 `202`，`state=starting`、`reserved_amps=9`：

```json
{"outlet_id":"A1","state":"starting","attempt":1,"command_id":"…",
 "peak_amps":9.0,"steady_amps":3.0,"reserved_amps":9.0,
 "ack_received":true,"outlet_power":null,"outlet_stable":null,
 "message":"Power-on acknowledged; peak current stays reserved until the PDU reports stable output."}
```

命令发出即按 9A 占用：

```bash
curl -s localhost:8000/branch | jq '{used_amps, remaining_amps}'
# {"used_amps": 9.0, "remaining_amps": 11.0}
```

约 2 秒后：

```bash
curl -s localhost:8000/outlets/A1 | jq '{state, reserved_amps, outlet_power, outlet_stable}'
# {"state": "stable", "reserved_amps": 3.0, "outlet_power": "on", "outlet_stable": true}
```

## 2. 回执丢失：仍按峰值占用，直到稳定

```bash
curl -s -X PUT localhost:8001/pdu/outlets/B1/settings \
  -H 'content-type: application/json' \
  -d '{"mode":"lost_ack","ack_delay_s":30,"power_on_delay_s":2,"stable_delay_s":0.3}'

curl -s -X POST localhost:8000/outlets/B1/power-on \
  -H 'content-type: application/json' -d '{"peak_amps":8,"steady_amps":2}'
# 202，state=ack_timeout，reserved_amps=8

curl -s localhost:8000/branch | jq '{used_amps, remaining_amps}'
# {"used_amps": 8.0, "remaining_amps": 12.0}   # 插座仍显示断开也照占

# 插座后来稳定：
sleep 4; curl -s localhost:8000/outlets/B1 | jq '{state, reserved_amps}'
# {"state":"stable","reserved_amps":2.0}
```

## 3. 回执丢失且命令被拒：确认后全额退回

```bash
curl -s -X PUT localhost:8001/pdu/outlets/C1/settings \
  -H 'content-type: application/json' -d '{"mode":"lost_ack_rejected"}'

curl -s -X POST localhost:8000/outlets/C1/power-on \
  -H 'content-type: application/json' -d '{"peak_amps":8,"steady_amps":2}'
# 202；随后协调器读到命令 terminal=true, executed=false

curl -s localhost:8000/outlets/C1 | jq '{state, reserved_amps}'
# {"state":"released_not_executed","reserved_amps":0.0}
curl -s localhost:8000/branch | jq '{used_amps, remaining_amps}'
# {"used_amps": 0.0, "remaining_amps": 20.0}
```

## 4. 并行启动：前面排队 / 回执中超时也照常放行

```bash
# D1 长时间 starting，D2 回执丢失，D3 峰值 9A 不够排队，D4 峰值 8A 刚好够
curl -s -X PUT localhost:8001/pdu/outlets/D1/settings -H 'content-type: application/json' -d '{"stable_delay_s":10}'
curl -s -X PUT localhost:8001/pdu/outlets/D2/settings -H 'content-type: application/json' -d '{"mode":"lost_ack","ack_delay_s":30,"stable_delay_s":10}'
curl -s -X PUT localhost:8001/pdu/outlets/D3/settings -H 'content-type: application/json' -d '{"stable_delay_s":10}'
curl -s -X PUT localhost:8001/pdu/outlets/D4/settings -H 'content-type: application/json' -d '{"stable_delay_s":0}'

for o in D1 D2 D3; do
  case $o in
    D3) p=9; s=1;; *) p=6; s=2;;
  esac
  curl -s -X POST localhost:8000/outlets/$o/power-on \
    -H 'content-type: application/json' -d "{\"peak_amps\":$p,\"steady_amps\":$s}"
done

# D4 只剩 8A，但足够自身峰值，立即上电
curl -s -X POST localhost:8000/outlets/D4/power-on \
  -H 'content-type: application/json' -d '{"peak_amps":8,"steady_amps":1}'
# 202, state=starting

curl -s localhost:8000/branch | jq '{used_amps, remaining_amps, waiting_outlets}'
# {"used_amps":20.0,"remaining_amps":0.0,"waiting_outlets":["D3"]}
```

## 5. 重复申请返回原进度

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST localhost:8000/outlets/D4/power-on \
  -H 'content-type: application/json' -d '{"peak_amps":8,"steady_amps":1}'
# 200
```

返回体与第一次的进度一致（`command_id` 相同，不会重新下发命令，也不会重复占额）。

## 6. 额度不足且不排队

```bash
curl -s -X POST localhost:8000/outlets/E1/power-on \
  -H 'content-type: application/json' \
  -d '{"peak_amps":5,"steady_amps":2,"wait_for_capacity":false}'
```

```json
{"detail":"insufficient branch capacity","code":"insufficient_capacity",
 "requested_peak_amps":5.0,"remaining_amps":0.0,"limit_amps":20.0,"used_amps":20.0}
```

## 7. 状态接口报错：命令记录这一路独立退回全部额度

PDU 替身支持读取侧故障注入：`outlet_status_fail=true` 让插座状态接口直接
返回 500（`outlet_status_delay_s` 可让它慢到超时）；命令记录接口不受影响。

```bash
# 回执丢失且命令被拒，同时插座状态接口一直报错
curl -s -X PUT localhost:8001/pdu/outlets/E1/settings \
    -H 'content-type: application/json' \
    -d '{"mode":"lost_ack_rejected","ack_delay_s":30,"outlet_status_fail":true}'

curl -s -X POST localhost:8000/outlets/E1/power-on \
    -H 'content-type: application/json' -d '{"peak_amps":8,"steady_amps":2}'
# 202；状态接口 500 不影响命令记录轮询

# 再来一只只在 E1 退额后才放得下的排队插座
curl -s -X POST localhost:8000/outlets/E2/power-on \
    -H 'content-type: application/json' -d '{"peak_amps":8,"steady_amps":2}'
# state=waiting_capacity, reserved_amps=0

sleep 1
curl -s localhost:8000/outlets/E1 | jq '{state, reserved_amps, message}'
# {"state":"released_not_executed","reserved_amps":0.0, ...}
curl -s localhost:8000/branch | jq '{used_amps, remaining_amps, waiting_outlets}'
# {"used_amps":8.0,"remaining_amps":12.0,"waiting_outlets":[]}
# E2 已被立即唤醒并拿到上电指令，无须等状态接口恢复
```

要点：状态接口拿不到确证时**保留峰值**；命令记录接口按原指令号查到
`terminal=true, executed=false` 即全额退回，并立刻唤醒排队插座。

## 8. 命令接口报错：插座状态这一路独立确认稳态

反过来，`command_status_fail=true` 让命令记录接口报错；插座状态接口仍可
独立给出“本次指令上电且已稳定”的确证。

```bash
curl -s -X PUT localhost:8001/pdu/outlets/F1/settings \
    -H 'content-type: application/json' \
    -d '{"mode":"lost_ack","ack_delay_s":30,"power_on_delay_s":1,
         "stable_delay_s":0.3,"command_status_fail":true}'

curl -s -X POST localhost:8000/outlets/F1/power-on \
    -H 'content-type: application/json' -d '{"peak_amps":8,"steady_amps":2}'
# 202, state=ack_timeout, reserved_amps=8

sleep 2
curl -s localhost:8000/outlets/F1 | jq '{state, reserved_amps, outlet_power, outlet_stable}'
# {"state":"stable","reserved_amps":2.0,"outlet_power":"on","outlet_stable":true}
curl -s localhost:8000/branch | jq '{used_amps, remaining_amps}'
# {"used_amps":2.0,"remaining_amps":18.0}
```

## 9. 慢查询不堆积：每路最多一个在途请求

把某一路调慢到超过协调周期，可确认同一插座的状态查询 / 指令查询各自最多
只有一个请求在途：上一轮返回后下一轮才会再发，不会因为
`RECONCILE_INTERVAL_S` 很短而堆积重复请求。

```bash
# 状态接口每次慢 5 秒（超过 2 秒 HTTP 超时），在途状态请求数始终为 1
curl -s -X PUT localhost:8001/pdu/outlets/G1/settings \
    -H 'content-type: application/json' \
    -d '{"mode":"lost_ack","ack_delay_s":30,"outlet_status_delay_s":5}'
```
