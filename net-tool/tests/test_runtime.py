import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from clash_health import runtime


VALID = """
proxies:
  - name: TOKYO
    type: vless
    server: 8.8.8.8
    port: 8443
    uuid: 00000000-0000-0000-0000-000000000001
    network: tcp
    tls: true
    flow: xtls-rprx-vision
    servername: www.microsoft.com
    reality-opts:
      public-key: public
      short-id: short
"""


class RuntimeTests(unittest.TestCase):
    def test_inspect_and_select_without_exposing_secrets(self):
        rows = runtime.inspect_yaml(VALID)
        self.assertEqual(rows, [{"name": "TOKYO", "type": "vless", "server": "8.8.8.8", "port": 8443}])
        node = runtime.parse_selected_node(VALID)
        self.assertEqual(node["name"], "TOKYO")
        self.assertEqual(node["reality-opts"]["short-id"], "short")

    def test_multiple_nodes_require_selection_and_forbidden_chain_is_rejected(self):
        multi = VALID.replace("      short-id: short", "      short-id: short\n  - name: OSAKA\n    type: vless\n    server: 8.8.4.4\n    port: 443\n    uuid: 00000000-0000-0000-0000-000000000002")
        with self.assertRaises(ValueError):
            runtime.parse_selected_node(multi)
        self.assertEqual(runtime.parse_selected_node(multi, "OSAKA")["name"], "OSAKA")
        with self.assertRaises(ValueError):
            runtime.parse_selected_node(VALID.replace("    server: 8.8.8.8", "    server: example.test\n    dialer-proxy: TOKYO"))

    def test_alias_duplicate_and_non_ip_are_rejected(self):
        with self.assertRaises(ValueError):
            runtime.inspect_yaml("defaults: &x {server: 1.1.1.1}\nproxies: [{name: A, type: vless, server: 1.1.1.1, port: 443, uuid: x, extra: *x}]\n")
        with self.assertRaises(ValueError):
            runtime.inspect_yaml("proxies:\n  - name: A\n    name: B\n    type: vless\n    server: 1.1.1.1\n    port: 443\n    uuid: x\n")
        with self.assertRaises(ValueError):
            runtime.inspect_yaml(VALID.replace("8.8.8.8", "example.test"))

    def test_untrusted_top_level_configuration_is_not_imported(self):
        text = VALID + "\nrules: [MATCH,DIRECT]\ntun: {enable: true}\nlisteners: [{type: mixed, port: 7890}]\nproxy-providers: {bad: {url: 'https://example.test/subscription'}}\n"
        node = runtime.parse_selected_node(text)
        isolated = runtime.IsolatedMihomo(node)
        try:
            config = isolated._config(5555, 5556, "test-secret")
            self.assertEqual(config["rules"], ["MATCH,HEALTH-NODE"])
            self.assertEqual(config["proxies"][0]["name"], "HEALTH-NODE")
            self.assertEqual(config["dns"]["nameserver"], ["https://1.1.1.1/dns-query#HEALTH-NODE"])
            self.assertEqual(config["dns"]["default-nameserver"], ["https://1.1.1.1/dns-query#HEALTH-NODE"])
            self.assertFalse(config["tun"]["enable"])
            self.assertNotIn("proxy-providers", config)
            self.assertNotIn("listeners", config)
        finally:
            isolated.close()

    def test_pre_cancelled_start_and_invalid_config_remove_temporary_files(self):
        with tempfile.TemporaryDirectory() as folder:
            fake = Path(folder) / "mihomo.exe"
            fake.write_bytes(b"fixture")
            stopped = threading.Event()
            stopped.set()
            isolated = runtime.IsolatedMihomo(runtime.parse_selected_node(VALID), str(fake))
            with self.assertRaises(runtime.HealthError):
                isolated.start(stopped)
            self.assertIsNone(isolated._tempdir)
            process = type("Check", (), {"returncode": 1, "poll": lambda self: 1})()
            with patch.object(runtime.subprocess, "Popen", return_value=process):
                invalid = runtime.IsolatedMihomo(runtime.parse_selected_node(VALID), str(fake))
                with self.assertRaises(runtime.HealthError):
                    invalid.start()
                self.assertIsNone(invalid._tempdir)

    def test_dead_process_cannot_reuse_another_listener(self):
        isolated = runtime.IsolatedMihomo(runtime.parse_selected_node(VALID))
        isolated.started = True
        isolated._process = type("Process", (), {"poll": lambda self: 1})()
        with self.assertRaises(runtime.HealthError):
            isolated.ensure_alive()
        isolated.close()

    def test_alive_check_uses_process_and_port_not_controller_responsiveness(self):
        isolated = runtime.IsolatedMihomo(runtime.parse_selected_node(VALID))
        isolated.started = True
        isolated.port = 50001
        isolated._process = type("Process", (), {"pid": 123, "poll": lambda self: None,
                                                "terminate": lambda self: None,
                                                "wait": lambda self, timeout=None: None})()
        try:
            with patch.object(runtime, "_owns_port", return_value=True), \
                 patch.object(runtime.Controller, "get", side_effect=AssertionError("no controller requests")):
                self.assertTrue(isolated.ensure_alive())
        finally:
            isolated.close()

    def test_find_mihomo_explicit(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "mihomo.exe"
            path.write_bytes(b"fake")
            self.assertEqual(runtime.find_mihomo(str(path)), path.resolve())

    def test_runtime_config_is_loopback_only_and_source_is_not_modified(self):
        node = runtime.parse_selected_node(VALID)
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.yaml"
            source.write_text(VALID, encoding="utf-8")
            fake = Path(folder) / "mihomo.exe"
            fake.write_bytes(b"fake")
            process = type("Process", (), {"pid": 123, "poll": lambda self: None, "terminate": lambda self: None,
                                            "wait": lambda self, timeout=None: None, "kill": lambda self: None})()
            checked = type("Check", (), {"returncode": 0, "poll": lambda self: 0})()
            with patch.object(runtime.subprocess, "Popen", side_effect=[checked, process]), \
                 patch.object(runtime.Controller, "get", side_effect=lambda self_path: {"version": "test", "mixed-port": instance.port}), \
                 patch.object(runtime.socket, "create_connection"), \
                 patch.object(runtime, "_owns_port", return_value=True):
                instance = runtime.IsolatedMihomo(node, str(fake))
                instance.start()
                self.assertTrue(instance.proxy.startswith("http://127.0.0.1:"))
                self.assertTrue(instance._config_path.is_file())
                self.assertIn("MATCH,HEALTH-NODE", instance._config_path.read_text(encoding="utf-8"))
                self.assertEqual(source.read_text(encoding="utf-8"), VALID)
                instance.close()
                self.assertIsNone(instance.proxy)
                self.assertEqual(instance.node, {})
                self.assertIsNone(instance._secret)
                instance.close()

    def test_local_server_and_placeholder_credentials_are_rejected_without_echo(self):
        for address in ("127.0.0.1", "10.0.0.1", "192.168.0.1", "169.254.1.1", "::1"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                runtime.parse_selected_node(VALID.replace("8.8.8.8", address))
        with self.assertRaisesRegex(ValueError, "uuid 无效") as error:
            runtime.parse_selected_node(VALID.replace("00000000-0000-0000-0000-000000000001", "<UUID>"))
        self.assertNotIn("<UUID>", str(error.exception))

    def test_close_interrupts_configuration_check_and_clears_credentials(self):
        with tempfile.TemporaryDirectory() as folder:
            fake = Path(folder) / "mihomo.exe"
            fake.write_bytes(b"fixture")
            started = threading.Event()
            class SlowCheck:
                returncode = None
                def poll(self):
                    started.set()
                    return self.returncode
                def terminate(self):
                    self.returncode = -1
                def wait(self, timeout=None):
                    return self.returncode
            instance = runtime.IsolatedMihomo(runtime.parse_selected_node(VALID), str(fake))
            errors = []
            def start():
                try:
                    instance.start()
                except runtime.HealthError as error:
                    errors.append(str(error))
            with patch.object(runtime.subprocess, "Popen", return_value=SlowCheck()):
                thread = threading.Thread(target=start)
                thread.start()
                self.assertTrue(started.wait(1))
                close_threads = [threading.Thread(target=instance.close) for _ in range(2)]
                for closer in close_threads:
                    closer.start()
                thread.join(1)
                for closer in close_threads:
                    closer.join(1)
                self.assertFalse(thread.is_alive())
                self.assertTrue(all(not closer.is_alive() for closer in close_threads))
            self.assertTrue(errors)
            self.assertIsNone(instance._tempdir)
            self.assertIsNone(instance._process)
            self.assertEqual(instance.node, {})


if __name__ == "__main__":
    unittest.main()
