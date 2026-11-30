"""Coupled nonlinear MNA against an exact distributed-line frequency solution."""

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from scipy.special import expit

from kipi.core.progress import Canceled, NULL, ProgressReporter
from kipi.si.coupled import CoupledChannel
from kipi.si.ibis import IVTable, read_ibis
from kipi.si.ibis_package import PackageSelection, PinRLC, resolve_package
from kipi.si.ibis_switching import Switching
from kipi.si.losses import Foil
from kipi.si.nonlinear_pcb import NonlinearSettings, _integrate, make_circuit, simulate_nonlinear

FIXTURE = Path(__file__).parents[2]/"examples/validation/si_devices/synthetic-switching.ibs"


def pair():
    l = np.array([[12., 2.], [2., 12.]])*1e-9
    c = np.array([[3.5, -.5], [-.5, 3.5]])*1e-12
    return CoupledChannel([(l, c)], ([], []), (30., 30.), [], 1,
                          [(Foil(30., .1, .035), Foil(30., .1, .035))])


def linear_driver():
    model = read_ibis(FIXTURE).models["SYN_TX"]
    tables = dict(model.tables)
    pd = tables["pulldown"]
    tables["pulldown"] = IVTable(pd.voltage, tuple(tuple(1.5*v for v in col) for col in pd.currents))
    model = replace(model, tables=tables)
    t = np.linspace(0., 4e-9, 4001)
    k = expit((t-1e-9)/50e-12)
    rising = Switching("rising", t, np.column_stack((k, 1-k)), {}, [])
    falling = Switching("falling", t, np.column_stack((1-k, k)), {}, [])
    return model, rising, falling


def test_coupled_ladder_against_exact_odd_mode_line_with_source_cap_and_series_resistor():
    model, up, down = linear_driver()
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=3., step_ps=1., cell_ps=2.,
                             series_ohm=15., rho_uohm_cm=0.)
    r = _integrate(pair(), model, cfg, up, down, NULL)
    # Independent distributed-line ABCD in frequency, not an LC ladder. A smooth
    # return edge far outside the observed interval prevents FFT record wrapping.
    dt, size = .5e-12, 32768
    t = np.arange(size)*dt
    s = 2j*np.pi*np.fft.rfftfreq(size, dt)
    delay, z, rs, cx, cy = .2e-9, 50., 20., 1e-12, 3e-12
    a, d = np.cosh(s*delay), np.cosh(s*delay)
    b, c = z*np.sinh(s*delay), np.sinh(s*delay)/z
    yl = 2/cfg.differential_ohm+s*cy
    vp, ip = a+b*yl, c+d*yl
    h = 1/((1+rs*s*cx)*(vp+cfg.series_ohm*ip)+rs*ip)
    excitation = 3.6*(expit((t-1e-9)/50e-12)-expit((t-8e-9)/50e-12))
    rx = np.fft.irfft(np.fft.rfft(excitation)*h, n=size)-1.8*h[0].real
    pin = np.fft.irfft(np.fft.rfft(excitation)*h*vp, n=size)-1.8*(h*vp)[0].real
    actual = r["traces"]
    time = r["time_ns"]*1e-9
    np.testing.assert_allclose(actual[:, 4]-actual[:, 5], np.interp(time, t, rx), atol=6e-4)
    np.testing.assert_allclose(actual[:, 2]-actual[:, 3], np.interp(time, t, pin), atol=6e-4)
    np.testing.assert_allclose(actual[:, 4]+actual[:, 5], 1.8, atol=1e-9)
    assert r["diagnostics"]["dc_kcl_max_a"] < 1e-10
    assert r["diagnostics"]["dc_kvl_max_v"] < 1e-10


def test_dc_copper_loss_and_external_series_position():
    model, up, down = linear_driver()
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=3., series_ohm=22.)
    r = _integrate(pair(), model, cfg, up, down, NULL)
    copper_r = 1.724e-5*30/(.1*.035)
    gain = 100/(100+2*(20+22+copper_r))
    np.testing.assert_allclose(r["traces"][0, 4]-r["traces"][0, 5], -1.8*gain, atol=2e-8)
    # Die and PCB voltages must differ by the actual series-resistor drop.
    np.testing.assert_allclose(r["traces"][0, :2]-r["traces"][0, 2:4],
                               22*r["traces"][0, 6:8], atol=1e-9)


