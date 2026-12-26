# teleop V1 验收脚本

隔离实例（8100）+ 模拟车端 + 操作者 WS 的全链路验收。**不是**实车验证。

## 前置

- 测试库 `greenhouse_nightly_test`、Redis DB15、`MQTT_BROKER_PORT=1`（不可达守卫）
- 隔离实例：`uvicorn main:app --port 8100`（见 `run_iso.sh` 的 DSN 派生方式）

## 顺序

```bash
# 1) 准备夹具设备（幂等；设备必须带 config.teleop_token_sha256 才能过 device-ws 鉴权）
./run_iso.sh seed_robot.py

# 2) 造操作者会话（绕过登录，直接写 Redis；两个 token 用于单控制权互斥验证）
OP1=91bcf013-eb28-437d-87da-978870738815   # 任一 ADMIN 用户 id
OP2=6c82c56e-2a2d-4e6b-b36b-c4dce21804da
redis-cli -n 15 set auth:token:e2e-op-token  "$OP1" ex 7200
redis-cli -n 15 set auth:token:e2e-op-token2 "$OP2" ex 7200

# 3) 正向：hello → lease → motion×3 → 停车确认 → 释放
/tmp/run_iso.sh e2e_teleop.py        # 期望 11/11 PASS

# 4) 负向：单控制权、ticket 一次性、断链撤权、status 不再假 LIVE
/tmp/run_iso.sh e2e_teleop_neg.py    # 期望 8/8 PASS
```

## 判定口径

不看 HTTP 200，也不看 WS 连通：必须同时满足

- 云端收到 `command_ack` 的 `SERIAL_WRITTEN`
- 模拟车 `stats.nonzero_output > 0`（假底盘真的被写入）
- 停车收到 `STOP_CONFIRMED`，`stats.stop_confirmed >= 1`

## 已知边界

- 模拟车不是安全认证工具，只证明云端链路；实车按试验卡另行验证
- `e2e_*.py` 里 8100 端口、`/opt/greenhouse-nightly/teleop-v1` 路径为硬编码，换环境需改
