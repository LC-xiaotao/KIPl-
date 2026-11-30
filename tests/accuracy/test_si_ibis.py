"""IBIS units/references/corners and independently terminated transmission lines."""

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from kipi.core.progress import Canceled, ProgressReporter
from kipi.si.ibis import ibis_terminals, number, read_ibis
from kipi.si.terminations import Terminations, loaded_transfer
from kipi.si.time_domain import TimeSettings, _differential, simulate_time
from tests.accuracy.test_si_components import abcd_s, four_port, line
from tests.accuracy.test_si_time_domain import delayed

FIXTURE = Path(__file__).parents[2]/"examples/validation/si_devices/synthetic-cmos.ibs"


def test_units_static_references_corners_and_metadata():
    for token, expected in (("1.8V", 1.8), ("20mA", .02), ("3pF", 3e-12),
                            ("2MOhm", 2e6), ("1e-3A", .001), ("-8n", -8e-9)):
        assert number(token) == pytest.approx(expected)
    assert number("NA") is None
    for bad in ("nan", "inf", "1e999", "2garbage"):
        with pytest.raises(ValueError):
            number(bad)
    parsed = read_ibis(FIXTURE)
    assert set(parsed.models) == {"SYN_TX", "SYN_RX"} and len(parsed.sha256) == 64
    tx = parsed.models["SYN_TX"]
    # IBIS pullup table is Vref-Vout, but its current keeps the into-pad sign.
    assert tx.current(.9, "high", "typ") == pytest.approx(-.045)
    assert tx.current(.9, "low", "typ") == pytest.approx(.03)
    for corner, vdd, resistance, c in (("typ", 1.8, 25., 3.), ("min", 1.65, 35., 2.5),
                                       ("max", 1.95, 17.5, 3.5)):
        terms, swing, meta = ibis_terminals(FIXTURE, "SYN_TX", FIXTURE, "SYN_RX", corner, series_ohm=22.)
        assert terms.source_ohm == pytest.approx(resistance) and terms.series_ohm == 22.
        assert terms.load_pf == pytest.approx(c)
        assert swing == pytest.approx(2*vdd)
        assert meta["estimate"]["low_v"] == pytest.approx(0.)
        assert "NOT nonlinear" in meta["kind"] and meta["corner"] == corner
    assert tx.ramps["dv/dt_r"][0] == pytest.approx((1.08, 200e-12))


def test_alternate_references_descending_table_comments_and_na(tmp_path):
    text = FIXTURE.read_text()
    file = tmp_path/"comments.ibs"
    file.write_text("[Comment Char] |_char\n"+text)
    assert read_ibis(file).models["SYN_TX"].estimate_driver("typ")["source_ohm"] == pytest.approx(25.)
    text = text.replace("[Pullup]\n", "[Pullup Reference] 1.7 1.6 1.8\n[Pullup]\n", 1)
    file = tmp_path/"changed.ibs"
    file.write_text(text)
    tx = read_ibis(file).models["SYN_TX"]
    assert tx.estimate_driver("typ")["high_v"] == pytest.approx(1.7)
    text = text.replace("-1.8 90m 60m 120m\n0 0 0 0\n1.8 -90m -60m -120m\n3.6 -180m -120m -240m",
                        "3.6 -180m -120m -240m\n1.8 -90m -60m -120m\n0 0 0 0\n-1.8 90m 60m 120m")
    text = "[Comment Char] #_char\n" + text.replace("|", "#")
    file.write_text(text)
    assert read_ibis(file).models["SYN_TX"].estimate_driver("typ")["source_ohm"] == pytest.approx(25.)
    file.write_text(text.replace("3pF 2.5pF 3.5pF", "3pF NA 3.5pF"))
    with pytest.raises(ValueError, match="NA"):
        ibis_terminals(file, "SYN_TX", file, "SYN_RX", "min")
    file.write_text(text.replace("Output", "Open_drain"))
    with pytest.raises(ValueError, match="推挽"):
        ibis_terminals(file, "SYN_TX", file, "SYN_RX", "typ")
    file.write_text(text.replace("[End]", ""))
    with pytest.raises(ValueError, match="IBIS"):
        read_ibis(file)