def test_real_switching_refinement_reverse_and_parameter_effect():
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=2.5, step_ps=2., cell_ps=5.)
    r = simulate_nonlinear(pair(), cfg)
    assert r["metadata"]["refinement"]["passed"]
    assert r["metadata"]["fine_grid"]["actual_step_ps"] == pytest.approx(1.)
    reverse = simulate_nonlinear(pair(), replace(cfg, reverse=True))
    np.testing.assert_allclose(r["traces"][:, 4], reverse["traces"][:, 5], atol=1e-9)
    loaded = simulate_nonlinear(pair(), replace(cfg, differential_ohm=50.))
    assert (loaded["metadata"]["metrics"]["rx_differential_final_v"]
            < r["metadata"]["metrics"]["rx_differential_final_v"])
    with pytest.raises(ValueError, match="网格复核"):
        simulate_nonlinear(pair(), replace(cfg, step_ps=60., cell_ps=80.))


def test_invalid_geometry_model_window_and_cancellation():
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX")
    with pytest.raises(ValueError, match="直流铜阻"):
        make_circuit(replace(pair(), foils=[]), cfg, 1.)
    with pytest.raises(ValueError, match="正定"):
        make_circuit(replace(pair(), lc=[(np.eye(2), -np.eye(2))]), cfg, 1.)
    with pytest.raises(ValueError, match="有效翻转"):
        simulate_nonlinear(pair(), replace(cfg, stop_ns=.1))
    with pytest.raises(ValueError, match="25000"):
        replace(cfg, stop_ns=100.).validate()
    with pytest.raises(ValueError, match="NA"):
        simulate_nonlinear(pair(), replace(cfg, corner="min"))
    progress = ProgressReporter()
    progress.cancel()
    with pytest.raises(Canceled):
        simulate_nonlinear(pair(), cfg, progress)


def test_clamps_participate_in_pcb_operating_point_and_transient():
    model, up, down = linear_driver()
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=2.5, load_ohm=10.,
                             bias_v=3., differential_ohm=0., rho_uohm_cm=0.)
    clamped = _integrate(pair(), model, cfg, up, down, NULL)
    bare = replace(model, tables={k: v for k, v in model.tables.items() if "clamp" not in k})
    unclamped = _integrate(pair(), bare, cfg, up, down, NULL)
    assert clamped["clamps_a"].max() > .02
    assert np.all(clamped["traces"][0, :2] < unclamped["traces"][0, :2])
    # Low: V/20 + (V-1.8)/10 + (V-3)/10 = 0. High replaces V/20 by (V-1.8)/20.
    np.testing.assert_allclose(clamped["traces"][0, :2], [1.92, 2.28], atol=1e-8)


def test_package_pins_order_na_fallback_and_model_binding(tmp_path):
    text = FIXTURE.read_text().replace("R_pkg 0 0 0", "R_pkg 0.5 0.3 0.7")
    text = text.replace("L_pkg 0 0 0", "L_pkg 2n 1n 3n").replace("C_pkg 0 0 0", "C_pkg 1p NA 2p")
    text = text.replace("[Pin] signal_name model_name R_pin L_pin C_pin\n1 TX SYN_TX 0 0 0",
        "[Pin] signal_name model_name C_pin R_pin L_pin\n1 TX SYNTHETIC_TX 0.8p NA 1.5n\n"
        "3 TX_N SYN_TX NA 0.6 NA")
    path = tmp_path/"package.ibs"
    path.write_text(text)
    file = read_ibis(path)
    selection = PackageSelection("SYNTHETIC_ONLY", "1", "3")
    values, info = resolve_package(file, selection, "SYN_TX", "typ")
    for actual, expected in zip(values, (PinRLC(.5, 1.5e-9, .8e-12), PinRLC(.6, 2e-9, 1e-12))):
        np.testing.assert_allclose(list(vars(actual).values()), list(vars(expected).values()), rtol=1e-14)
    assert info["pins"][0]["origins"][0] == "Package/typ"
    with pytest.raises(ValueError, match="NA"):
        resolve_package(file, selection, "SYN_TX", "min")
    with pytest.raises(ValueError, match="不包含"):
        resolve_package(file, replace(selection, n_pin="2"), "SYN_TX", "typ")
    with pytest.raises(ValueError, match="不同"):
        resolve_package(file, replace(selection, n_pin="1"), "SYN_TX", "typ")
    file.components["SYNTHETIC_ONLY"]["advanced_package"] = "coupled.pkg"
    with pytest.raises(ValueError, match="复杂"):
        resolve_package(file, selection, "SYN_TX", "typ")


