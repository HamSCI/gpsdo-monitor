"""Original Leo Bodnar GPSDO ("GPS Reference Clock", 1dd2:2210): READ-ONLY.

The dual-output predecessor of the 142x family (KJ6MKI's G40328, KPH2).
Implemented from a description of the protocol as probed on a real unit;
the open-source tools for it (hamarituc/lbgpsdo, simontheu/lb-gps-linux)
are GPL-3 and no code is taken from them.

Config: HID Feature report 9, 60 data bytes.  hidapi returns the report
number first on a numbered report; it is stripped, so buf[0] here is the
first DATA byte.  Multi-byte fields are 24-bit little-endian.

  offset  field
  0       output enable bits (0x01 OUT1, 0x02 OUT2)
  1       drive index 0..3 = 8/16/24/32 mA
  2..4    fin (Hz)
  5..7    N3 - 1
  8       N2_HS - 4
  9..11   N2_LS - 1
  12      N1_HS - 4
  13..15  NC1_LS - 1
  16..18  NC2_LS - 1
  19      skew
  20      bwsel
  21..59  not decoded -- kept as raw_trailing_hex

  fosc = fin * N2_HS * N2_LS / N3;  outN = fosc / (N1_HS * NCn_LS)

Status: interrupt-IN input report, 64 bytes, no report ID.

  0       loss-of-lock count
  1       bit0 SET = satellite UNLOCKED, bit1 SET = PLL UNLOCKED; bits 2-3
          are seen set and their meaning is unknown -- reported raw only
  2       0x00
  3..63   raw u-blox output (UBX and NMEA, in fragments)

⛔ Byte 1 alone is not trusted.  KPH2's unit returned ~420 reads/s, every
one byte-identical, with the RMC time stuck at 03:54:02 hours after the
fact, while byte 1 still said "locked".  So get_status() samples the
stream and calls it STALE -- and then reports nothing as locked -- when
either

  (a) the NMEA time (RMC or GGA) has not advanced for STREAM_STALE_SEC,
      or was never seen to advance at all; or
  (b) the status report has been byte-identical for STREAM_STALE_SEC.

STREAM_STALE_SEC is the Mini's SNAPSHOT_STALE_SEC (15 s): the age past
which that driver reads a snapshot as "saw nothing".  The service opens
the device afresh every probe tick, so the stream history that (b) and
the fix age need is kept per device path across opens (_StreamTracker).

The device accepts writes (SET_FEATURE report 0); this driver sends none.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import ClassVar

from gpsdo_monitor import nmea
from gpsdo_monitor.models.base import Capabilities, GpsdoModel, RawStatus
from gpsdo_monitor.models.lbe_mini import SNAPSHOT_STALE_SEC
from gpsdo_monitor.schema import Health, Outputs

log = logging.getLogger(__name__)

CONFIG_REPORT_ID = 9
CONFIG_REPORT_SIZE = 60
STATUS_REPORT_SIZE = 64

OUT1_EN_BIT = 0x01
OUT2_EN_BIT = 0x02
SAT_UNLOCKED_BIT = 0x01
PLL_UNLOCKED_BIT = 0x02

STREAM_STALE_SEC = SNAPSHOT_STALE_SEC
READ_TIMEOUT_MS = 50
_LINE_BUF_MAX = 512          # longer than any NMEA sentence; anything more is junk


def _u24(buf: bytes, off: int) -> int:
    return buf[off] | (buf[off + 1] << 8) | (buf[off + 2] << 16)


@dataclass(frozen=True)
class Config2210:
    out1_enabled: bool
    out2_enabled: bool
    drive_ma: int
    fin_hz: int
    n3: int
    n2_hs: int
    n2_ls: int
    n1_hs: int
    nc1_ls: int
    nc2_ls: int
    skew: int
    bwsel: int

    @property
    def fosc_hz(self) -> int:
        return self.fin_hz * self.n2_hs * self.n2_ls // self.n3 if self.n3 else 0

    def _out(self, nc: int) -> int:
        den = self.n3 * self.n1_hs * nc
        return self.fin_hz * self.n2_hs * self.n2_ls // den if den else 0

    @property
    def out1_hz(self) -> int:
        return self._out(self.nc1_ls)

    @property
    def out2_hz(self) -> int:
        return self._out(self.nc2_ls)


def decode_config(buf: bytes) -> Config2210:
    """Decode report 9's data bytes (report number already stripped).

    A blank report has fin 0, so the frequencies read 0 rather than
    raising, as the Mini's parser does."""
    if len(buf) < 21:
        raise ValueError(f"report 9 too short: {len(buf)} bytes")
    return Config2210(
        out1_enabled=bool(buf[0] & OUT1_EN_BIT),
        out2_enabled=bool(buf[0] & OUT2_EN_BIT),
        drive_ma=((buf[1] & 0x03) + 1) * 8,
        fin_hz=_u24(buf, 2),
        n3=_u24(buf, 5) + 1,
        n2_hs=buf[8] + 4,
        n2_ls=_u24(buf, 9) + 1,
        n1_hs=buf[12] + 4,
        nc1_ls=_u24(buf, 13) + 1,
        nc2_ls=_u24(buf, 16) + 1,
        skew=buf[19],
        bwsel=buf[20],
    )


