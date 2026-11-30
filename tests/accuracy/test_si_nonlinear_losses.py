"""Passive rational losses against the original distributed frequency physics."""

from dataclasses import replace

import numpy as np
from scipy.special import expit

from kipi.core.progress import NULL
from kipi.si.losses import Foil, LossSettings, dielectric_factor, foil_impedance
from kipi.si.nonlinear_losses import dielectric_terms, dielectric_infinite, skin_terms
from kipi.si.nonlinear_pcb import NonlinearSettings, _integrate
from tests.accuracy.test_si_nonlinear_pcb import FIXTURE, linear_driver, pair


def test_passive_skin_and_dielectric_fit_across_fine_grid_band():
    settings = LossSettings(enabled=True)
    f = np.r_[0., np.geomspace(1., 1e12, 1703)]
    s = 2j*np.pi*f
    for thickness in (.015, .035, .07):
        poles, gains, error = skin_terms(thickness, settings.rho_uohm_cm, f[-1])
        assert np.all(poles > 0) and np.all(gains >= 0) and error <= .001
        foil = Foil(30., .1, thickness)
        exact = foil_impedance(s, foil, settings)
        approximation = exact[0]*(1+np.sum(gains*s[:, None]/(s[:, None]+poles), axis=1))
        assert np.max(abs(approximation-exact)/abs(exact)) <= .0011
    poles, gains, error = dielectric_terms(settings, f[-1])
    assert np.all(poles > 0) and np.all(gains > 0) and dielectric_infinite(settings) > 0
    approximation = dielectric_infinite(settings)+np.sum(gains/(s[:, None]+poles), axis=1)
    assert np.max(abs(approximation-dielectric_factor(s, settings))) < 1e-4


def test_wideband_nonlinear_companions_against_exact_distributed_frequency_line():
    model, up, down = linear_driver()
    settings = LossSettings(enabled=True)
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=3., step_ps=1., cell_ps=3.,
                             wideband=settings)
    result = _integrate(pair(), model, cfg, up, down, NULL)
    dt, size = .5e-12, 65536
    t = np.arange(size)*dt
    s = 2j*np.pi*np.fft.rfftfreq(size, dt)
    z = s*10e-9+foil_impedance(s, Foil(30., .1, .035), settings)
    y = s*4e-12*dielectric_factor(s, settings)
    gamma = np.sqrt(z*y)
    factor = np.divide(np.sinh(gamma), gamma, out=np.ones_like(gamma), where=abs(gamma) > 0)
    a, b, c = np.cosh(gamma), z*factor, y*factor
    yl = 2/100+s*3e-12
    h = 1/((1+20*s*1e-12)*(a+b*yl)+20*(c+a*yl))
    drive = 3.6*(expit((t-1e-9)/50e-12)-expit((t-12e-9)/50e-12))
    expected = np.fft.irfft(np.fft.rfft(drive)*h, n=size)-1.8*h[0].real
    actual = result["traces"][:, 4]-result["traces"][:, 5]
    np.testing.assert_allclose(actual, np.interp(result["time_ns"]*1e-9, t, expected), atol=1.5e-3)
    assert result["loss_info"]["enabled"]
    # DC copper is included once, independent of the inactive local rho field.
    other = _integrate(pair(), model, replace(cfg, rho_uohm_cm=99.), up, down, NULL)
    np.testing.assert_allclose(result["traces"], other["traces"], atol=1e-12)
    assert result["diagnostics"]["dc_kcl_max_a"] < 1e-10
