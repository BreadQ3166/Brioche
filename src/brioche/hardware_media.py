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
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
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


def candidate_hardware_encoders(path, monitor_index=1):
    """Return available hardware FFmpeg encoder names in priority order."""
    if not path:
        return []
    out = []
    if not _is_hw_recently_failed("h264_nvenc", monitor_index) and nvenc_available(path):
        out.append("h264_nvenc")
    if sys.platform == "win32":
        if not _is_hw_recently_failed("h264_mf", monitor_index) and mf_available(path):
            out.append("h264_mf")
    elif sys.platform.startswith("linux"):
        if not _is_hw_recently_failed("h264_vaapi", monitor_index) and vaapi_available(path):
            out.append("h264_vaapi")
    return out


def select_hardware_encoder(path, monitor_index=1):
    """Return best available hardware FFmpeg encoder name or None."""
    cands = candidate_hardware_encoders(path, monitor_index=monitor_index)
    return cands[0] if cands else None


def _start_dxgi_capture_process(monitor_index, fps):
    """Try launching `brioche-core capture-raw` for zero-copy DXGI GPU desktop duplication."""
    from .core_engine import find_core_binary

    exe = find_core_binary()
    if not exe or not exe.is_file():
        return None, None
    proc = None
    try:
        proc = subprocess.Popen(
            [
                str(exe),
                "capture-raw",
                "--monitor",
                str(int(monitor_index)),
                "--fps",
                str(int(fps)),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
        )
        line_box = []
        done = threading.Event()

        def read_header():
            try:
                raw = proc.stderr.readline()
                line_box.append(raw.decode("utf-8", errors="replace").strip())
            except Exception:
                pass
            finally:
                done.set()

        threading.Thread(target=read_header, name="brioche-dxgi-hdr", daemon=True).start()
        if not done.wait(2.5) or not line_box or not line_box[0]:
            raise RuntimeError("DXGI 采集头超时")
        import json as _json
        info = _json.loads(line_box[0])
        if not info.get("ready") or int(info.get("width", 0)) < 2 or int(info.get("height", 0)) < 2:
            raise RuntimeError(info.get("error") or "DXGI 采集未就绪")
        return proc, info
    except Exception:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            for s in (proc.stdout, proc.stderr):
                if s:
                    try:
                        s.close()
                    except OSError:
                        pass
        return None, None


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
        self._capture_proc = None
        self._feeder_thread = None
        self._use_annexb_pipe = False
        self.closed = threading.Event()
        self.ready = threading.Event()
        self.packets = queue.Queue(maxsize=1)
        self.error = None
        self.logs = deque(maxlen=8)
        self.container = None
        self._last_packet_at = time.monotonic()

        # On Windows, bypass gdigrab (DPI-unaware & 15fps BitBlt bottleneck) and nut muxer buffering:
        # feed native DXGI GPU duplication (or MSS fallback) rawvideo directly into FFmpeg HW encoder
        # and read zero-overhead Annex-B H.264 access units via PyAV's C h264 parser!
        dxgi_info = None
        if sys.platform == "win32":
            self._use_annexb_pipe = True
            self._capture_proc, dxgi_info = _start_dxgi_capture_process(monitor_index, config.fps)
            if dxgi_info is not None:
                self.monitor = {
                    "left": int(dxgi_info.get("left", self.monitor["left"])),
                    "top": int(dxgi_info.get("top", self.monitor["top"])),
                    "width": int(dxgi_info["width"]),
                    "height": int(dxgi_info["height"]),
                }

        m = self.monitor
        max_w, max_h = RESOLUTIONS[config.resolution]
        if m["height"] > m["width"]:
            max_w, max_h = max_h, max_w
        scale = min(max_w / m["width"], max_h / m["height"], 1.0)
        self.width = max(2, int(m["width"] * scale) // 2 * 2)
        self.height = max(2, int(m["height"] * scale) // 2 * 2)
        label_map = {
            "h264_nvenc": "NVENC · FFmpeg",
            "h264_mf": "MediaFoundation · FFmpeg",
            "h264_vaapi": "VAAPI · FFmpeg",
        }
        self.encoder_name = label_map[self.hw_codec]
        self.codec_name = "h264"
        self.codec = SimpleNamespace(framerate=Fraction(config.fps, 1))
        if sys.platform.startswith("linux"):
            cap_backend = "ffmpeg-x11grab"
        elif self._capture_proc is not None:
            cap_backend = "dxgi-pipe"
        else:
            cap_backend = "mss-pipe"
        self.capture = SimpleNamespace(backend=cap_backend)
        self.fallback_reason = ""
        self.capture_age_ms = None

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
            # Universal MediaFoundation flags compatible with Intel QSV, AMD AMF, and NVIDIA MFTs
            enc_flags = [
                "-c:v", "h264_mf",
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

        if self._use_annexb_pipe:
            command = [
                self.path,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-fflags",
                "nobuffer",
                "-flags",
                "low_delay",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "bgra",
                "-video_size",
                f"{m['width']}x{m['height']}",
                "-framerate",
                str(config.fps),
                "-i",
                "pipe:0",
                "-an",
                "-vf",
                vf,
                *enc_flags,
                "-flush_packets",
                "1",
                "-f",
                "h264",
                "pipe:1",
            ]
            ffmpeg_stdin = self._capture_proc.stdout if self._capture_proc is not None else subprocess.PIPE
        elif sys.platform.startswith("linux"):
            if os.environ.get("XDG_SESSION_TYPE") == "wayland":
                raise RuntimeError("硬件采集编码后端当前需要 Xorg")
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
            ffmpeg_stdin = subprocess.DEVNULL
        else:
            raise RuntimeError("此平台尚未实现硬件采集编码后端")

        self.process = subprocess.Popen(
            command,
            stdin=ffmpeg_stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
        )
        # Close our duplicate handle to DXGI stdout so closing FFmpeg triggers BrokenPipe cleanly
        if self._capture_proc is not None and self._capture_proc.stdout is not None:
            try:
                self._capture_proc.stdout.close()
            except OSError:
                pass
        elif self._use_annexb_pipe:
            self._feeder_thread = threading.Thread(
                target=self._feed_mss_bgra,
                args=(dict(m), int(config.fps)),
                name="brioche-mss-feeder",
                daemon=True,
            )
            self._feeder_thread.start()

        def errors():
            for line in self.process.stderr:
                txt = line.decode("utf-8", errors="replace").strip()
                if txt:
                    self.logs.append(txt)

        threading.Thread(target=errors, name="brioche-nvenc-log", daemon=True).start()
        self.reader = threading.Thread(
            target=self._read_annexb if self._use_annexb_pipe else self._read,
            name="brioche-nvenc-stream",
            daemon=True,
        )
        self.reader.start()
        if not self.ready.wait(3.5) or self.error:
            _mark_hw_failed(self.hw_codec, monitor_index)
            detail = self.logs[-1] if self.logs else (self.error or "首帧超时")
            self.close()
            raise RuntimeError(f"{self.encoder_name} 启动失败：{detail[:120]}")

    def _feed_mss_bgra(self, monitor, fps):
        """Fallback Windows feeder when DXGI is unavailable (e.g. headless/RDP)."""
        import mss

        interval = 1.0 / max(1, fps)
        try:
            with mss.mss() as sct:
                stdin = self.process.stdin
                while not self.closed.is_set() and stdin is not None:
                    t0 = time.monotonic()
                    shot = sct.grab(monitor)
                    stdin.write(shot.bgra)
                    dt = time.monotonic() - t0
                    if dt < interval:
                        self.closed.wait(interval - dt)
        except Exception:
            pass
        finally:
            if self.process and self.process.stdin:
                try:
                    self.process.stdin.close()
                except OSError:
                    pass

    def _read_annexb(self):
        """Read zero-buffer raw Annex-B H.264 stream from FFmpeg pipe:1 via PyAV's C h264 parser."""
        from .h264 import START, nal_units

        parser = av.CodecContext.create("h264", "r")
        sps_pps = []
        try:
            stdout = self.process.stdout
            while not self.closed.is_set():
                chunk = stdout.read(65536)
                if not chunk:
                    break
                for pkt in parser.parse(chunk):
                    raw = bytes(pkt)
                    if not raw:
                        continue
                    units = nal_units(raw)
                    if not units:
                        continue
                    types = {u[0] & 31 for u in units}
                    for u in units:
                        nt = u[0] & 31
                        if nt == 7:
                            sps_pps = [x for x in sps_pps if (x[0] & 31) != 7] + [u]
                        elif nt == 8:
                            sps_pps = [x for x in sps_pps if (x[0] & 31) != 8] + [u]
                    if 5 in types and sps_pps and not ({7, 8} <= types):
                        missing = [u for u in sps_pps if (u[0] & 31) not in types]
                        raw = b"".join(START + u for u in missing) + raw
                    stamp = time.time()
                    while not self.closed.is_set():
                        try:
                            self.packets.put((raw, stamp), timeout=0.1)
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
        if getattr(self, "_capture_proc", None) is not None and self._capture_proc.poll() is None:
            try:
                self._capture_proc.terminate()
            except OSError:
                pass
        if hasattr(self, "process") and self.process.poll() is None:
            self.process.terminate()
        try:
            self.packets.put_nowait(None)
        except queue.Full:
            pass

    def close(self):
        self.interrupt()
        cap_proc = getattr(self, "_capture_proc", None)
        if cap_proc is not None:
            if cap_proc.poll() is None:
                cap_proc.terminate()
                try:
                    cap_proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    cap_proc.kill()
                    cap_proc.wait(timeout=1.5)
            for stream in (cap_proc.stdout, cap_proc.stderr):
                if stream:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self._capture_proc = None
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
            feeder = getattr(self, "_feeder_thread", None)
            if feeder is not None and feeder is not threading.current_thread():
                feeder.join(1.5)
            for stream in (
                getattr(self.process, "stdin", None),
                getattr(self.process, "stdout", None),
                getattr(self.process, "stderr", None),
            ):
                if stream:
                    try:
                        stream.close()
                    except OSError:
                        pass
