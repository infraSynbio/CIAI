import os
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch
from ciai_controller_sdk import config


@dataclass
class Vendor:
    speed: int


class ConfigTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "application.yml").resolve()
        self.config = config

    def write(self, contents):
        self.path.write_text(contents, encoding="utf-8")
        return self.path

    def test_defaults(self):
        self.write("device: {communicationType: DLL}")
        report = self.config.validate_config(self.path)
        self.assertTrue(report.is_valid, report.errors)
        self.assertIn("device.deviceId", str(report.warnings))
        cfg = self.config.load_config(self.path)
        self.assertEqual("localhost", cfg["server"]["host"])
        self.assertEqual(8080, cfg["server"]["port"])
        self.assertFalse(cfg["server"]["useHttps"])
        self.assertFalse(cfg["callback"]["enabled"])
        self.assertEqual(1, cfg["device"]["deviceCallResources"])
        self.assertEqual(30000, cfg["device"]["deviceCallTimeoutMs"])

    def test_settings_and_environment(self):
        self.write("""
# password: ${CIAI_MISSING}
server:
  port: ${CIAI_PORT:-8081}
device:
  communicationType: DLL
  legacyFile: ./vendor/config.ini
  settings:
    token: "# ${CIAI_TOKEN}" # ${CIAI_MISSING}
    options: {speed: 12}
    simulated: false
""")
        with patch.dict(os.environ, {"CIAI_TOKEN": 'x": # test'}, clear=True):
            cfg = self.config.load_config(self.path)
        self.assertEqual(8081, cfg["server"]["port"])
        dev = cfg["device"]
        self.assertEqual('# x": # test', dev.get_required_extra_setting("token"))
        self.assertEqual(Vendor(12), dev.get_required_extra_setting("options", Vendor))
        self.assertEqual(12, dev.get_extra_setting("Options.Speed"))
        self.assertFalse(dev.get_extra_setting("simulated", True))
        self.assertTrue(dev.get_extra_setting("absent", True))
        self.assertEqual(str(self.path.parent / "vendor/config.ini"),
                         dev.resolve_path(dev.get_extra_setting("legacyFile")))
        for key in ("missing", "token"):
            with self.assertRaisesRegex(ValueError, "device.settings." + key):
                dev.get_required_extra_setting(key, int)

    def test_env_and_yaml_errors_hide_values(self):
        for value in ('"sensitive-${CIAI_MISSING}"', "[sensitive-"):
            self.write("device:\n  communicationType: DLL\n  password: " + value)
            report = self.config.validate_config(self.path)
            self.assertFalse(report.is_valid)
            self.assertNotIn("sensitive-", str(report.errors))
            if "$" in value:
                self.assertIn("CIAI_MISSING", str(report.errors))

    def test_collects_multiple_errors_and_blocks_startup(self):
        self.write("""
server: {port: 65536, functionQueueCapacity: 0}
callback:
  enabled: true
  url: ftp://invalid
  durable: {enabled: true, maxAttempts: 101, retryDelayMs: 500, maxRetryDelayMs: 300}
device: {communicationType: DLL, deviceCallResources: -1}
""")
        report = self.config.validate_config(self.path)
        for path in ("server.port", "server.functionQueueCapacity", "callback.url",
                     "callback.durable.maxAttempts", "callback.durable.maxRetryDelayMs",
                     "device.deviceId", "device.deviceCallResources"):
            self.assertIn(path, str(report.errors))
        with self.assertRaises(ValueError):
            report.throw_if_invalid()
        with self.assertRaises(ValueError):
            self.config.load_config(self.path)

    def test_invalid_public_fields(self):
        for yaml, path in [
            ("server: {}", "device"),
            ("device: {communicationType: unknown}", "device.communicationType"),
            ("device: {communicationType: TCP, tcp: {host: demo, port: 0}}", "device.tcp"),
            ("device: {communicationType: Serial, serial: {port: COM1, baudRate: 0}}", "device.serial"),
            ("device: {connections: {bad: {type: unknown}}}", "device.connections.bad"),
            ("callback: {durable: {enabled: true}}", "callback.enabled"),
            ("callback: {durable: {retryUntilAcknowledged: 1}}", "callback.durable.retryUntilAcknowledged"),
            ("server: {useHttps: true}", "server.certificate"),
            ("server: {clientAuth: {enabled: true, mode: typo}}", "server.clientAuth.mode"),
            ("server: {useHttps: false, useHttps: true}", "YAML"),
        ]:
            with self.subTest(yaml=yaml):
                report = self.config.validate_config(self.write(yaml))
                self.assertIn(path, str(report.errors))

    def test_relative_paths_without_creating_outbox_or_starting_adapter(self):
        folder = self.path.parent / "bin"
        folder.mkdir()
        (folder / "adapter.exe").touch()
        cfg = self.config.load_config(self.write("""
server:
  certificate: {path: cert/server.pfx}
  trustStore: {path: cert/clients.p12}
callback:
  enabled: true
  url: http://localhost/finish
  durable: {enabled: true, retryUntilAcknowledged: true}
device:
  deviceId: sim
  connections:
    vendor: {type: process, workingDirectory: ./bin, executable: adapter.exe}
"""))
        for section, relative in [("certificate", "cert/server.pfx"), ("trustStore", "cert/clients.p12")]:
            self.assertEqual(str(self.path.parent / relative), cfg["server"][section]["path"])
        self.assertEqual(str(folder / "adapter.exe"), cfg["device"]["connections"]["vendor"]["executable"])
        outbox = self.path.parent / "callback-outbox"
        self.assertEqual(str(outbox), cfg["callback"]["durable"]["directory"])
        self.assertFalse(outbox.exists())

    def test_custom_provider_validates_without_constructing(self):
        from ciai_controller_sdk.communication import CommunicationProviderRegistry
        def validate(connection):
            if "key" not in connection["settings"]:
                raise ValueError("settings.key required")
        CommunicationProviderRegistry.register("config-test", lambda _: self.fail("created"),
                                               validate, replace=True)
        source = "device: {connections: {foo: {type: config-test, settings: {key: 1}}}}"
        self.assertTrue(self.config.validate_config(self.write(source)).is_valid)
        report = self.config.validate_config(self.write(source.replace("key", "other")))
        self.assertIn("device.connections.foo", str(report.errors))

    def test_group_uses_effective_limits_and_only_one_default(self):
        report = self.config.validate_config(self.write("""
device:
  connections:
    control: {type: tcp, host: x, port: 1, maxConcurrency: 4, resourceGroup: BUS, default: true}
    events: {type: http, baseUrl: http://x, maxConcurrency: 4, resourceGroup: bus, default: true}
"""))
        self.assertIn("default", str(report.errors))
        self.assertIn("maxConcurrency", str(report.errors))
        self.assertIn("device.connections.control.maxConcurrency", str(report.warnings))