@dataclass(frozen=True)
class Status2210:
    loss_of_lock_count: int
    flags_raw: int
    stream: bytes

    @property
    def gps_locked(self) -> bool:
        return not (self.flags_raw & SAT_UNLOCKED_BIT)

    @property
    def pll_locked(self) -> bool:
        return not (self.flags_raw & PLL_UNLOCKED_BIT)


def decode_status(raw: bytes) -> Status2210 | None:
    if len(raw) < 3:
        return None
    return Status2210(loss_of_lock_count=raw[0], flags_raw=raw[1],
                      stream=bytes(raw[3:]))


@dataclass
class _StreamTracker:
    """Everything one device's stream has shown, across opens."""

    last_report: bytes | None = None
    last_report_mono: float | None = None     # newest read of any report
    report_since_mono: float | None = None    # when last_report's content first appeared
    status: Status2210 | None = None
    line_buf: bytearray = field(default_factory=bytearray)
    nmea: nmea.NmeaState = field(default_factory=nmea.NmeaState)
    rmc_status: str | None = None
    time_key: str | None = None
    time_since_mono: float | None = None      # when time_key first appeared
    time_advanced: bool = False               # seen at least one change of time

    def ingest(self, raw: bytes, now: float) -> None:
        st = decode_status(raw)
        if st is None:
            return
        self.last_report_mono = now
        if raw == self.last_report:
            # A repeat carries nothing new.  Feeding it to the line
            # assembler would splice the same fragment in again.
            return
        self.last_report = bytes(raw)
        self.report_since_mono = now
        self.status = st
        self._feed_stream(st.stream, now)

    def _feed_stream(self, data: bytes, now: float) -> None:
        buf = self.line_buf
        buf += data
        while True:
            start = buf.find(b"$")
            if start < 0:
                buf.clear()
                return
            nl = buf.find(b"\n", start)
            if nl < 0:
                del buf[:start]
                if len(buf) > _LINE_BUF_MAX:
                    buf.clear()
                return
            line = bytes(buf[start:nl]).strip()
            del buf[:nl + 1]
            try:
                text = line.decode("ascii")
            except UnicodeDecodeError:
                continue
            # The stream interleaves binary UBX; only checksummed
            # sentences count.
            if "*" not in text or not nmea.checksum_ok(text):
                continue
            self._sentence(text, now)

    def _sentence(self, text: str, now: float) -> None:
        nmea.feed(self.nmea, text)
        fields = text[1:text.index("*")].split(",")
        kind = fields[0][2:]
        if kind not in ("RMC", "GGA") or len(fields) < 2 or not fields[1]:
            return
        if kind == "RMC" and len(fields) > 2:
            self.rmc_status = fields[2]
        key = fields[1]
        if key != self.time_key:
            if self.time_key is not None:
                self.time_advanced = True
            self.time_key = key
            self.time_since_mono = now

    def stale_reasons(self, now: float) -> list[str]:
        if self.last_report_mono is None:
            return ["no status report from the device"]
        out = []
        if (self.report_since_mono is not None
                and now - self.report_since_mono > STREAM_STALE_SEC):
            out.append(f"status report byte-identical for "
                       f"{now - self.report_since_mono:.0f} s")
        if self.time_since_mono is None:
            out.append("no NMEA time (RMC/GGA) in the stream")
        elif not self.time_advanced:
            out.append(f"NMEA time {self.time_key} not seen to advance")
        elif now - self.time_since_mono > STREAM_STALE_SEC:
            out.append(f"NMEA time stuck at {self.time_key} for "
                       f"{now - self.time_since_mono:.0f} s")
        return out

    def fix_age_sec(self, now: float) -> float | None:
        if self.time_since_mono is None:
            return None
        return max(0.0, now - self.time_since_mono)


