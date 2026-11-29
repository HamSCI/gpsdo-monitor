"""Original Leo Bodnar GPSDO, 1dd2:2210 ("GPS Reference Clock"): read-only.

Report-9 bytes are the real ones read from KPH2's unit; the status-report
prefix is the real one too.  The NMEA that follows is synthetic and carries
a grid-square CENTRE (EM38: 38.5 N, 93.0 W), never a station's position.

The frozen-stream tests reproduce what KPH2 showed: ~420 reads/s, every
one byte-identical, the RMC time stuck at 03:54:02 hours after the fact,
while byte 1 still said "locked".
"""
from __future__ import annotations

from unittest.mock import patch

from gpsdo_monitor import service
from gpsdo_monitor.discovery import match
from gpsdo_monitor.health import classify
from gpsdo_monitor.hid_xport import PIDS, HidCandidate
from gpsdo_monitor.models.lbe_2210 import (
    STREAM_STALE_SEC,
    Lbe2210,
    decode_config,
)
from gpsdo_monitor.models.registry import REGISTRY
from gpsdo_monitor.schema import PpsStudy

REPORT9 = bytes.fromhex(
    "03 03 18 73 01 00 00 00 06 17 15 00 01 25 00 00 25 00 00 00 09 32 00 01"
    " 00 00 00 40 0d 03 00 00 00 00 00 d9 0c fe 47 ff ff 3c b1 02 c0 c0 00"
).ljust(60, b"\x00")

# Real first 29 bytes of an interrupt-IN status report from the same unit.
REAL_STATUS_PREFIX = bytes.fromhex(
    "00 0c 00 62 05 01 02 00 06 24 32 5b b5 62 05 00 02 00 06 3e 4b 70 24 47"
    " 4e 52 4d 43 2c"
)

FLAGS_LOCKED = 0x0C          # bits 2-3 set (meaning unknown), bits 0/1 clear


def _cs(body: str) -> str:
    ck = 0
    for ch in body.encode():
        ck ^= ch
    return f"${body}*{ck:02X}\r\n"


def _rmc(t: str, status: str = "A") -> str:
    return _cs(f"GNRMC,{t},{status},3830.00000,N,09300.00000,W,0.010,,291126,,,A")


def _gga(t: str) -> str:
    return _cs(f"GNGGA,{t},3830.00000,N,09300.00000,W,1,09,0.90,250.0,M,-30.0,M,,")


def _reports(stream: bytes, *, lol: int = 0, flags: int = FLAGS_LOCKED) -> list[bytes]:
    """Chop a u-blox byte stream into 64-byte status reports."""
    out = []
    for i in range(0, len(stream), 61):
        chunk = stream[i:i + 61].ljust(61, b"\x00")
        out.append(bytes([lol, flags, 0x00]) + chunk)
    return out


class _Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class _FakeHid:
    """Interrupt-IN reads come from `reports`; each read advances the clock.

    Once the list runs out the last report repeats, as KPH2's did."""

    def __init__(self, reports: list[bytes], clock: _Clock, *,
                 path: bytes = b"/dev/hidraw-2210", step: float = 0.25,
                 config_reply: bytes = REPORT9) -> None:
        self.reports = list(reports)
        self.clock = clock
        self.step = step
        self.path = path
        self.feature_reads: list[tuple[int, int]] = []
        self.writes: list[tuple[int, bytes]] = []
        self._last = self.reports[-1] if self.reports else b""
        self.config_reply = config_reply

    def feature_get_raw(self, report_id: int, length: int) -> bytes:
        self.feature_reads.append((report_id, length))
        assert report_id == 9
        # The real unit (KPH2, cython-hidapi/libusb, 2026-11-29) answers
        # get_feature_report(9, 61) with 60 bytes and NO leading 0x09.
        return self.config_reply[:length]

    def feature_set(self, report_id: int, payload: bytes) -> None:   # pragma: no cover
        self.writes.append((report_id, payload))

    def read(self, length: int, timeout_ms: int | None = None) -> bytes:
        self.clock.t += self.step
        if self.reports:
            self._last = self.reports.pop(0)
        return self._last

    def close(self) -> None:
        pass


def _model(reports, clock, **kw) -> Lbe2210:
    m = Lbe2210(_FakeHid(reports, clock, **kw))
    m._monotonic = clock
    Lbe2210.forget_streams()
    return m


def _live_stream(start_s: int, n: int) -> bytes:
    s = b""
    for k in range(n):
        t = f"0354{start_s + k:02d}.00"
        s += _rmc(t).encode() + _gga(t).encode()
    return s


# --- report 9 -----------------------------------------------------------


