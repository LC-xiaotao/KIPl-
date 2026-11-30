"""Fitted four-port wave MNA against independent physical ODE circuits."""

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from scipy.integrate import solve_ivp
from scipy.special import expit

from kipi.core.model.touchstone import parse, read_text
from kipi.core.progress import NULL
from kipi.si.nonlinear_macromodel import check_excitation_band, fit_scattering
from kipi.si.nonlinear_pcb import NonlinearSettings, _integrate
from tests.accuracy.test_si_nonlinear_pcb import FIXTURE, linear_driver, pair


def device():
    return parse(read_text(Path(__file__).parents[2]/"examples/validation/si_devices/synthetic-rlc.s4p"), 4)


def test_rational_fit_realization_against_independent_lumped_rlc_ode():
    data = device()
    macro = fit_scattering(data.freqs_hz, data.s)
    assert macro.metadata["passive"] and macro.metadata["stable"]
    assert macro.metadata["max_s_error"] < 1e-6
    model, up, down = linear_driver()
    check_excitation_band(macro, up, down)
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=3., step_ps=.5, rho_uohm_cm=0.)
    result = _integrate(pair(), model, cfg, up, down, NULL, macromodel=macro)
    # Synthetic fixture odd mode: 0.4 ohm + 0.7 nH series, then 0.25 pF shunt.
    # This reference has only the three physical circuit states, no fitted poles.
    dc_i = -1.8/70.4
    initial = [-1.8-20*dc_i, dc_i*50, dc_i]

    def ode(t, x):
        vin = 1.8*(2*expit((t-1e-9)/50e-12)-1)
        vd, vr, current = x
        return [((vin-vd)/20-current)/1e-12, (current-vr/50)/3.25e-12,
                (vd-vr-.4*current)/.7e-9]

    time = result["time_ns"]*1e-9
    ref = solve_ivp(ode, (0., time[-1]), initial, method="DOP853", rtol=1e-10, atol=1e-12,
                    t_eval=time)
    np.testing.assert_allclose(result["traces"][:, 4]-result["traces"][:, 5], ref.y[1], atol=3e-5)
    np.testing.assert_allclose(result["traces"][:, 6]-result["traces"][:, 7], ref.y[2], atol=2e-6)
    assert result["current_kind"] == "full-channel near-port input"
    assert result["diagnostics"]["dc_kcl_max_a"] < 1e-8


def test_perfect_through_macro_does_not_require_invertible_admittance():
    f = np.linspace(0., 20e9, 65)
    s = np.zeros((len(f), 4, 4), complex)
    s[:, 2, 0] = s[:, 0, 2] = s[:, 3, 1] = s[:, 1, 3] = 1.
    macro = fit_scattering(f, s)
    model, up, down = linear_driver()
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=3., step_ps=1.)
    result = _integrate(pair(), model, cfg, up, down, NULL, macromodel=macro)
    np.testing.assert_allclose(result["traces"][:, :2], result["traces"][:, 4:6], atol=1e-10)
    np.testing.assert_allclose(result["traces"][0, 4]-result["traces"][0, 5], -1.8*50/70, atol=1e-8)
    assert macro.metadata["order"] == 0


def test_macro_rejects_nonpassive_nonreciprocal_missing_dc_and_narrow_band():
    data = device()
    with pytest.raises(ValueError, match="无源"):
        fit_scattering(data.freqs_hz, data.s*1.1)
    altered = data.s.copy()
    altered[:, 0, 1] += .01
    with pytest.raises(ValueError, match="互易"):
        fit_scattering(data.freqs_hz, altered)
    with pytest.raises(ValueError, match="DC"):
        fit_scattering(data.freqs_hz[1:], data.s[1:])
    _, up, down = linear_driver()
    macro = fit_scattering(data.freqs_hz, data.s)
    narrow = replace(macro, metadata={**macro.metadata, "bandwidth_hz": 50e6})
    with pytest.raises(ValueError, match="频带"):
        check_excitation_band(narrow, up, down)


def test_bandwidth_report_against_analytic_ramp_spectrum():
    from types import SimpleNamespace
    from scipy.integrate import quad
    from kipi.si.ibis_switching import Switching
    from kipi.si.nonlinear_macromodel import ExcitationBandError

    duration, fmax = 1e-9, 1e9
    time = np.array([0., .5, 1.])*duration
    ramp = np.array([0., .5, 1.])
    up = Switching("rising", time, np.column_stack((ramp, 1-ramp)), {}, [])
    down = Switching("falling", time, 1-up.weights, {}, [])
    macro = SimpleNamespace(metadata=dict(bandwidth_hz=fmax))
    with pytest.raises(ExcitationBandError) as caught:
        check_excitation_band(macro, up, down)
    report = caught.value.diagnostics
    # Exact Fourier transform of a unit linear ramp's derivative: sinc(f*T).
    expected = quad(lambda f: np.sinc(f)**2, 1., 10.)[0]/quad(lambda f: np.sinc(f)**2, 0., 10.)[0]
    np.testing.assert_allclose(report["outside_band_fractions"], expected, atol=1e-6)
    assert not report["passed"] and len(report["coefficient_traces"]) == 4
    assert report["coefficient_traces"][0]["total_variation"] == 1.
    assert report["scan_stop_hz"] == 10*fmax
