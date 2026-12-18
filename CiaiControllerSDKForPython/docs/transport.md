# 通信与文件交换

依据仓库内 C# 与 Java 的 Communication、ConnectionConfiguration、ConnectionManager、
FileWorkflow 以及两套 SDK 的契约测试。以下协议与默认值已核实；Python 使用异步接口，
传输失败抛异常，不把错误当作空字节或成功。七个上位接口由宿主负责，传输不新增接口。

| 来源能力 | Python 接口 | 行为 |
|---|---|---|
| CommunicationFactory | CommunicationFactory.create(device) | 构造单连接，DLL 返回 None |
| CommunicationProviderRegistry | register / validate / create | 无硬件预检，按类型注册 |
| ConnectionManager | initialize / execute / execute_connected_read / close | 默认选择、共享预算、失败回滚、无重连只读 |
| IFramedCommunication | send_and_read_exact / send_and_read_until | 返回 bytes，包含结束符，保留下一帧 |
| FileWorkflow | resolve / write_atomic / wait_for_stable_file | 限制根目录、原子替换、等待稳定 |

| YAML 位置 | 必填 | 可选与默认值 |
|---|---|---|
| device.communicationType | 单连接 TCP / HTTP / Serial / DLL | tcp.host + port、http.baseUrl 或 serial.port；DLL 不加载库 |
| device.connections.名称 | type 字符串及对应地址 | default 首条，required 和 connectOnStart 默认 true |
| 同上 serial | serialPort | 9600、8N1、utf-8、无流控，DTR/RTS 及 discardInputBeforeWrite 默认 false |
| 同上 process | executable | arguments 数组、workingDirectory、environment；shutdownTimeoutMs 5000 |
| 同上公共字段 | 无 | resourceWaitTimeoutMs 30000、maxConcurrency 1、retryCount 0、retryDelayMs 200、retryBackoff 2 |

| 连接 | 帧策略 | 超时（毫秒）和并发 |
|---|---|---|
| TCP / Serial | 原始字节，定长或单/多字节结束符，默认上限 1 MiB | 单连接 timeoutMs 5000；命名连接 connectTimeoutMs 5000、readTimeoutMs / writeTimeoutMs 10000；物理事务恒为 1 |
| HTTP / HTTPS | request 返回字节，支持 headers 和 content_type | 单连接 timeoutMs 30000，命名连接 connectTimeoutMs 5000，按资源组限流 |
| process / legacy-process / dll-process | stdin/stdout：小端 Int32 + 原始字节，最大 64 MiB，stderr 单独读取 | 同命名 TCP，单进程帧串行；位数、COM 线程模型由适配器负责 |
| 自定义 provider | 由厂商实现 | resourceGroup 不区分大小写，相同组共用相同有效预算；Modbus 物理并发 1 |

| 状态 | 证据 | 处置 |
|---|---|---|
| 初始化成功 | 所有 required 且 connectOnStart 的连接已就绪 | HTTP 仅客户端就绪，不主动探测；DLL 无传输 |
| 接收成功 | 收到完整帧或 HTTP 2xx | 不表示厂商任务完成，仍需业务核验 |
| 失败、超时、取消 | 异常或通信中断 | 丢弃不完整流会话，不自动重放；非幂等命令必须保持 retryCount: 0 |
| 状态核查 | execute_connected_read 只用已建立连接 | 不执行重连和重试，未知状态由驱动保守处理 |

厂商帧内容、真实设备状态证据、物理串口及厂商 DLL 行为未知，不能由 SDK 推断。
headers、environment 中的敏感值请使用环境变量注入；不要记录原始报文和适配器 stderr。

## 接入方式

在 YAML 中通过 `device.connections.control` 声明 TCP 地址、端口及超时。驱动通过同名连接
调用；以下只演示已有幂等查询报文的收发，返回字节包含分隔符：

```python
async def query(manager, query_bytes):
    return await manager.execute(
        "control", lambda channel: channel.send_and_read_until(query_bytes, b"\r\n", 4096),
        idempotent=True,
    )
```

普通 `execute` 在未连接时会尝试建连；与 C#/Java 不同，重放需要同时明确声明
`idempotent=True` 并配置 `retryCount`。只观察现有连接时使用
`await manager.execute_connected_read(name, action)`，不连接、不重试。默认或命名
连接也可以通过 `manager.get()` / `manager.get(name)` 直接访问，但直接访问不会经过
资源组，不能用来绕开共享总线预算。

自定义协议在加载配置前调用
`CommunicationProviderRegistry.register("vendor", factory, validator)`。validator 接收
包含 name 的连接配置字典，失败抛 ValueError；factory 接收同一结构，返回实现
`is_connected` 属性和异步 `connect()`、`disconnect()` 的对象。只在 connect 中打开
设备。动作可异步执行或由线程池运行同步调用；有 STA 等线程亲和要求时使用独立适配器。

HTTP 的 `request(method, endpoint, body, headers, content_type)` 返回字节，非 2xx
抛出含状态码的异常；`request_raw` 和 `post_raw` 返回 status、headers、body，包括错误响应。
`get`、`post`、`put`、`patch`、`delete` 返回 UTF-8 文本。默认不跟随重定向。