def test_both_packages_die_cap_and_external_resistor_against_distributed_line():
    model, up, down = linear_driver()
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=3., step_ps=1., cell_ps=2.,
                             series_ohm=15., rho_uohm_cm=0.)
    tx, rx = PinRLC(.5, 3e-9, 1e-12), PinRLC(.3, 2e-9, .8e-12)
    receiver = read_ibis(FIXTURE).models["SYN_RX"]
    r = _integrate(pair(), model, cfg, up, down, NULL, tx_package=(tx, tx),
                   rx_package=(rx, rx), receiver=receiver)
    dt, size = .5e-12, 32768
    t = np.arange(size)*dt
    s = 2j*np.pi*np.fft.rfftfreq(size, dt)
    vfar = 1+(rx.resistance+s*rx.inductance)*s*3e-12
    ifar = s*3e-12+(s*rx.capacitance+2/cfg.differential_ohm)*vfar
    a, b, c = np.cosh(s*.2e-9), 50*np.sinh(s*.2e-9), np.sinh(s*.2e-9)/50
    vnear, inear = a*vfar+b*ifar, c*vfar+a*ifar
    vpin = vnear+cfg.series_ohm*inear
    ipkg = inear+s*tx.capacitance*vpin
    vdie = vpin+(tx.resistance+s*tx.inductance)*ipkg
    transfer = 1/(vdie+20*(ipkg+s*1e-12*vdie))
    drive = 3.6*(expit((t-1e-9)/50e-12)-expit((t-8e-9)/50e-12))
    for actual, factor in ((r["rx_die_v"][:, 0]-r["rx_die_v"][:, 1], 1),
                            (r["traces"][:, 4]-r["traces"][:, 5], vfar),
                            (r["tx_pin_v"][:, 0]-r["tx_pin_v"][:, 1], vpin)):
        h = transfer*factor
        expected = np.fft.irfft(np.fft.rfft(drive)*h, n=size)-1.8*h[0].real
        np.testing.assert_allclose(actual, np.interp(r["time_ns"]*1e-9, t, expected), atol=7e-4)
    assert r["diagnostics"]["dc_kcl_max_a"] < 1e-10


def test_receiver_clamp_is_nonlinear_and_output_tables_are_disabled():
    model, up, down = linear_driver()
    model = replace(model, tables={k: v for k, v in model.tables.items() if "clamp" not in k})
    receiver = read_ibis(FIXTURE).models["SYN_RX"]
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=2.5, load_ohm=10.,
                             bias_v=3., differential_ohm=0., rho_uohm_cm=0.)
    r = _integrate(pair(), model, cfg, up, down, NULL, receiver=receiver)
    np.testing.assert_allclose(r["traces"][0, :2], [1.92, 2.28], atol=1e-8)
    assert r["rx_clamps_a"].max() > .02
    io = replace(receiver, model_type="I/O", tables={**receiver.tables, **model.tables})
    equivalent = _integrate(pair(), model, cfg, up, down, NULL, receiver=io)
    np.testing.assert_allclose(equivalent["traces"], r["traces"], atol=1e-10)


def test_receiver_terminator_dc_and_ac_references():
    model, up, down = linear_driver()
    receiver = read_ibis(FIXTURE).models["SYN_RX"]
    receiver = replace(receiver, model_type="Terminator", termination={
        "rgnd": (100.,)*3, "rpower": (200.,)*3, "rac": (30.,)*3, "cac": (5e-12,)*3})
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=2.5,
                             differential_ohm=0., rho_uohm_cm=0.)
    r = _integrate(pair(), model, cfg, up, down, NULL, receiver=receiver)
    expected = [(v/20+1.8/200)/(1/20+1/100+1/200) for v in (0., 1.8)]
    np.testing.assert_allclose(r["rx_die_v"][0], expected, atol=1e-8)
    no_ac = replace(receiver, termination={k: v for k, v in receiver.termination.items() if k[0] != "c"
                                          and k != "rac"})
    other = _integrate(pair(), model, cfg, up, down, NULL, receiver=no_ac)
    assert abs(other["rx_die_v"]-r["rx_die_v"]).max() > .01
