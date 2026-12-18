# Function 完成回调

## 对齐依据

| 来源（已确认） | Python 入口 | 语义 |
| --- | --- | --- |
| Java / C# HttpCallback | CallbackManager.complete | 发送原始 Finish JSON，不套 Result |
| C# RequestHandler | reserve / release_unstarted | 持久化模式先预留再接受，仅队列未接收时释放 |
| C# RequestHandler | notify | warn 为非终态，单次发送，不进持久化队列 |
| C# DurableCallbackQueue | reviewed / retry_failed | 人工结果独立投递；仅重试有明确结果的回调 |

| 配置路径 | 类型 | 默认值 / 约束 |
| --- | --- | --- |
| callback.enabled / url / timeoutMs | bool / str / int | false；开启需 HTTP(S) URL；30000 ms |
| callback.durable.enabled / directory | bool / str | false；相对配置文件的 ./callback-outbox；开启需启用回调和稳定的 device.deviceId |
| callback.durable.maxRecords / maxAttempts | int | 10000 / 10；已发送记录仍占容量 |
| callback.durable.retryDelayMs / maxRetryDelayMs | int | 1000 / 300000；指数回退 |
| callback.durable.retryUntilAcknowledged | bool | false；Python 扩展，开启时不设次数上限，所有非 2xx 都重试 |

| 通信 | 数据 / 确认 | 重试与并发 |
| --- | --- | --- |
| 单目标 HTTP(S) POST | UTF-8 JSON；HTTP 2xx 即确认，不检查响应体 | 单个持久化投递任务；默认仅网络异常、408、429、5xx 重试；不跟随重定向 |

| 状态 | 证据与恢复 |
| --- | --- |
| running / uncertain | 已预留但无终态；重启转 uncertain，必须人工核对，绝不自动重跑 |
| pending / failed | 已有 finish 或 error，等待发送或已失败；仅 failed 可用 retry_failed(key) 手动重试 |
| sent / superseded | 对方已确认，或原结果已由人工核对通知替代；不再投递 |

持久化仅提供至少一次投递语义。接收方可能在已处理但应答丢失时收到重复结果，
应按 instructionId（允许复用指令号时用 executionId）和结果类型幂等处理。
使用专属本地目录，限制访问权限，避免在 URL 中加入密钥。不得在运行中编辑文件。
切换设备、目标或语言实现时请使用新目录，并先核对旧队列；不承诺跨实现共享存储。
容量满或存储故障时暂停接收，离线归档前须保证今后不会重用已归档的 ID。

## 接入与排查

宿主创建 `CallbackManager(config["callback"], device_id)` 并等待 `start()`。
普通驱动由宿主统一管理回调；不要在 Function 中重复 POST 或另起一个队列。
未开启持久化时，非空指令号仅在本进程内去重；仅已完成记录按容量淘汰。
持久化模式每次写入均使用本地临时文件、刷盘和原子替换；慢盘可能增加请求延迟。

要在重启后继续发送未确认的结果，可按以下方式配置：

```yaml
callback:
  enabled: true
  url: http://127.0.0.1:9080/finish
  timeoutMs: 5000
  durable:
    enabled: true
    directory: ./callback-outbox
    retryDelayMs: 1000
    maxRetryDelayMs: 300000
    retryUntilAcknowledged: true
```

`manager.snapshot()` 返回记录元数据，不包含结果正文。检查 `state`、`attempts`、
`lastError` 和 `nextAttempt`（Unix 秒）。`retry_failed` 使用 `deliveryId`，
为空时使用 `instructionId`。已进入 failed 的历史结果须显式重试；更改自动重试
配置不会擅自重发这些记录。存储损坏或归属不匹配时应保留原目录并核对配置；
写入失败期间结果暂存在内存，此时若进程退出，未能落盘的结果需人工核对。