class Lbe2210(GpsdoModel):
    name = "lbe-2210"
    pid = 0x2210
    # Read-only: every capability that implies a write stays False, so
    # neither the CLI nor the service's attach-time drive assert touch it.
    capabilities = Capabilities(has_out2=True)

    # Sampling window per get_status(); at 1 Hz NMEA a live receiver shows
    # its time advancing two or three times in it.
    nav_sample_sec: float = 3.0

    # Per device path, across opens (the service reopens every tick).
    _streams: ClassVar[dict[object, _StreamTracker]] = {}

    def __init__(self, hid) -> None:
        super().__init__(hid)
        self._monotonic: Callable[[], float] = time.monotonic

    @classmethod
    def forget_streams(cls) -> None:
        cls._streams.clear()

    def _tracker(self) -> _StreamTracker:
        key = getattr(self.hid, "path", None) or id(self.hid)
        t = self._streams.get(key)
        if t is None:
            t = self._streams[key] = _StreamTracker()
        return t

    def _read_config(self) -> bytes:
        # Ask for 61 (room for a report number); the real unit answers 60
        # bytes, unnumbered, payload at [0] (KPH2 G41043, cython-hidapi on
        # libusb, 2026-11-29).  Strip a number only when one is there: a
        # 61-byte reply starting 0x09 (byte 0 of the payload is the output-
        # enable bits, 0..3, so it is never 0x09).
        buf = self.hid.feature_get_raw(CONFIG_REPORT_ID, CONFIG_REPORT_SIZE + 1)
        if len(buf) == CONFIG_REPORT_SIZE + 1 and buf[0] == CONFIG_REPORT_ID:
            buf = buf[1:]
        if len(buf) < CONFIG_REPORT_SIZE:
            raise OSError(f"report 9: got {len(buf)} bytes, expected {CONFIG_REPORT_SIZE}")
        return bytes(buf[:CONFIG_REPORT_SIZE])

    def _sample(self, tracker: _StreamTracker) -> None:
        deadline = self._monotonic() + self.nav_sample_sec
        while self._monotonic() < deadline:
            raw = self.hid.read(STATUS_REPORT_SIZE, timeout_ms=READ_TIMEOUT_MS)
            if raw:
                tracker.ingest(raw, self._monotonic())

    def get_status(self) -> RawStatus:
        cfg_buf = self._read_config()
        cfg = decode_config(cfg_buf)
        tracker = self._tracker()
        self._sample(tracker)
        now = self._monotonic()
        reasons = tracker.stale_reasons(now)
        stale = bool(reasons)
        st = tracker.status
        ns = tracker.nmea

        extras: dict[str, object] = {
            "out1_enabled": cfg.out1_enabled,
            "out2_enabled": cfg.out2_enabled,
            "pll_config": {
                "fin_hz": cfg.fin_hz, "n3": cfg.n3, "n2_hs": cfg.n2_hs,
                "n2_ls": cfg.n2_ls, "n1_hs": cfg.n1_hs, "nc1_ls": cfg.nc1_ls,
                "nc2_ls": cfg.nc2_ls, "skew": cfg.skew, "bwsel": cfg.bwsel,
            },
            "status_flags_raw": st.flags_raw if st is not None else None,
            "stream_stale": stale,
            "advisories": [],
        }
        if stale:
            msg = ("lbe-2210 status stream stale (" + "; ".join(reasons)
                   + "): lock bits not trusted")
            extras["advisories"] = [msg]
            log.debug("%s", msg)
            # Same reading as the Mini's stale snapshot: PLL unknown reads
            # as not locked, GPS as unknown, and no fix, sats or position.
            health = Health(
                pll_locked=False,
                outputs_enabled=cfg.out1_enabled and cfg.out2_enabled,
                fix_age_sec=tracker.fix_age_sec(now),
                antenna_ok=None,
                signal_loss_count=None,
                gps_locked=None,
            )
        else:
            assert st is not None
            have_pos = st.gps_locked and tracker.rmc_status != "V"
            health = Health(
                pll_locked=st.pll_locked,
                outputs_enabled=cfg.out1_enabled and cfg.out2_enabled,
                gps_fix=ns.gps_fix,
                sats_used=ns.sats_used,
                fix_age_sec=tracker.fix_age_sec(now),
                latitude=ns.latitude if have_pos else None,
                longitude=ns.longitude if have_pos else None,
                altitude_m=ns.altitude_m if have_pos else None,
                antenna_ok=None,
                signal_loss_count=st.loss_of_lock_count,
                gps_locked=st.gps_locked,
            )
        power = "low" if cfg.drive_ma <= 8 else "normal"
        outputs = Outputs(
            out1_hz=cfg.out1_hz,
            out1_power=power,
            out2_hz=cfg.out2_hz,
            out2_power=power,
            pps_enabled=None,
            drive_ma=cfg.drive_ma,
        )
        return RawStatus(
            health=health,
            outputs=outputs,
            firmware=None,
            firmware_source="unavailable",
            raw_trailing_hex=cfg_buf[21:].hex(" "),
            extras=extras,
        )
