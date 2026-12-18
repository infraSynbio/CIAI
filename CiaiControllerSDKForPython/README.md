# CIAI Controller SDK for Python

独立的原生 Python 实现，不依赖 Java 或 .NET。要求 Python 3.10+。示例只生成模拟数据，不装载厂商 DLL，不操作真实设备。驱动开发对照见 [PARITY](PARITY.md)。

## 快速运行

在解压的源码目录运行（Windows PowerShell；Linux/macOS 使用 python3 和 .venv/bin/python）：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python -m pip install .
.\.venv\Scripts\python -m ciai_controller_sdk.samples.delivery_demo
.\.venv\Scripts\python -m ciai_controller_sdk.samples.spark --validate
.\.venv\Scripts\python -m ciai_controller_sdk.samples.spark
```

也可以直接使用 `python -m pip install ciai_controller_sdk-0.1.0-py3-none-any.whl`。安装时需要能获取依赖。没有预装证书或服务。示例：

- `delivery_demo`：自动启动本地接收端，提交两次同一指令，第一次回调故意返回 503，第二次 204，核对执行一次、回调两次后退出。临时目录仅供演示。
- `spark` 或 `ciai-spark`：HTTP 127.0.0.1:8080；Ctrl+C 停止。可传 `--config application.yml`、`--export-info Info.json`（新文件）、`--validate`（不连接设备）。
- `temperature`：同样用 python -m 启动，端口 8081；功能 read，参数 `{"sampleName":"demo"}`。用最小示例看同步方法和 dataclass 参数转换。
- HTTPS：设置 CIAI_SERVER_P12 和 CIAI_SERVER_PASSWORD，Spark 用 `--config ciai_controller_sdk/samples/https.yml`。双向认证见 [配置文档](docs/config.md)。

## 调用模拟服务

在另一个 PowerShell 窗口运行：

```powershell
$baseUrl = 'http://127.0.0.1:8080'
Invoke-RestMethod "$baseUrl/HeartBeat"
(Invoke-RestMethod "$baseUrl/Info").data.advancedInfo
Invoke-RestMethod "$baseUrl/Get"
Invoke-RestMethod "$baseUrl/Set" -Method Post -ContentType application/json -Body '[{"setName":"target_temperature","setValue":"26"}]'
Invoke-RestMethod "$baseUrl/Operation" -Method Post -ContentType application/json -Body '{"operationName":"self_check"}'
Invoke-RestMethod "$baseUrl/EnterAndExit" -Method Post -ContentType application/json -Body '{"enterOrExitName":"gate","enterOrExitValue":{"action":"enter"}}'
Invoke-RestMethod "$baseUrl/Function" -Method Post -ContentType application/json -Body '{"functionName":"absorbance","instructionId":"job-001","nestId":"1","functionParam":{"plateType":"96"}}'
```

同一 gate 通过 action=enter / exit 区分动作。操作另有 plate_in、plate_out、reset；功能另有 fluorescence、shaking。URL 大小写敏感。HTTP 200 仍需判断 code 和 data。Function accepted 仅代表进入队列，结果由回调传送；默认样例未启用回调。

## 可靠回调

把 [durable.yml](ciai_controller_sdk/samples/durable.yml) 复制至有写权限的独立目录，设定唯一稳定的 deviceId 和固定的回调地址（或设置 CIAI_CALLBACK_URL），用 `python -m ciai_controller_sdk.samples.spark --config 路径/durable.yml` 启动。相对目录以 YAML 为准，重启使用同一份配置。请勿把队列放在临时目录、随安装更新被替换的目录或多个实例共享的目录。

- 与 C# 默认一致，普通模式只在进程内限量去重；回调、持久化和无限补发均需显式开启。生产配置请同时设置 callback.enabled、callback.durable.enabled 和 callback.durable.retryUntilAcknowledged 为 true。
- 普通驱动每次新任务必须用新的 instructionId，重发相同任务沿用原 ID。持久化模式先落盘再受理。设备返回 finish / error 后持久化结果，异步发送原始 Finish，非 2xx 或超时按指数退避重试，直到 HTTP 2xx。接收端应在保存成功后再应答，并按 instructionId 去重。warn 只是一次性中途通知。不要把无限补发用于设备命令。
- 进程退出期间不发送，重启后补发 pending；没有明确结果的 running 在重启后标记为 uncertain，必须人工核对。不会自动重跑设备，也不会推断成功。异常断电、介质故障或人为删除记录不能保证恢复。已确认记录占用去重容量；满时 503 拒收新任务，需提前规划容量并受控归档。
- 宿主内可用 `host.callbacks.snapshot()` 查看投递状态，有限重试模式下可 `await host.callbacks.retry_failed(key)`。存储格式独立，不与其他 SDK 混用。[详细语义](docs/callback.md)

## 开发自己的驱动

继承 DeviceDriverBase，添加 @device_driver 和方法装饰器；入口调用 `run_driver(MyDriver, "application.yml")`。默认构造函数接收 DeviceConfiguration。先用 `validate_config(path)` 检查，随后用 `async with DriverHost(MyDriver, path) as host` 嵌入已有事件循环。直接传字典只用于已验证的配置。没有鉴权的 HTTP 示例只绑定本机。

- 同步方法在线程中执行，异步方法在事件循环运行；共享设备状态要自行同步。Function 返回 Finish 或 Result，Set 的 false 表示失败；用 data.require_param(类型) 读取强类型参数。Get 是字符串值；位置可用 @device_nest 或 get_dynamic_equipment_nests。注册声明、设备与功能图标可参照 [Spark 源码](ciai_controller_sdk/samples/spark.py)。
- 默认按 functional_resources 并行，业务与底层连接独立限流。对 DLL 使用 execute_device_call；命名连接用 execute_connection_call，只有幂等调用才应允许重试。厂商线程亲和、上电及真实状态判断由驱动负责。[通信与文件交接](docs/transport.md)
- 通过 report_progress、event_handlers、on_function_execution_observed 观察进度；驱动在可停止的边界调用 current_execution.check_cancelled()，由 cancel_instruction(id) 请求协作取消。它不是硬件急停。try_enter_maintenance 会先拒绝新请求再检查空闲，成功后应关闭宿主。
- 必须等空闲才能接收且上位确实复用 ID 时，才设 requires_idle_function_admission=True 并实现 can_accept_function。此模式允许后续相同指令号作为新执行，按 executionId 区分，不能用于依赖原指令号去重的流程。人工确认后可调用 report_reviewed_function_result；不会添加对外控制端点。
- [OpenAPI](ciai_controller_sdk/spec/ciai-driver-api.openapi.yaml) 与仓库共享定义对照；[Python 配置 Schema](ciai_controller_sdk/spec/application.schema.json) 增补无限重试字段。

## 开发验证

```powershell
python -m pip install -e ".[test]"
python -m pytest -q
python -m build
```

测试使用本地回环、临时证书、串口回环和模拟进程，不需要真实仪器。示例类和驱动的 SDK 契约验证不代表通过实机验收。
