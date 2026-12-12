"""Discovery + disambiguation tests (HID enumeration mocked)."""
from unittest.mock import patch

from gpsdo_monitor.discovery import DeclaredDevice, match
from gpsdo_monitor.hid_xport import HidCandidate


def _cand(serial: str, pid: int = 0x2444, path: bytes = b"/dev/hidraw2") -> HidCandidate:
    return HidCandidate(path=path, vid=0x1DD2, pid=pid, serial=serial,
                        product="LBE-1421", manufacturer="Leo Bodnar Electronics")


def test_singleton_autodetect():
    with patch("gpsdo_monitor.discovery.enumerate_lbe", return_value=[_cand("ABC")]):
        r = match([])
    assert r.ok
    assert len(r.matched) == 1
    assert r.matched[0][1].serial == "ABC"


def test_zero_devices_is_error():
    with patch("gpsdo_monitor.discovery.enumerate_lbe", return_value=[]):
        r = match([])
    assert not r.ok


def test_refuses_to_guess_when_multiple_present_and_none_declared():
    devs = [_cand("ABC"), _cand("XYZ", pid=0x2443, path=b"/dev/hidraw3")]
    with patch("gpsdo_monitor.discovery.enumerate_lbe", return_value=devs):
        r = match([])
    assert not r.ok
    assert "cannot disambiguate" in r.errors[0]


def test_declared_matches_by_serial():
    devs = [_cand("ABC"), _cand("XYZ", pid=0x2443, path=b"/dev/hidraw3")]
    declared = [DeclaredDevice(serial="XYZ", governs=("radiod:aux",))]
    with patch("gpsdo_monitor.discovery.enumerate_lbe", return_value=devs):
        r = match(declared)
    assert r.ok
    assert len(r.matched) == 1
    assert r.matched[0][1].serial == "XYZ"
    assert r.matched[0][0].governs == ("radiod:aux",)
    # ABC is unclaimed; not an error but surfaced
    assert len(r.unclaimed_present) == 1


def test_serial_match_is_case_insensitive():
    devs = [_cand("abc")]
    declared = [DeclaredDevice(serial="ABC")]
    with patch("gpsdo_monitor.discovery.enumerate_lbe", return_value=devs):
        r = match(declared)
    assert r.ok
    assert len(r.matched) == 1


def test_unmatched_declared_entry_is_reported():
    devs = [_cand("ABC")]
    declared = [DeclaredDevice(serial="DOES-NOT-EXIST")]
    with patch("gpsdo_monitor.discovery.enumerate_lbe", return_value=devs):
        r = match(declared)
    assert len(r.matched) == 0
    assert len(r.unmatched_declared) == 1


# --- Case A governs the host's only radiod (2026-12-12) ---------------------------

def _confs(tmp_path, *ids):
    for i in ids:
        (tmp_path / f"radiod@{i}.conf").write_text("[global]\n")
    return str(tmp_path)


def test_singleton_governs_the_hosts_only_radiod(tmp_path):
    with patch("gpsdo_monitor.discovery.enumerate_lbe", return_value=[_cand("ABC")]):
        r = match([], radiod_conf_dir=_confs(tmp_path, "AC0G-B4"))
    assert r.matched[0][0].governs == ("radiod:AC0G-B4",)


def test_singleton_with_two_radiods_declares_none(tmp_path):
    # One GPSDO need not drive both RX888s: naming both could call a crystal A1.
    with patch("gpsdo_monitor.discovery.enumerate_lbe", return_value=[_cand("ABC")]):
        r = match([], radiod_conf_dir=_confs(tmp_path, "b1-a", "b1-b"))
    assert r.matched[0][0].governs == ()


def test_singleton_with_no_radiod_declares_none(tmp_path):
    with patch("gpsdo_monitor.discovery.enumerate_lbe", return_value=[_cand("ABC")]):
        r = match([], radiod_conf_dir=_confs(tmp_path))
    assert r.matched[0][0].governs == ()


def test_missing_conf_dir_declares_none(tmp_path):
    with patch("gpsdo_monitor.discovery.enumerate_lbe", return_value=[_cand("ABC")]):
        r = match([], radiod_conf_dir=str(tmp_path / "absent"))
    assert r.matched[0][0].governs == ()


def test_declared_entries_are_never_rewritten(tmp_path):
    d = DeclaredDevice(serial="ABC", governs=())
    with patch("gpsdo_monitor.discovery.enumerate_lbe", return_value=[_cand("ABC")]):
        r = match([d], radiod_conf_dir=_confs(tmp_path, "AC0G-B4"))
    assert r.matched[0][0].governs == ()


def test_conf_d_directories_are_not_radiods(tmp_path):
    (tmp_path / "radiod@AC0G-B4.conf.d").mkdir()
    with patch("gpsdo_monitor.discovery.enumerate_lbe", return_value=[_cand("ABC")]):
        r = match([], radiod_conf_dir=_confs(tmp_path, "AC0G-B4"))
    assert r.matched[0][0].governs == ("radiod:AC0G-B4",)


def test_two_radiod_warning_is_logged_once(tmp_path, caplog):
    from gpsdo_monitor import discovery
    discovery._WARNED.clear()
    d = _confs(tmp_path, "b1-a", "b1-b")
    with patch("gpsdo_monitor.discovery.enumerate_lbe", return_value=[_cand("ABC")]):
        with caplog.at_level("WARNING"):
            match([], radiod_conf_dir=d)
            match([], radiod_conf_dir=d)
    assert sum("declaring none" in r.message for r in caplog.records) == 1