def test_report9_decodes_real_bytes():
    c = decode_config(REPORT9)
    assert c.out1_enabled and c.out2_enabled
    assert c.drive_ma == 32
    assert c.fin_hz == 95_000
    assert (c.n3, c.n2_hs, c.n2_ls, c.n1_hs, c.nc1_ls, c.nc2_ls) == (1, 10, 5400, 5, 38, 38)
    assert c.bwsel == 9 and c.skew == 0
    assert c.fosc_hz == 5_130_000_000
    assert c.out1_hz == 27_000_000 and c.out2_hz == 27_000_000


def test_report9_enable_bits_are_per_output():
    buf = bytearray(REPORT9)
    buf[0] = 0x02
    c = decode_config(bytes(buf))
    assert (c.out1_enabled, c.out2_enabled) == (False, True)


def test_report9_zero_divider_reads_as_zero_hz():
    c = decode_config(bytes(60))
    assert c.out1_hz == 0 and c.out2_hz == 0


def test_get_status_reports_outputs_from_report9():
    clock = _Clock()
    m = _model(_reports(_live_stream(0, 5)), clock)
    raw = m.get_status()
    assert m.hid.feature_reads[0][0] == 9
    o = raw.outputs
    assert o.out1_hz == 27_000_000 and o.out2_hz == 27_000_000
    assert o.drive_ma == 32
    assert o.out1_power == "normal" and o.out2_power == "normal"
    assert raw.health.outputs_enabled is True
    assert raw.extras["out1_enabled"] is True and raw.extras["out2_enabled"] is True
    assert m.hid.writes == []          # read-only driver


# --- status flags -------------------------------------------------------


def test_real_status_prefix_reads_both_locked():
    from gpsdo_monitor.models.lbe_2210 import decode_status
    st = decode_status(REAL_STATUS_PREFIX.ljust(64, b"\x00"))
    assert st.loss_of_lock_count == 0
    assert st.gps_locked is True and st.pll_locked is True
    assert st.flags_raw == 0x0C
    assert st.stream == REAL_STATUS_PREFIX[3:].ljust(61, b"\x00")


def test_unlock_bits_are_set_means_unlocked():
    from gpsdo_monitor.models.lbe_2210 import decode_status
    st = decode_status(bytes([3, 0x0F, 0]) + bytes(61))
    assert st.loss_of_lock_count == 3
    assert st.gps_locked is False and st.pll_locked is False
    st = decode_status(bytes([0, 0x0E, 0]) + bytes(61))
    assert st.gps_locked is True and st.pll_locked is False


def test_live_stream_is_fresh_and_locked():
    clock = _Clock()
    m = _model(_reports(_live_stream(0, 5)), clock)
    raw = m.get_status()
    h = raw.health
    assert h.pll_locked is True and h.gps_locked is True
    assert h.signal_loss_count == 0
    assert h.fix_age_sec is not None and h.fix_age_sec < 3.0
    assert h.sats_used == 9
    assert abs(h.latitude - 38.5) < 1e-9 and abs(h.longitude + 93.0) < 1e-9
    assert raw.extras["stream_stale"] is False
    assert raw.extras["status_flags_raw"] == 0x0C
    a, reason = classify(h, PpsStudy(), probe_age_sec=0, probe_interval_sec=10,
                         pps_expected=False)
    assert a == "A1", reason


def test_flags_unlocked_on_a_live_stream():
    clock = _Clock()
    m = _model(_reports(_live_stream(0, 5), lol=2, flags=0x0E), clock)
    h = m.get_status().health
    assert h.pll_locked is False and h.gps_locked is True
    assert h.signal_loss_count == 2


# --- staleness ----------------------------------------------------------


def test_frozen_stream_is_stale_even_though_byte1_says_locked():
    """KPH2: every read byte-identical, RMC time stuck, bits say locked."""
    clock = _Clock()
    frozen = _reports(_rmc("035402.00").encode())[0]
    m = _model([frozen], clock)
    raw = m.get_status()
    h = raw.health
    assert raw.extras["stream_stale"] is True
    assert h.pll_locked is False          # Mini convention: unknown reads as not locked
    assert h.gps_locked is None
    assert h.latitude is None and h.longitude is None
    assert any("2210" in a or "stale" in a for a in raw.extras["advisories"])
    a, _ = classify(h, PpsStudy(), probe_age_sec=0, probe_interval_sec=10,
                    pps_expected=False)
    assert a == "A0"


