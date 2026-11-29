"""Regression tests for v1.5.0 ABR congestion control, relay auto-scaling, fast encoder, and node probe."""

import os
import socket
import threading
import unittest
from unittest.mock import patch

import av

from brioche.abr import AbrController, adapt_config_for_path
from brioche.embedded_network import probe_peer_nodes
from brioche.hardware_media import _FAILED_HW_CACHE, _mark_hw_failed, select_hardware_encoder
from brioche.media import DesktopEncoder
from brioche.protocol import StreamConfig


class AbrAndPathTests(unittest.TestCase):
    def test_path_aware_config_caps_relay_and_preserves_lan(self):
        cfg = StreamConfig("1440p", 60, 16)
        self.assertEqual(adapt_config_for_path(cfg, "lan", ""), cfg)
        self.assertEqual(adapt_config_for_path(cfg, "loopback", ""), cfg)

        p2p = adapt_config_for_path(cfg, "tailscale", "P2P 直连 · 12ms")
        self.assertEqual((p2p.resolution, p2p.fps, p2p.bitrate_mbps), ("1440p", 60, 16))

        relay = adapt_config_for_path(cfg, "tailscale", "EasyTier 中继 · 45ms")
        self.assertEqual((relay.resolution, relay.fps, relay.bitrate_mbps), ("1080p", 30, 3))

    def test_abr_controller_backs_off_on_congestion_and_recovers_when_clear(self):
        abr = AbrController(max_mbps=16, max_fps=60, min_mbps=1.0, min_fps=15)
        changed, bps, fps = abr.observe(avg_send_ms=42.0, max_send_ms=110.0, rtt_ms=180.0)
        self.assertTrue(changed)
        self.assertLess(bps, 16_000_000)
        self.assertLess(fps, 60)
        self.assertEqual(abr.state, "congested")

        # Sustained congestion pushes further down safely to floor
        for _ in range(8):
            abr.observe(avg_send_ms=50.0, max_send_ms=120.0, rtt_ms=220.0)
        self.assertGreaterEqual(abr.target_mbps, 1.0)
        self.assertGreaterEqual(abr.effective_fps, 15)

        # Clear link recovers smoothly over consecutive clear seconds
        low_mbps = abr.target_mbps
        for _ in range(10):
            abr.observe(avg_send_ms=1.5, max_send_ms=4.0, rtt_ms=20.0)
        self.assertGreater(abr.target_mbps, low_mbps)
        payload = abr.stats_payload()
        self.assertIn("abr_mbps", payload)
        self.assertIn("abr_fps", payload)
        self.assertIn("abr_state", payload)


