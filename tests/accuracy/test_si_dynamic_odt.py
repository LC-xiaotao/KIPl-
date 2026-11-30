"""Time-varying termination against an independent physical RC ODE."""

from dataclasses import replace

import numpy as np
import pytest
from scipy.integrate import solve_ivp
from scipy.special import expit

from kipi.core.progress import NULL
from kipi.si.nonlinear_macromodel import fit_scattering
from kipi.si.nonlinear_pcb import NonlinearSettings, _integrate, simulate_nonlinear
from kipi.si.nonlinear_termination import DynamicODT, LegLoad, parse_events
from tests.accuracy.test_si_nonlinear_pcb import FIXTURE, linear_driver, pair


def test_scheduled_asymmetric_odt_against_independent_rc_ode():
    f = np.linspace(0., 20e9, 65)
    s = np.zeros((len(f), 4, 4), complex)
    s[:, 2, 0] = s[:, 0, 2] = s[:, 3, 1] = s[:, 1, 3] = 1.
    macro = fit_scattering(f, s)
    model, up, down = linear_driver()
    odt = DynamicODT(55., 90., .8, .7, 150., True, 80., ((.4, 0), (1.5, 1)))
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=2.5, step_ps=.5, load_ohm=40., bias_v=.9,
                             n_leg=LegLoad(0., 5., 80., .7), odt=odt)
    # Exercise the MNA integrator with a perfect wire realization to permit a
    # wholly independent two-capacitor physical reference (no ladder/fitted poles).
    actual = _integrate(pair(), model, cfg, up, down, NULL, macromodel=macro)
    base_g = np.array([[1/20+1/40+1/100, -1/100], [-1/100, 1/20+1/80+1/100]])
    og = np.array([[1/55+1/150, -1/150], [-1/150, 1/90+1/150]])
    oj = np.array([.8/55, .7/90])
    base_j = np.array([.9/40, .7/80])

    def fraction(t):
        value = 1.
        for start, sign in ((.4e-9, -1.), (1.5e-9, 1.)):
            u = min(1., max(0., (t-start)/80e-12))
            value += sign*(3*u*u-2*u*u*u)
        return value

    def drive(t):
        k = expit((t-1e-9)/50e-12)
        return 1.8*np.array([k, 1-k])/20

    def ode(t, voltage):
        alpha = fraction(t)
        return (drive(t)+base_j+alpha*oj-(base_g+alpha*og)@voltage)/np.array([4e-12, 6e-12])

    initial = np.linalg.solve(base_g+og, drive(0.)+base_j+oj)
    t = actual["time_ns"]*1e-9
    ref = solve_ivp(ode, (0., t[-1]), initial, method="DOP853", rtol=1e-10, atol=1e-12,
                    max_step=2e-12, t_eval=t)
    assert ref.success
    np.testing.assert_allclose(actual["rx_die_v"], ref.y.T, atol=1.5e-5)
    reference_currents = np.array([fraction(ti)*(og@v-oj) for ti, v in zip(t, ref.y.T)])
    np.testing.assert_allclose(actual["odt_current_a"], reference_currents, atol=3e-7)
    np.testing.assert_allclose(actual["rx_die_v"][0], initial, atol=1e-9)
    assert actual["diagnostics"]["dc_kcl_max_a"] < 1e-10


def test_independent_leg_series_and_bias_dc_and_dynamic_refinement():
    model, up, down = linear_driver()
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=2.5, step_ps=2., cell_ps=2.,
                             series_ohm=10., load_ohm=60., bias_v=.8, differential_ohm=120.,
                             n_leg=LegLoad(35., 4., 80., .6), rho_uohm_cm=0.)
    actual = _integrate(pair(), model, cfg, up, down, NULL)
    g = np.array([[1/30+1/60+1/120, -1/120], [-1/120, 1/55+1/80+1/120]])
    j = np.array([.8/60, 1.8/55+.6/80])
    np.testing.assert_allclose(actual["traces"][0, 4:6], np.linalg.solve(g, j), atol=1e-8)
    np.testing.assert_allclose(actual["traces"][0, :2]-actual["traces"][0, 2:4],
                               [10., 35.]*actual["traces"][0, 6:8], atol=1e-9)
    odt = DynamicODT(transition_ps=80., events=((3., 1), (5., 0)))
    switched = simulate_nonlinear(pair(), replace(cfg, odt=odt,
                                    pattern="bits", bits="0101", warmup_bits=2, rate_gbps=1.))
    assert switched["metadata"]["refinement"]["passed"]
    assert switched["metadata"]["manual_loads"]["independent_n"]
    assert switched["metadata"]["odt"]["enabled"] and "eye" in switched
    assert switched["eye"]["metadata"]["odt"]["mixed_states"]
    assert np.max(abs(switched["odt_current_a"])) > .001
    assert np.all(switched["odt_current_a"][switched["odt_fraction"] == 0] == 0)
    with pytest.raises(ValueError, match="重叠"):
        simulate_nonlinear(pair(), replace(cfg, odt=DynamicODT(), pattern="bits", bits="0101",
                                           warmup_bits=2, rate_gbps=2.))


def test_odt_schedule_rejections_and_disabled_identity():
    assert parse_events("1:1，2:0") == ((1., 1), (2., 0))
    for text in ("1:on", "1:0.5", "1", "1:1:0"):
        with pytest.raises(ValueError, match="格式"):
            parse_events(text)
    for events in (((2., 1), (1., 0)), ((1., 1), (1.01, 0)), ((1., 0),), ((np.nan, 1),)):
        with pytest.raises(ValueError, match="事件"):
            DynamicODT(events=events).validate()
    with pytest.raises(ValueError, match="4 个"):
        DynamicODT(transition_ps=4.).validate(step_ps=2.)
    with pytest.raises(ValueError, match="超出"):
        DynamicODT().validate(stop_ns=2.05)
    with pytest.raises(ValueError, match="非负"):
        LegLoad(load_pf=-1.).validate()
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=2.5)
    model, up, down = linear_driver()
    baseline = _integrate(pair(), model, cfg, up, down, NULL)
    off = _integrate(pair(), model, replace(cfg, odt=DynamicODT(events=())), up, down, NULL)
    np.testing.assert_allclose(off["traces"], baseline["traces"], atol=2e-10)