def test_identical_reports_across_probes_go_stale_after_threshold():
    """A device whose stream advanced once, then froze: later probes see the
    same report, and after STREAM_STALE_SEC it is stale."""
    clock = _Clock()
    reports = _reports(_live_stream(0, 5))
    m = _model(reports, clock)
    assert m.get_status().extras["stream_stale"] is False
    # New probe (the service opens per tick); same device path; the stream
    # now repeats its last report forever.
    last = reports[-1]
    clock.t += STREAM_STALE_SEC + 1
    m2 = Lbe2210(_FakeHid([last], clock))
    m2._monotonic = clock
    raw = m2.get_status()
    assert raw.extras["stream_stale"] is True
    assert raw.health.pll_locked is False and raw.health.gps_locked is None
    assert raw.health.fix_age_sec > STREAM_STALE_SEC


def test_rmc_time_that_stops_advancing_is_stale():
    """Reports keep changing (so the identical-report rule alone would pass)
    but the NMEA time repeats: nothing new is coming out of the receiver."""
    clock = _Clock()
    s = (_rmc("035402.00").encode() + _gga("035402.00").encode()) * 12
    reports = _reports(s)
    assert len(set(reports)) > 1
    m = _model(reports, clock)
    raw = m.get_status()
    assert raw.extras["stream_stale"] is True
    assert raw.health.gps_locked is None


def test_advancing_rmc_across_probes_stays_fresh():
    clock = _Clock()
    m = _model(_reports(_live_stream(0, 5)), clock)
    assert m.get_status().extras["stream_stale"] is False
    clock.t += 7.0
    m2 = Lbe2210(_FakeHid(_reports(_live_stream(20, 5)), clock))
    m2._monotonic = clock
    raw = m2.get_status()
    assert raw.extras["stream_stale"] is False
    assert raw.health.pll_locked is True and raw.health.gps_locked is True


def test_no_reports_at_all_is_stale():
    clock = _Clock()
    m = _model([], clock)
    m.hid._last = b""
    raw = m.get_status()
    assert raw.extras["stream_stale"] is True
    assert raw.health.gps_locked is None and raw.health.pll_locked is False


# --- registration / discovery -------------------------------------------


def test_pid_registered():
    assert PIDS[0x2210] == "lbe-2210"
    assert REGISTRY[0x2210] is Lbe2210
    assert Lbe2210.capabilities.has_drive_ma is False     # no attach-time write
    assert Lbe2210.capabilities.has_ubx_hid is False      # no Mini reader thread


def test_discovery_picks_the_2210():
    c = HidCandidate(path=b"/dev/hidraw0", vid=0x1DD2, pid=0x2210, serial="G40328",
                     product="GPS Reference Clock", manufacturer="Leo Bodnar")
    with patch("gpsdo_monitor.discovery.enumerate_lbe", return_value=[c]):
        r = match([])
    assert r.ok and r.matched[0][1].model == "lbe-2210"
    with patch("gpsdo_monitor.models.registry.HidDevice") as hd:
        from gpsdo_monitor.models.registry import open_model
        assert isinstance(open_model(c), Lbe2210)
        hd.assert_called_once_with(b"/dev/hidraw0")


def test_service_publishes_model_advisories():
    """The stale reason reaches the published report's `advisories`."""
    from gpsdo_monitor.config import Config, DeclaredDevice
    clock = _Clock()
    frozen = _reports(_rmc("035402.00").encode())[0]
    raw = _model([frozen], clock).get_status()
    w = service.DeviceWorker(
        candidate=HidCandidate(path=b"/dev/hidraw0", vid=0x1DD2, pid=0x2210,
                               serial="G40328", product="", manufacturer=""),
        declared=DeclaredDevice(serial="G40328"), cfg=Config())
    rep = w._assemble(raw, host="h", now=0.0, probe_age_sec=0.0)
    assert rep.a_level_hint == "A0"
    assert rep.advisories == raw.extras["advisories"] and rep.advisories


# ── report 9 as the real unit returns it ────────────────────────────────────

def test_real_60_byte_unnumbered_reply_decodes():
    """KPH2's G41043: get_feature_report(9, 61) -> 60 bytes, payload at [0]."""
    clock = _Clock()
    m = _model(_reports(_live_stream(0, 5)), clock, config_reply=REPORT9)
    m.get_status()                       # no short-read error
    cfg = m._read_config()
    assert len(cfg) == 60 and cfg[0] == 0x03


def test_a_numbered_61_byte_reply_is_stripped():
    clock = _Clock()
    m = _model(_reports(_live_stream(0, 5)), clock, config_reply=bytes([9]) + REPORT9)
    assert m._read_config() == REPORT9


def test_hid_feature_get_raw_does_not_insist_on_the_asked_length():
    from gpsdo_monitor.hid_xport import HidDevice
    dev = HidDevice.__new__(HidDevice)
    dev._d = type("D", (), {"get_feature_report": lambda self, rid, n: list(REPORT9)})()
    assert dev.feature_get_raw(9, 61) == REPORT9