class FastEncoderAndHwCacheTests(unittest.TestCase):
    def test_desktop_encoder_fast_bilinear_and_dynamic_bitrate_update(self):
        class FakeCapture:
            backend = "fake"
            monitor = {"left": 0, "top": 0, "width": 320, "height": 180}

            def grab(self):
                return av.VideoFrame(320, 180, "bgra")

            def close(self):
                pass

        with patch("brioche.media.DesktopCapture", lambda *a, **kw: FakeCapture()):
            enc = DesktopEncoder(StreamConfig("1080p", 30, 8), "libx264", 1, idle_pacing=False)
            try:
                self.assertEqual(enc.interpolation, "FAST_BILINEAR")
                pkts1, _ = enc.frame()
                self.assertTrue(pkts1)
                self.assertTrue(enc.set_bitrate(2_000_000))
                self.assertEqual(enc._bitrate_bps, 2_000_000)
                pkts2, _ = enc.frame()
                self.assertTrue(pkts2)
            finally:
                enc.close()

    def test_failed_hw_encoder_cache_skips_broken_backend(self):
        _FAILED_HW_CACHE.clear()
        try:
            _mark_hw_failed("h264_nvenc", 99)
            with patch("brioche.hardware_media.nvenc_available", return_value=True), \
                 patch("brioche.hardware_media.mf_available", return_value=False), \
                 patch("brioche.hardware_media.vaapi_available", return_value=False):
                self.assertIsNone(select_hardware_encoder("/fake/ffmpeg", monitor_index=99))
                self.assertEqual(select_hardware_encoder("/fake/ffmpeg", monitor_index=1), "h264_nvenc")
        finally:
            _FAILED_HW_CACHE.clear()

    def test_windows_hardware_encoder_uses_dxgi_rawvideo_and_annexb_h264_pipe(self):
        import io
        import sys
        from brioche.hardware_media import HardwareEncoder, candidate_hardware_encoders

        captured_cmd = []

        class FakeCapProc:
            def __init__(self):
                self.stdout = io.BytesIO(b"")
                self.stderr = io.BytesIO(b"")

            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

        class FakeFfmpegProc:
            def __init__(self, cmd, **kwargs):
                captured_cmd.extend(cmd)
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO(b"")
                self.stderr = io.BytesIO(b"")

            def poll(self):
                return 0

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

        def fake_read_annexb(self):
            self.ready.set()

        fake_monitors = [{"id": 1, "left": 0, "top": 0, "width": 2560, "height": 1600}]
        fake_dxgi = {"ready": True, "width": 2560, "height": 1600, "left": 0, "top": 0, "backend": "dxgi"}
        with (
            patch.object(sys, "platform", "win32"),
            patch("brioche.hardware_media.list_monitors", return_value=fake_monitors),
            patch("brioche.hardware_media._start_dxgi_capture_process", return_value=(FakeCapProc(), fake_dxgi)),
            patch("brioche.hardware_media.subprocess.Popen", side_effect=FakeFfmpegProc),
            patch.object(HardwareEncoder, "_read_annexb", fake_read_annexb),
            patch("brioche.hardware_media.nvenc_available", return_value=True),
            patch("brioche.hardware_media.mf_available", return_value=True),
        ):
            self.assertEqual(candidate_hardware_encoders("/fake/ffmpeg", 1), ["h264_nvenc", "h264_mf"])
            enc = HardwareEncoder(StreamConfig("1080p", 60, 12), 1, path="/fake/ffmpeg", hw_codec="h264_mf")
            self.assertEqual(enc.capture.backend, "dxgi-pipe")
            self.assertEqual(enc.encoder_name, "MediaFoundation · FFmpeg")
            enc.close()

        self.assertIn("rawvideo", captured_cmd)
        self.assertNotIn("gdigrab", captured_cmd)
        self.assertIn("h264", captured_cmd)
        self.assertNotIn("nut", captured_cmd)
        self.assertIn("h264_mf", captured_cmd)


class EasyTierProbeAndHudTests(unittest.TestCase):
    def test_probe_peer_nodes_orders_reachable_before_unreachable(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = srv.getsockname()[1]
        closed = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        closed.bind(("127.0.0.1", 0))
        dead_port = closed.getsockname()[1]
        closed.close()
        try:
            res = probe_peer_nodes(
                [f"tcp://127.0.0.1:{dead_port}", f"tcp://127.0.0.1:{port}"],
                timeout=1.0,
            )
            self.assertEqual(len(res), 2)
            self.assertTrue(res[0]["ok"])
            self.assertEqual(res[0]["port"], port)
            self.assertIsNotNone(res[0]["ms"])
            self.assertFalse(res[1]["ok"])
        finally:
            srv.close()

    def test_performance_hud_renders_abr_field(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from brioche.remote_overlays import PerformanceHUD

        app = QApplication.instance() or QApplication([])
        _ = app
        hud = PerformanceHUD()
        hud.update_metrics(
            {"width": 1920, "height": 1080, "encoder": "libx264", "capture": "mss"},
            {"rtt_ms": 18.0, "mbps": 2.4, "abr_mbps": 2.5, "abr_fps": 30, "abr_state": "congested"},
            29.8,
            1.2,
        )
        self.assertIn("2.5 Mbps", hud.fields["abr"].text())
        self.assertIn("弱网降速", hud.fields["abr"].text())


if __name__ == "__main__":
    unittest.main()
