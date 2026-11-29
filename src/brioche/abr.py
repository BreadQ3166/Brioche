"""Adaptive Bitrate (ABR) and path-aware stream profiling for Brioche.

Inspired by WebRTC TWCC / Parsec BUD congestion control:
- Path-aware initial caps prevent 16 Mbps streams from choking ~1.6 Mbps public relays.
- AIMD congestion loop monitors host `send_ms` and client `rtt_ms` every second to
  multiplicatively back off bitrate/FPS during congestion and additively recover when clear.
"""

from .protocol import FRAME_RATES, StreamConfig

FPS_LADDER = (15, 20, 30, 60, 90, 120, 144)
RES_ORDER = ("720p", "1080p", "1440p", "native")


def adapt_config_for_path(config, mode, path_label=""):
    """Return a path-appropriate initial StreamConfig without mutating user settings."""
    if mode in ("lan", "loopback"):
        return config
    label = str(path_label or "")
    is_relay = "中继" in label or "relay" in label.lower()
    if is_relay:
        res_idx = RES_ORDER.index(config.resolution) if config.resolution in RES_ORDER else 1
        capped_res = RES_ORDER[min(res_idx, RES_ORDER.index("1080p"))]
        capped_fps = min(config.fps, 30)
        if capped_fps not in FRAME_RATES:
            capped_fps = 30
        capped_bitrate = max(2, min(config.bitrate_mbps, 3))
        return StreamConfig(
            resolution=capped_res,
            fps=capped_fps,
            bitrate_mbps=capped_bitrate,
            match_display=config.match_display,
        )
    # WAN P2P: cap initial burst at 12 Mbps; ABR can maintain smoothly without initial queue bloat
    capped_bitrate = max(2, min(config.bitrate_mbps, 12))
    if capped_bitrate == config.bitrate_mbps:
        return config
    return StreamConfig(
        resolution=config.resolution,
        fps=config.fps,
        bitrate_mbps=capped_bitrate,
        match_display=config.match_display,
    )


class AbrController:
    """AIMD bitrate + dynamic FPS pacing controller driven by send_ms & rtt_ms."""

    def __init__(self, max_mbps, max_fps, min_mbps=1.0, min_fps=15):
        self.max_mbps = max(1.0, float(max_mbps))
        self.min_mbps = max(0.8, min(float(min_mbps), self.max_mbps))
        self.max_fps = max(15, int(max_fps))
        self.min_fps = max(10, min(int(min_fps), self.max_fps))
        self.target_mbps = self.max_mbps
        self.effective_fps = self.max_fps
        self.state = "optimal"
        self._clear_streak = 0
        self._applied_mbps = self.max_mbps

    def _step_fps_down(self):
        lower = [f for f in FPS_LADDER if self.min_fps <= f < self.effective_fps]
        if lower:
            self.effective_fps = lower[-1]

    def _step_fps_up(self):
        higher = [f for f in FPS_LADDER if self.effective_fps < f <= self.max_fps]
        if higher:
            self.effective_fps = higher[0]

    def observe(self, avg_send_ms, max_send_ms=0.0, rtt_ms=None):
        """Update bitrate & FPS targets once per reporting interval (~1s).

        Returns (bitrate_changed: bool, target_bps: int, effective_fps: int).
        """
        avg_s = max(0.0, float(avg_send_ms or 0.0))
        max_s = max(avg_s, float(max_send_ms or 0.0))
        rtt = float(rtt_ms) if rtt_ms is not None else None

        severe_congestion = avg_s >= 35.0 or max_s >= 90.0
        mild_congestion = (
            avg_s >= 18.0
            or max_s >= 55.0
            or (rtt is not None and rtt >= 160.0 and avg_s >= 8.0)
        )
        clear = avg_s <= 6.0 and max_s <= 20.0 and (rtt is None or rtt <= 90.0)

        if severe_congestion or mild_congestion:
            self._clear_streak = 0
            factor = 0.65 if severe_congestion else 0.78
            self.target_mbps = max(self.min_mbps, round(self.target_mbps * factor, 1))
            if severe_congestion or self.target_mbps <= max(self.min_mbps * 1.6, 2.5):
                self._step_fps_down()
            self.state = "congested"
        elif clear:
            self._clear_streak += 1
            if self._clear_streak >= 4 and (
                self.target_mbps < self.max_mbps or self.effective_fps < self.max_fps
            ):
                step = max(0.5, round(self.max_mbps * 0.12, 1))
                self.target_mbps = min(self.max_mbps, round(self.target_mbps + step, 1))
                if self.target_mbps >= self.max_mbps * 0.6:
                    self._step_fps_up()
                self._clear_streak = 2
            self.state = (
                "optimal"
                if self.target_mbps >= self.max_mbps - 0.1 and self.effective_fps >= self.max_fps
                else "recovering"
            )
        else:
            self._clear_streak = 0
            self.state = (
                "optimal"
                if self.target_mbps >= self.max_mbps - 0.1 and self.effective_fps >= self.max_fps
                else "adapting"
            )

        # Only trigger encoder reconfiguration when target shifts meaningfully (>= 15%)
        delta_ratio = abs(self.target_mbps - self._applied_mbps) / max(0.5, self._applied_mbps)
        bitrate_changed = delta_ratio >= 0.15 or (
            self.target_mbps == self.max_mbps and self._applied_mbps < self.max_mbps
        )
        if bitrate_changed:
            self._applied_mbps = self.target_mbps
        return bitrate_changed, int(round(self.target_mbps * 1_000_000)), self.effective_fps

    def stats_payload(self):
        return {
            "abr_mbps": round(self.target_mbps, 1),
            "abr_fps": int(self.effective_fps),
            "abr_state": self.state,
        }
