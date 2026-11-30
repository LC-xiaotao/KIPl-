"""Measured-TDR pipeline checked against independent transmission-line ABCD models."""

from dataclasses import replace
import json

import numpy as np
import pytest

from kipi.core.model.touchstone import write
from kipi.si.channel import Channel, Section
from kipi.si.measurement import Conditions, compare, read_measurement


def channel(second=75., stub=False):
    sections = [Section(0, 1, (0, 0), (60, 0), 3, 50., .4),
                Section(1, 2, (60, 0), (90, 0), 3, second, .2)]
    if stub:
        sections.append(Section(1, 3, (60, 0), (60, 90), 3, 50., .6))
    return Channel(sections, 2)


def fixture(path, second=75., stub=False, delay=0., start=0.):
    f = np.linspace(start, 20e9, 4001)

    def line(z, flight):
        phase = 2 * np.pi * f * flight * 1e-9
        a = np.cos(phase)
        b = 1j * np.sin(phase)
        return np.array([[a, z * b], [b / z, a]]).transpose(2, 0, 1)

    abcd = line(50., .4)
    if stub:
        shunt = np.tile(np.eye(2, dtype=complex), (len(f), 1, 1))
        shunt[:, 1, 0] = 1j * np.tan(2 * np.pi * f * .6e-9) / 50
        abcd = abcd @ shunt
    abcd = abcd @ line(second, .2)
    a, b, c, d = (abcd[:, i, j] for i, j in ((0, 0), (0, 1), (1, 0), (1, 1)))
    den = a + b / 50 + c * 50 + d
    s = np.zeros((len(f), 2, 2), complex)
    s[:, 0, 0] = (a + b / 50 - c * 50 - d) / den
    s[:, 1, 1] = (-a + b / 50 - c * 50 + d) / den
    s[:, 0, 1] = s[:, 1, 0] = 2 / den
    s[:, 0, 0] *= np.exp(-2j * np.pi * f * delay * 1e-9)
    write(path, f, s)
    return read_measurement(path)


@pytest.mark.parametrize("second,stub", [(50., False), (75., False), (50., True)])
def test_common_bandwidth_matches_abcd(tmp_path, second, stub):
    measured = fixture(tmp_path / "analytic.s2p", second, stub)
    result = compare(channel(second, stub), measured, Conditions(rise_ps=100, stop_ns=3.))
    assert result.metrics["impedance_rmse_ohm"] < 1e-6
    assert result.metrics["reflection_rmse"] < 1e-8
    if second == 75:
        assert np.interp(1., result.time_ns, result.measured_rho) == pytest.approx(.2, abs=2e-4)
        assert np.interp(1., result.time_ns, result.measured_ohm) == pytest.approx(75, abs=.04)
        event = compare(channel(), measured, Conditions(rise_ps=100, start_ns=.6, stop_ns=1.05))
        assert event.metrics["strongest_edge_ns"]["measured"] == pytest.approx(.8, abs=.01)
    elif stub:
        assert np.interp(1., result.time_ns, result.measured_ohm) == pytest.approx(25, abs=.05)


def test_delay_port_bandwidth_dc_and_report(tmp_path):
    measured = fixture(tmp_path / "delay.s2p", delay=.3, start=5e6)
    cfg = Conditions(rise_ps=100, bandwidth_ghz=10, remove_delay_ns=.3,
                     start_ns=.6, stop_ns=1.05, reference_plane="TX/RX pads",
                     deembedding="fixture removed", termination="RX 50 ohm")
    result = compare(channel(), measured, cfg)
    assert result.metrics["impedance_rmse_ohm"] < .05
    assert abs(result.metrics["edge_time_error_ns"]) < .01
    assert any("DC" in note for note in result.notes)
    wrong = compare(channel(), measured, replace(cfg, remove_delay_ns=0))
    assert wrong.metrics["impedance_rmse_ohm"] > 5
    path = tmp_path / "报告.csv"
    result.save(path)
    lines = path.read_text(encoding="utf8").splitlines()
    meta = json.loads(lines[0].split(" ", 2)[2])
    assert meta["conditions"]["reference_plane"] == "TX/RX pads"
    assert meta["conditions"]["remove_delay_ns"] == .3
    assert meta["bandwidth_hz"] == 10e9 and len(meta["sha256_utf8"]) == 64
    with pytest.raises(ValueError, match="带宽"):
        compare(channel(), measured, replace(cfg, bandwidth_ghz=21))
    with pytest.raises(ValueError, match="时窗"):
        compare(channel(), measured, replace(cfg, stop_ns=1000))
    # Selecting the other end gives a different reflection, without silently swapping PCB ports.
    reverse = compare(channel(), measured, replace(cfg, port=1, remove_delay_ns=0))
    assert reverse.metrics["impedance_rmse_ohm"] > 1


def test_one_port_reference_and_undefined_open(tmp_path):
    f = np.linspace(0, 20e9, 4001)
    path = tmp_path / "open.s1p"
    write(path, f, np.ones((len(f), 1, 1), complex), 75.)
    measured = read_measurement(path)
    result = compare(channel(), measured, Conditions(one_port_load_ohm=0, start_ns=1, stop_ns=2))
    assert result.metadata["reference_ohm"] == 75
    assert result.metadata["receiver_ohm"] == "open"
    assert result.metrics["impedance_rmse_ohm"] is None
    assert np.isfinite(result.metrics["reflection_rmse"])
    with pytest.raises(ValueError, match="端口"):
        compare(channel(), measured, Conditions(port=1))


def test_invalid_frequency_data(tmp_path):
    path = tmp_path / "bad.s1p"
    path.write_text("# Hz S RI R 50\n-1 0 0\n1 0 0\n2 0 0\n", encoding="ascii")
    with pytest.raises(ValueError, match="非负"):
        read_measurement(path)
