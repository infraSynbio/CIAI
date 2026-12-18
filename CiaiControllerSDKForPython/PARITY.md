# Python 版对照与验收范围

对照仓库的 CiaiControllerSDK、CiaiControllerSDKForJava、spec 及 Spark 示例。仅做软件契约和模拟联调。

| C# / Java 能力 | Python 对应 | 依据 |
|---|---|---|
| 特性 / 注解、静态及动态位置、图标、表单 | device_* 装饰器、get_dynamic_equipment_nests | 两端 DeviceDriverBase、RegisterInfo |
| Info、Get、HeartBeat、Set、Operation、EnterAndExit、Function | DriverHost、DeviceDriverBase | spec/ciai-driver-api.openapi.yaml 与 fixture |
| 设备通信、文件交接 | ConnectionManager、FileWorkflow | [通信对照](docs/transport.md) |
| 空闲准入、执行观察、维护门、人工结果和持久化 | 驱动钩子、宿主、CallbackManager | C# ContractTests、[回调对照](docs/callback.md) |

| 配置 | 默认与处理 |
|---|---|
| server、device | 本机 HTTP 8080；deviceCallResources=1，等待 30s；详见 [配置](docs/config.md) |
| TLS、回调 | 不提交真实证书、口令；回调及持久化默认关闭；无限补发为 Python 可选扩展 |

| 连接 | 约束 |
|---|---|
| DLL / 本地 SDK | 不虚构线路；驱动自行封装设备调用，不自动重发动作 |
| TCP、串口、HTTP、进程 | 按连接配置管理资源，仅显式只读调用允许重连重试 |

| 状态 | 证据及处理 |
|---|---|
| 未初始化、资源耗尽、连接异常 | 心跳 6、6、3；非设备完成证据 |
| 已接受 / 已执行 | 异步接受不代表完成；终态单独 POST，HTTP 2xx 为确认 |
| 重启时执行结果未知 | 保留 uncertain 待核对，不假定成功，不重放动作 |

不使用真实设备。Spark 采用一个进出入口区分动作，避免旧示例的双入口与注册约束冲突。
