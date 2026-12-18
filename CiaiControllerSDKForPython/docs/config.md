# 配置预检与 HTTPS

最少配置为 `device: {communicationType: DLL}`，适用于无需 SDK 连接对象的模拟驱动。省略 `server` 时仅监听 `http://localhost:8080`；回调默认关闭。生产环境设置唯一稳定的 `device.deviceId`，并由驱动确认厂商配置和设备运行模式。普通连接和适配器见 [通信](transport.md)，持久化与重试见 [回调](callback.md)。

```python
from ciai_controller_sdk.config import load_config, validate_config

report = validate_config("application.yml")
for warning in report.warnings:
    print(warning)
report.throw_if_invalid()
device = load_config("application.yml")["device"]
simulated = device.get_extra_setting("simulated", False, bool)
```

预检不实例化驱动、不创建通信对象、不监听端口。错误按 YAML 路径汇总，例如 `server.port: 0`、两个默认连接、同一资源组的有效并发数不同均会失败。先注册自定义通信 Provider，再执行预检。其验证函数应不做硬件操作。

`device.settings` 支持厂商自定义对象，也兼容直接写在 `device` 下的扩展项。重名时优先使用显式 settings。支持按点分路径、不区分大小写读取，例如 `device.get_required_extra_setting("protocol.station", int)`；也可传入 dataclass 类型。缺失必填项或类型错误抛出带字段路径的 ValueError。证书、信任库、持久化回调目录、适配器工作目录和含分隔符的可执行路径相对 YAML 所在目录解析。裸命令名优先在配置的工作目录找文件，找不到时保留命令名。厂商文件请主动调用 `device.resolve_path(...)`。

环境变量使用 `${NAME}` 或 `${NAME:-default}`；注释不参与替换。字符串、口令和令牌请加引号，避免纯数字或布尔值按相应类型解析。未设置且无默认值的活动占位符会阻止启动。不要记录整个配置字典。

## 切换双向 TLS

先为服务端准备含私钥和证书链的单密钥 PKCS#12 文件，并为客户端准备独立的 PKCS#12 信任库。配置密码环境变量后合并以下 server 段，再执行预检并用获授权的客户端测试。

```yaml
server:
  host: localhost
  port: 8443
  useHttps: true
  certificate:
    path: ./certs/server.p12
    password: "${SERVER_CERT_PASSWORD}"
    type: PKCS12
  trustStore:
    path: ./certs/clients.p12
    password: "${TRUST_STORE_PASSWORD}"
    type: PKCS12
  ssl:
    protocol: TLSv1.2
    enabledProtocols: [TLSv1.2]
  clientAuth:
    enabled: true
    mode: need
    trustedThumbprints: []
    trustedIssuers: []
```

- 省略 clientAuth 或显式禁用时仅验证服务端身份。启用时默认 need（必须提供证书）；want 允许匿名，但提供证书就必须通过验证。信任库省略时复用服务端密钥库，建议明确配置。可选 certificate.alias 必须与证书友好名称一致。
- 始终先校验证书链。可用 SHA-256 或兼容旧部署的 SHA-1 十六进制指纹进一步限制叶证书和签发者；两项同时配置时须同时匹配。Python 3.13+ 可核对完整验证链，旧版本仅支持信任库中可直接验签的签发者，不支持的链拒绝访问。
- 默认仅启用 TLS 1.2。需要 TLS 1.3 时显式配置支持的 enabledProtocols。空 ciphers 使用运行环境策略；固定套件仅支持当前运行环境已启用的 TLS 1.2 OpenSSL 名称，TLS 1.3 不支持在此固定套件。无法满足的协议或套件配置报错。
- HTTPS 预检和启动均实际加载证书，要求临时目录可写。私钥只以随机口令加密的形式短暂写入临时文件。不会安装系统证书或改写系统端口绑定；allowReplaceCertificateBinding 仅为兼容字段。