def test_loaded_voltage_against_independent_abcd_and_reference_invariance():
    f = np.linspace(0., 12e9, 601)
    abcd = line(f, .35e-9, 63.)
    terms = Terminations(27., 1., 200., 2.5, 150.)
    s = four_port(abcd_s(abcd), abcd_s(abcd))
    transfer = loaded_transfer(f, s, 50., terms)
    ys = 2j*np.pi*f*terms.source_pf*1e-12
    yl = 1/200+2/150+2j*np.pi*f*terms.load_pf*1e-12
    a, b, c, d = (abcd[:, i, j] for i, j in ((0, 0), (0, 1), (1, 0), (1, 1)))
    expected = 1/((1+27*ys)*(a+b*yl)+27*(c+d*yl))
    actual = _differential(transfer, True)
    np.testing.assert_allclose(actual["rx_diff"], expected, atol=1e-12)
    np.testing.assert_allclose(actual["tx_diff"], (a+b*yl)*expected, atol=1e-12)
    s75 = four_port(abcd_s(abcd, (75., 75.)), abcd_s(abcd, (75., 75.)))
    np.testing.assert_allclose(loaded_transfer(f, s75, 75., terms), transfer, atol=1e-12)
    # A differential resistor must leave common-mode loading untouched.
    common = .5*(transfer[:, 2, 0]+transfer[:, 2, 1]+transfer[:, 3, 0]+transfer[:, 3, 1])
    yl_cm = 1/200+2j*np.pi*f*2.5e-12
    expected_cm = 1/((1+27*ys)*(a+b*yl_cm)+27*(c+d*yl_cm))
    np.testing.assert_allclose(common, expected_cm, atol=1e-12)
    # External series R is AFTER C_comp. Independently prepend its ABCD section;
    # merging it with the driver resistance would put C_comp on the wrong node.
    external = 22.
    total_a, total_b = a+external*c, b+external*d
    expected_series = 1/((1+27*ys)*(total_a+total_b*yl)+27*(c+d*yl))
    loaded_series = loaded_transfer(f, s, 50., replace(terms, series_ohm=external))
    np.testing.assert_allclose(_differential(loaded_series, True)["rx_diff"], expected_series, atol=1e-12)


def test_static_leakage_root_outside_rail_without_extrapolating(tmp_path):
    text = FIXTURE.read_text()
    # Synthetic 10 uA into the pad: VOL shifts slightly below ground. The root
    # remains in the supplied tables and includes the forward clamp conductance.
    text = text.replace("[Pulldown]\n-1.8 -60m -45m -90m\n0 0 0 0\n1.8 60m 45m 90m\n3.6 120m 90m 180m",
                        "[Pulldown]\n-1.8 -59.99m -45m -90m\n0 10u 0 0\n"
                        "1.8 60.01m 45m 90m\n3.6 120.01m 90m 180m")
    file = tmp_path/"leakage.ibs"
    file.write_text(text)
    model = read_ibis(file).models["SYN_TX"]
    estimate = model.estimate_driver("typ")
    assert -.001 < estimate["low_v"] < 0.
    assert model.current(estimate["low_v"], "low", "typ") == pytest.approx(0., abs=1e-12)


def test_matched_boundary_equivalence_open_load_gain_and_ibis_capacitance():
    f = np.linspace(0., 12e9, 601)
    cfg = TimeSettings()
    s = delayed(f, .25e-9)
    matched = simulate_time(f, s, cfg)
    terms = Terminations(50., 0., 50., 0., 0.)
    # Eopen=2*Vincident with matched source/load must reproduce the existing analysis.
    loaded = simulate_time(f, s, replace(cfg, swing_v=2.), terminals=terms)
    np.testing.assert_allclose(loaded.eye_v, matched.eye_v, atol=1e-11)
    np.testing.assert_allclose(loaded.step_v["rx_diff"], matched.step_v["rx_diff"], atol=1e-11)
    assert "tx_diff" in loaded.step_v and "reflected_diff" not in loaded.step_v
    open_terms = Terminations(25., 0., 0., 0., 0.)
    open_result = simulate_time(f, s, cfg, terminals=open_terms)
    assert open_result.step_v["rx_diff"].max() > 1.25  # voltage overshoot is not active S gain
    assert open_result.metrics["differential_dc_gain"] == pytest.approx(1.)
    terms, swing, _ = ibis_terminals(FIXTURE, "SYN_TX", FIXTURE, "SYN_RX", "typ")
    with_cap = simulate_time(f, s, replace(cfg, swing_v=swing), terminals=terms)
    no_cap = simulate_time(f, s, replace(cfg, swing_v=swing),
                           terminals=replace(terms, source_pf=0., load_pf=0.))
    assert with_cap.metrics["eye_height_at_half_ui_v"] < no_cap.metrics["eye_height_at_half_ui_v"]
    with pytest.raises(ValueError, match="源阻抗"):
        loaded_transfer(f, s, 50., replace(terms, source_ohm=0.))
    p = ProgressReporter()
    p.cancel()
    with pytest.raises(Canceled):
        loaded_transfer(f, s, 50., terms, p)
