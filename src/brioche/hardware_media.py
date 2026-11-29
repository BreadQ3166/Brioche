"""Optional NVENC process backend: capture/scale/encode outside Python frame copies."""

from collections import deque
from fractions import Fraction
from functools import lru_cache
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import av
from .capture import list_monitors
from .h264 import annexb_access_unit
from .protocol import RESOLUTIONS


def executable():
    name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    root = Path(
        getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2] / "runtime")
    )
    bundled = root / "media" / name
    return str(bundled) if bundled.is_file() else shutil.which(name)


_FAILED_HW_CACHE = {}
_FAILED_HW_TTL = 120.0


def _mark_hw_failed(hw_codec, monitor_index):
    _FAILED_HW_CACHE[(str(hw_codec), int(monitor_index))] = time.monotonic()


def _is_hw_recently_failed(hw_codec, monitor_index):
    ts = _FAILED_HW_CACHE.get((str(hw_codec), int(monitor_index)))
    return ts is not None and (time.monotonic() - ts) < _FAILED_HW_TTL


@lru_cache(maxsize=4)
def nvenc_available(path):
    if not path:
        return False
    try:
        result = subprocess.run(
            [
                path,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=size=320x240:rate=30:duration=0.1",
                "-frames:v",
                "1",
                "-an",
                "-c:v",
                "h264_nvenc",
                "-preset",
                "p4",
                "-tune",
                "ull",
                "-f",
                "null",
                "-",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@lru_cache(maxsize=4)
def mf_available(path):
    """Probe Windows MediaFoundation H.264 hardware encoder (Intel QSV / AMD AMF / NVIDIA)."""
    if not path or sys.platform != "win32":
        return False
    try:
        result = subprocess.run(
            [
                path,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=size=320x240:rate=30:duration=0.1",
                "-frames:v",
                "1",
                "-an",
                "-vf",
                "format=nv12",
                "-c:v",
                "h264_mf",
                "-f",
                "null",
                "-",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@lru_cache(maxsize=4)
def vaapi_available(path):
    """Probe Linux VAAPI H.264 hardware encoder (Intel / AMD GPUs)."""
    if not path or not sys.platform.startswith("linux") or not Path("/dev/dri/renderD128").exists():
        return False
    try:
        result = subprocess.run(
            [
                path,
                "-hide_banner",
                "-loglevel",
                "error",
                "-vaapi_device",
                "/dev/dri/renderD128",
                "-f",
                "lavfi",
                "-i",
                "color=size=320x240:rate=30:duration=0.1",
                "-frames:v",
                "1",
                "-an",
                "-vf",
                "format=nv12,hwupload",
                "-c:v",
                "h264_vaapi",
                "-f",
                "null",
                "-",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def select_hardware_encoder(path, monitor_index=1):
    """Return best available hardware FFmpeg encoder name or None."""
    if not path:
        return None
    if not _is_hw_recently_failed("h264_nvenc", monitor_index) and nvenc_available(path):
        return "h264_nvenc"
    if sys.platform == "win32":
        if not _is_hw_recently_failed("h264_mf", monitor_index) and mf_available(path):
            return "h264_mf"
    elif sys.platform.startswith("linux"):
        if not _is_hw_recently_failed("h264_vaapi", monitor_index) and vaapi_available(path):
            return "h264_vaapi"
    return None


class HardwareEncoder:
    # FFmpeg's input owns the capture clock. A second sender sleep builds lag.
    paced = True

    def __init__(self, config, monitor_index=1, path=None, hw_codec="h264_nvenc"):
        self.path = path or executable()
        self.hw_codec = hw_codec if hw_codec in ("h264_nvenc", "h264_mf", "h264_vaapi") else "h264_nvenc"
        monitors = list_monitors()
        if not 1 <= monitor_index <= len(monitors):
            raise ValueError("显示器不存在")
        self.monitor = {
            k: v
            for k, v in monitors[monitor_index - 1].items()
            if k in ("left", "top", "width", "height")
        }
        max_w, max_h = RESOLUTIONS[config.resolution]
        if self.monitor["height"] > self.monitor["width"]:
            max_w, max_h = max_h, max_w
        scale = min(max_w / self.monitor["width"], max_h / self.monitor["height"], 1.0)
        self.width = max(2, int(self.monitor["width"] * scale) // 2 * 2)
        self.height = max(2, int(self.monitor["height"] * scale) // 2 * 2)
        label_map = {
            "h264_nvenc": "NVENC · FFmpeg",
            "h264_mf": "MediaFoundation · FFmpeg",
            "h264_vaapi": "VAAPI · FFmpeg",
        }
        self.encoder_name = label_map[self.hw_codec]
        self.codec_name = "h264"
        self.codec = SimpleNamespace(framerate=Fraction(config.fps, 1))
        self.capture = SimpleNamespace(
            backend=(
                "ffmpeg-x11grab"
                if sys.platform.startswith("linux")
                else "ffmpeg-gdigrab"
            )
        )
        self.fallback_reason = ""
        self.capture_age_ms = None
        self.closed = threading.Event()
        self.ready = threading.Event()
        self.packets = queue.Queue(maxsize=1)
        self.error = None
        self.logs = deque(maxlen=8)
        self.container = None
        self._last_packet_at = time.monotonic()
        command = [
            self.path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-copyts",
            "-thread_queue_size",
            "1",
            "-filter_threads",
            str(min(8, os.cpu_count() or 1)),
        ]
        if self.hw_codec == "h264_vaapi":
            command += ["-vaapi_device", "/dev/dri/renderD128"]
        m = self.monitor
        if sys.platform.startswith("linux"):
            if os.environ.get("XDG_SESSION_TYPE") == "wayland":
                raise RuntimeError("硬件采集编码后端当前需要 Xorg")
            command += [
                "-f",
                "x11grab",
                "-framerate",
                str(config.fps),
                "-video_size",
                f"{m['width']}x{m['height']}",
                "-draw_mouse",
                "1",
                "-i",
                f"{os.environ.get('DISPLAY',':0')}+{m['left']},{m['top']}",
            ]
        elif sys.platform == "win32":
            command += [
                "-f",
                "gdigrab",
                "-framerate",
                str(config.fps),
                "-offset_x",
                str(m["left"]),
                "-offset_y",
                str(m["top"]),
                "-video_size",
                f"{m['width']}x{m['height']}",
                "-draw_mouse",
                "1",
                "-i",
                "desktop",
            ]
        else:
            raise RuntimeError("此平台尚未实现硬件采集编码后端")
        base_vf = (
            "format=nv12"
            if self.width == m["width"] and self.height == m["height"]
            else f"scale={self.width}:{self.height}:flags=lanczos+accurate_rnd,format=nv12"
        )
        vf = f"{base_vf},hwupload" if self.hw_codec == "h264_vaapi" else base_vf
        maxrate_mbps = min(100, max(config.bitrate_mbps + 4, int(round(config.bitrate_mbps * 1.35))))
        bufsize_bits = max(2_000_000, config.bitrate_mbps * 1_000_000 // 2)
        gop = str(max(30, config.fps * 2))
        if self.hw_codec == "h264_nvenc":
            enc_flags = [
                "-c:v", "h264_nvenc",
                "-preset", "p4",
                "-tune", "ull",
                "-zerolatency", "1",
                "-delay", "0",
                "-rc-lookahead", "0",
                "-multipass", "qres",
                "-spatial-aq", "1",
                "-slices", "4",
                "-rc", "vbr",
                "-b:v", f"{config.bitrate_mbps}M",
                "-maxrate", f"{maxrate_mbps}M",
                "-bufsize", str(bufsize_bits),
                "-bf", "0",
                "-g", gop,
                "-forced-idr", "1",
            ]
        elif self.hw_codec == "h264_mf":
            enc_flags = [
                "-c:v", "h264_mf",
                "-rate_control", "cbr",
                "-scenario", "display_remoting",
                "-b:v", f"{config.bitrate_mbps}M",
                "-maxrate", f"{maxrate_mbps}M",
                "-bf", "0",
                "-g", gop,
            ]
        else:
            enc_flags = [
                "-c:v", "h264_vaapi",
                "-rc_mode", "VBR",
                "-b:v", f"{config.bitrate_mbps}M",
                "-maxrate", f"{maxrate_mbps}M",
                "-bufsize", str(bufsize_bits),
                "-bf", "0",
                "-g", gop,
            ]
        command += [
            "-an",
            "-vf",
            vf,
            *enc_flags,
            "-fps_mode",
            "passthrough",
            "-enc_time_base",
            "demux",
            "-flush_packets",
            "1",
            "-f",
            "nut",
            "pipe:1",
        ]
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )

        def errors():
            for line in self.process.stderr:
                self.logs.append(line.decode("utf-8", errors="replace").strip())

        threading.Thread(target=errors, name="brioche-nvenc-log", daemon=True).start()
        self.reader = threading.Thread(
            target=self._read, name="brioche-nvenc-stream", daemon=True
        )
        self.reader.start()
        if not self.ready.wait(3.5) or self.error:
            _mark_hw_failed(self.hw_codec, monitor_index)
            self.close()
            raise RuntimeError(f"{self.encoder_name} 采集编码启动失败")

    def _read(self):
        try:
            self.container = av.open(
                self.process.stdout,
                format="nut",
                buffer_size=4096,
                options={"probesize": "4096", "analyzeduration": "0"},
            )
            stream = self.container.streams.video[0]
            for packet in self.container.demux(stream):
                if self.closed.is_set():
                    break
                if not packet.size:
                    continue
                data = annexb_access_unit(
                    bytes(packet), stream.codec_context.extradata, packet.is_keyframe
                )
                stamp = (
                    float(packet.pts * packet.time_base)
                    if packet.pts is not None and packet.time_base
                    else None
                )
                if stamp is not None and abs(time.time() - stamp) > 3600:
                    stamp = None
                while not self.closed.is_set():
                    try:
                        self.packets.put((data, stamp), timeout=0.1)
                        self.ready.set()
                        break
                    except queue.Full:
                        pass
        except Exception:
            if not self.closed.is_set():
                self.error = "硬件视频流中断"
        finally:
            if not self.closed.is_set():
                self.error = self.error or "硬件编码进程已结束"
            self.ready.set()
            if self.container:
                self.container.close()

    def frame(self, force_keyframe=False):
        # Periodic IDRs use a 2-second GOP at the requested frame rate.
        # Do not discard encoded references; bounded pipe/queue backpressure keeps the chain intact.
        start = time.perf_counter()
        if self.closed.is_set():
            raise RuntimeError("硬件编码已停止")
        try:
            item = self.packets.get(timeout=0.5)
        except queue.Empty:
            if self.error:
                raise RuntimeError(self.error)
            if hasattr(self, "process") and self.process.poll() is not None:
                raise RuntimeError(self.error or "硬件编码进程已结束")
            if time.monotonic() - self._last_packet_at > 15.0:
                raise RuntimeError(self.error or "硬件编码取帧超时")
            # Transient stall (e.g. static screen / UAC / mode switch): keep session & heartbeat alive.
            return [], (time.perf_counter() - start) * 1000
        if item is None:
            raise RuntimeError("硬件编码已停止")
        self._last_packet_at = time.monotonic()
        data, stamp = item
        age = time.time() - stamp if stamp is not None else None
        self.capture_age_ms = age * 1000 if age is not None and 0 <= age < 60 else None
        return [data], (time.perf_counter() - start) * 1000

    def interrupt(self):
        self.closed.set()
        if hasattr(self, "process") and self.process.poll() is None:
            self.process.terminate()
        try:
            self.packets.put_nowait(None)
        except queue.Full:
            pass

    def close(self):
        self.interrupt()
        if hasattr(self, "process"):
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=2)
            if (
                hasattr(self, "reader")
                and self.reader is not threading.current_thread()
            ):
                self.reader.join(2)
            for stream in (self.process.stdout, self.process.stderr):
                if stream:
                    stream.close()
