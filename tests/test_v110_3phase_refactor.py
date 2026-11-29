"""Regression & verification tests for v1.1.0 3-phase high-efficiency refactor."""

import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

import av

from brioche.gpu_canvas import YuvFrame, gpu_opengl_allowed
from brioche.media import DesktopDecoder, DesktopEncoder, _frame_signature
from brioche.protocol import StreamConfig
from brioche.remote_session import FrameMailbox
from brioche.embedded_network import EmbeddedNetwork


class PhaseAGpuAndIdlePacingTests(unittest.TestCase):
    def test_yuv_frame_from_av_preserves_planar_yuv_without_bgra_reformat(self):
        vf = av.VideoFrame(16, 16, "yuv420p")
        yuv = YuvFrame.from_av_frame(vf, frame_id=7)
        self.assertEqual((yuv.width, yuv.height), (16, 16))
        self.assertEqual(yuv.chroma, "yuv420p")
        self.assertEqual(yuv.frame_id, 7)
        self.assertGreaterEqual(len(yuv.y), 16 * 16)
        self.assertGreaterEqual(len(yuv.u), 8 * 8)
        self.assertGreaterEqual(len(yuv.v), 8 * 8)

    def test_frame_mailbox_yuv_mode_and_event_driven_wake(self):
        wakes = []
        mailbox = FrameMailbox(prefer_yuv=True, on_ready=lambda: wakes.append(1))
        vf1 = av.VideoFrame(32, 16, "yuv420p")
        vf2 = av.VideoFrame(32, 16, "yuv444p")
        mailbox.publish(vf1)
        mailbox.publish(vf2)
        # Coalesced wake: only 1 signal queued until take() drains it
        self.assertEqual(len(wakes), 1)
        item = mailbox.take()
        self.assertIsInstance(item, YuvFrame)
        self.assertEqual(item.chroma, "yuv444p")
        # Next frame wakes again cleanly
        mailbox.publish(vf1)
        self.assertEqual(len(wakes), 2)

    def test_desktop_decoder_yuv_mode_skips_cpu_bgra_conversion(self):
        enc = av.CodecContext.create("libx264", "w")
        enc.width, enc.height = 64, 64
        enc.pix_fmt = "yuv420p"
        enc.options = {"preset": "ultrafast", "tune": "zerolatency", "x264-params": "repeat-headers=1"}
        enc.open()
        vf = av.VideoFrame(64, 64, "yuv420p")
        vf.pts = 0
        pkts = [bytes(p) for p in enc.encode(vf)]
        pkts += [bytes(p) for p in enc.encode(None)]
        self.assertTrue(pkts)

        dec = DesktopDecoder(codec="h264", output_format="yuv")
        out = []
        for pkt in pkts:
            out.extend(dec.decode(pkt))
        self.assertTrue(out)
        self.assertEqual(dec.convert_ms, 0.0)
        self.assertIn(out[0].format.name, ("yuv420p", "yuvj420p", "nv12"))

    def test_idle_frame_signature_detects_static_vs_dirty(self):
        f1 = av.VideoFrame(128, 64, "yuv420p")
        f2 = av.VideoFrame(128, 64, "yuv420p")
        f1.planes[0].update(bytes([32] * f1.planes[0].buffer_size))
        f2.planes[0].update(bytes([32] * f2.planes[0].buffer_size))
        self.assertEqual(_frame_signature(f1), _frame_signature(f2))
        f2.planes[0].update(bytes([200] * f2.planes[0].buffer_size))
        self.assertNotEqual(_frame_signature(f1), _frame_signature(f2))

    def test_gpu_opengl_disabled_in_offscreen_mode(self):
        old = os.environ.get("QT_QPA_PLATFORM")
        try:
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            self.assertFalse(gpu_opengl_allowed())
        finally:
            if old is None:
                os.environ.pop("QT_QPA_PLATFORM", None)
            else:
                os.environ["QT_QPA_PLATFORM"] = old

    def test_yuv_frame_odd_width_stride_packing_and_qimage_fallback(self):
        from brioche.gpu_canvas import YuvFrame

        rgb = av.VideoFrame(330, 180, "rgb24")
        row = bytes([235, 120, 40]) * 330
        pad = rgb.planes[0].line_size - len(row)
        rgb.planes[0].update((row + b"\x00" * pad) * 180)
        for fmt in ("yuv420p", "yuv444p"):
            yuv = rgb.reformat(format=fmt)
            yf = YuvFrame.from_av_frame(yuv, frame_id=7)
            self.assertEqual(yf.y_stride, 330)
            self.assertEqual(len(yf.y), 330 * 180)
            img = yf.to_qimage()
            self.assertEqual((img.width(), img.height()), (330, 180))
            c = img.pixelColor(165, 90)
            self.assertGreater(c.red(), 200)
            self.assertGreater(c.green(), 95)
            self.assertLess(c.blue(), 70)

    def test_remote_canvas_falls_back_to_qimage_when_gpu_surface_fails(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QObject, Signal
        from PySide6.QtWidgets import QApplication
        from brioche.gpu_canvas import YuvFrame
        from brioche.remote_session import RemoteCanvas

        app = QApplication.instance() or QApplication([])
        _ = app

        class FakeGpuSurface(QObject):
            render_failed = Signal()

            def __init__(self):
                super().__init__()
                self.gl_failed = False
                self._visible = False

            def setGeometry(self, r):
                pass

            def set_target_rect(self, r):
                pass

            def isVisible(self):
                return self._visible

            def show(self):
                self._visible = True

            def hide(self):
                self._visible = False

            def lower(self):
                pass

            def set_frame(self, f):
                self.gl_failed = True
                self.render_failed.emit()

            def clear_frame(self):
                pass

            def deleteLater(self):
                pass

        canvas = RemoteCanvas(SimpleNamespace(input=lambda *a, **kw: None))
        fake_surf = FakeGpuSurface()
        canvas.gpu_surface = fake_surf
        fake_surf.render_failed.connect(canvas._on_gpu_failed)
        fell_back = []
        canvas.gpu_fallback.connect(lambda: fell_back.append(True))

        yuv = av.VideoFrame(160, 90, "yuv420p")
        yf = YuvFrame.from_av_frame(yuv, frame_id=1)
        canvas.set_frame(yf)
        self.assertEqual(fell_back, [True])
        self.assertIsNone(canvas.gpu_surface)
        self.assertIsNotNone(canvas.image)
        self.assertTrue(canvas.has_frame)
        self.assertEqual((canvas.image.width(), canvas.image.height()), (160, 90))


class PhaseCV2AndWanUdpTests(unittest.TestCase):
    def test_embedded_network_publish_includes_core_udp_port_and_open_udp_tunnel(self):
        with tempfile.TemporaryDirectory() as tmp:
            net = EmbeddedNetwork(folder=Path(tmp))
            try:
                net._start = lambda: None
                net._rpc_port = 15888
                net._start_discovery_http = lambda: None
                fake_host = SimpleNamespace(
                    bind="127.0.0.1",
                    port=47995,
                    pin="a" * 64,
                    token="t" * 43,
                    session_gate=SimpleNamespace(active=False),
                    stop_requested=SimpleNamespace(is_set=lambda: False),
                    core_udp_port=50123,
                )
                with patch("brioche.embedded_network._TcpBridgeServer") as mock_tcp, patch(
                    "brioche.embedded_network._UdpRelayServer"
                ) as mock_udp:
                    net.publish(fake_host)
                    self.assertEqual(net._shared["udp_port"], 50123)
                    mock_tcp.assert_called_once()
                    mock_udp.assert_called_once()

                with patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="ok", stderr="")) as mock_run:
                    local_port, tid = net.open_udp_tunnel("10.145.1.9")
                    self.assertGreater(local_port, 0)
                    self.assertTrue(tid.startswith("udp:127.0.0.1:"))
                    self.assertIn("port-forward", mock_run.call_args.args[0])
            finally:
                net.close()


if __name__ == "__main__":
    unittest.main()
