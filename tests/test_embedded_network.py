import os
from pathlib import Path
import secrets
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from brioche.embedded_network import (
    DEFAULT_EASYTIER_PEERS,
    EmbeddedNetwork,
    derive_node_ips,
    login_url,
    parse_peer_urls,
    sanitize_hostname,
)
from brioche.security import access_uri, parse_uri


class LoginURLTests(unittest.TestCase):
    def test_only_official_https_login_urls(self):
        self.assertTrue(login_url("https://login.tailscale.com/a/test"))
        for value in (
            "http://login.tailscale.com/a/test",
            "https://login.tailscale.com.evil.test/",
            "https://user:secret@login.tailscale.com/",
            "file:///etc/passwd",
            "https://login.tailscale.com:8080/a/test",
            None,
        ):
            self.assertFalse(login_url(value))


class EasyTierEmbeddedNetworkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.network = EmbeddedNetwork(folder=self.folder / "node")

    def tearDown(self):
        self.network.close()
        self.temp.cleanup()

    def test_idle_does_not_start_network_until_login(self):
        status = self.network.status()
        self.assertFalse(status["ready"])
        self.assertEqual(status["state"], "NeedsLogin")
        self.assertIsNone(self.network.process)

    def test_peer_url_parser_and_deterministic_ips(self):
        parsed = parse_peer_urls("tcp://1.2.3.4:11010, invalid://x udp://5.6.7.8:11010")
        self.assertEqual(parsed, ["tcp://1.2.3.4:11010", "udp://5.6.7.8:11010"])
        self.assertEqual(parse_peer_urls(""), list(DEFAULT_EASYTIER_PEERS))
        vip, pip = derive_node_ips("00000000-1111-2222-3333-444444444444")
        self.assertTrue(vip.startswith("10.144."))
        self.assertTrue(pip.startswith("10.145."))
        self.assertEqual(vip.split(".")[2:], pip.split(".")[2:])
        self.assertEqual(sanitize_hostname("My Ubuntu PC!"), "My-Ubuntu-PC")

    def test_save_and_logout_preserves_permissions(self):
        cfg = self.network._save_config("team-net", "supersecret", peers="tcp://183.230.36.171:11010")
        self.assertEqual(cfg["network_name"], "team-net")
        self.assertEqual(cfg["peers"], ["tcp://183.230.36.171:11010"])
        self.assertTrue(self.network.enabled)
        if os.name != "nt":
            self.assertEqual(self.network.folder.stat().st_mode & 0o777, 0o700)
        self.network.logout()
        self.assertFalse(self.network.enabled)
        self.assertFalse(self.network.status()["ready"])

    def test_proxy_preserves_certificate_and_session_token(self):
        token = secrets.token_urlsafe(32)
        uri = access_uri("10.145.10.20", 47985, "a" * 64, token)
        with patch.object(self.network, "_start", lambda: None):
            self.network._socks_port = 1080
            proxied = self.network.proxy_uri(uri)
        host, port, pin, out_token = parse_uri(proxied)
        self.assertEqual(host, "127.0.0.1")
        self.assertGreater(port, 0)
        self.assertEqual(pin, "a" * 64)
        self.assertEqual(out_token, token)

    def test_close_prevents_restart(self):
        self.network.close()
        with self.assertRaises(RuntimeError):
            self.network._start()

    def test_stopped_share_cannot_be_published_after_delayed_work(self):
        stopped = threading.Event()
        stopped.set()
        host = SimpleNamespace(
            bind="127.0.0.1",
            stop_requested=stopped,
            port=32123,
            pin="a" * 64,
            token="b" * 43,
        )
        self.network.publish(host)
        self.assertIsNone(self.network.process)

    def test_repeated_publish_preserves_live_tcp_session_and_reuses_outbound_bridge(self):
        import socket
        import brioche.embedded_network as en

        # Start a dummy backend echo server on an ephemeral loopback port
        backend = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        backend.bind(("127.0.0.1", 0))
        backend.listen(4)
        backend_port = backend.getsockname()[1]
        echo_stop = threading.Event()

        def echo_srv():
            backend.settimeout(0.2)
            while not echo_stop.is_set():
                try:
                    c, _ = backend.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                def handle(sock):
                    try:
                        while True:
                            data = sock.recv(4096)
                            if not data:
                                break
                            sock.sendall(data)
                    except OSError:
                        pass
                    finally:
                        sock.close()
                threading.Thread(target=handle, args=(c,), daemon=True).start()

        threading.Thread(target=echo_srv, daemon=True).start()
        free_stream_port = en._free_tcp_port()
        host = SimpleNamespace(
            bind="127.0.0.1",
            stop_requested=threading.Event(),
            port=backend_port,
            core_udp_port=0,
            pin="a" * 64,
            token="b" * 43,
        )
        try:
            with patch.object(self.network, "_start", lambda: None), \
                 patch.object(self.network, "_start_discovery_http", lambda: None), \
                 patch.object(en, "STREAM_PORT", free_stream_port):
                self.network.publish(host)
                bridge_before = self.network._inbound_tcp
                cli = socket.create_connection(("127.0.0.1", free_stream_port), timeout=2.0)
                cli.settimeout(2.0)
                cli.sendall(b"ping-before")
                self.assertEqual(cli.recv(64), b"ping-before")

                # Simulate periodic 6s refresh_environment() calling publish(host) repeatedly!
                for _ in range(5):
                    self.network.publish(host)
                    self.assertIs(self.network._inbound_tcp, bridge_before)
                    self.assertIsNotNone(self.network._shared)

                # Active TCP session must remain 100% alive after repeated publish() calls
                cli.sendall(b"ping-after")
                self.assertEqual(cli.recv(64), b"ping-after")
                cli.close()

            # Outbound proxy_uri for the same target reuses the same loopback bridge port
            token = secrets.token_urlsafe(32)
            uri = access_uri("10.145.10.20", 47985, "a" * 64, token)
            with patch.object(self.network, "_start", lambda: None):
                self.network._socks_port = 1080
                u1 = self.network.proxy_uri(uri)
                u2 = self.network.proxy_uri(uri)
            self.assertEqual(u1, u2)
            self.assertEqual(len(self.network._outbound_bridges), 1)
        finally:
            echo_stop.set()
            backend.close()

    def test_virtual_interface_filter_and_easytier_address_mode(self):
        from brioche.network import address_mode, is_virtual_interface_name

        self.assertEqual(address_mode("10.144.111.184"), "tailscale")
        self.assertEqual(address_mode("10.145.105.41"), "tailscale")
        self.assertEqual(address_mode("10.27.56.170"), "lan")
        self.assertEqual(address_mode("192.168.1.5"), "lan")
        self.assertEqual(address_mode("127.0.0.1"), "loopback")

        for name, human in (
            ("{8F3A-GUID}", "vEthernet (WSL (Hyper-V firewall))"),
            ("{9B1C-GUID}", "VMware Network Adapter VMnet8"),
            ("{A22D-GUID}", "Tailscale"),
            ("{B33E-GUID}", "EasyTier Wintun"),
            ("docker0", "docker0"),
            ("br-1234abcd", "br-1234abcd"),
        ):
            self.assertTrue(is_virtual_interface_name(name, human), (name, human))

        for name, human in (
            ("{1111-GUID}", "Wi-Fi"),
            ("{2222-GUID}", "Ethernet"),
            ("wlo1", "wlo1"),
            ("enp4s0", "Realtek PCIe GbE Family Controller"),
        ):
            self.assertFalse(is_virtual_interface_name(name, human), (name, human))

    def test_tcp_bridge_clears_connect_timeout_so_idle_sessions_never_drop(self):
        import socket
        import time
        from brioche.embedded_network import _TcpBridgeServer

        backend = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        backend.bind(("127.0.0.1", 0))
        backend.listen(2)
        bport = backend.getsockname()[1]
        stop = threading.Event()

        def delayed_echo():
            backend.settimeout(0.2)
            while not stop.is_set():
                try:
                    c, _ = backend.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    c.settimeout(3.0)
                    msg = c.recv(64)
                    # Sleep LONGER than the 0.15s connect timeout returned by connector!
                    time.sleep(0.45)
                    c.sendall(msg)
                except OSError:
                    pass
                finally:
                    c.close()

        threading.Thread(target=delayed_echo, daemon=True).start()
        bridge = _TcpBridgeServer(
            0,
            lambda: socket.create_connection(("127.0.0.1", bport), timeout=0.15),
        )
        try:
            cli = socket.create_connection(("127.0.0.1", bridge.port), timeout=2.0)
            cli.settimeout(2.0)
            cli.sendall(b"survive-idle-delay")
            reply = cli.recv(64)
            cli.close()
            self.assertEqual(reply, b"survive-idle-delay")
        finally:
            stop.set()
            bridge.close()
            backend.close()
