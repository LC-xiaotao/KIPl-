"""Independent periodic forcing and explicit IBIS edge overlap diagnostics."""

from dataclasses import replace

import numpy as np
import pytest
from scipy.special import expit

from kipi.core.progress import NULL
from kipi.si.nonlinear_pattern import pattern_bits, weights_for
from kipi.si.nonlinear_pcb import NonlinearSettings, _integrate, simulate_nonlinear
from tests.accuracy.test_si_nonlinear_pcb import FIXTURE, linear_driver, pair


def test_continuous_record_against_independent_distributed_line_fourier_solution():
    model, up, down = linear_driver()
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=8., step_ps=1., cell_ps=2.,
                             pattern="bits", bits="0101", warmup_bits=2, rate_gbps=1., rho_uohm_cm=0.)
    result = _integrate(pair(), model, cfg, up, down, NULL)
    # Independent ideal 1 ns NRZ commands, smoothed by known logistic transitions.
    # Fixed 20 ohm pullup/pulldown makes the network linear for this reference only.
    bits = np.array([0, 1, 0, 1, 0, 1, 0, 1])
    initial = 1
    dt, size = .5e-12, 65536
    time = np.arange(size)*dt
    forcing = np.zeros(size)
    previous = initial
    for index, bit in enumerate(bits):
        forcing += 3.6*(bit-previous)*expit((time-(index+1)*1e-9)/50e-12)
        previous = bit
    # Return outside the integration interval to avoid a periodic FFT seam.
    forcing += 3.6*(initial-previous)*expit((time-20e-9)/50e-12)
    s = 2j*np.pi*np.fft.rfftfreq(size, dt)
    a, b, c = np.cosh(s*.2e-9), 50*np.sinh(s*.2e-9), np.sinh(s*.2e-9)/50
    y = 2/100+s*3e-12
    h = 1/((1+20*s*1e-12)*(a+b*y)+20*(c+a*y))
    expected = 1.8*h[0].real+np.fft.irfft(np.fft.rfft(forcing)*h, n=size)
    actual = result["traces"][:, 4]-result["traces"][:, 5]
    np.testing.assert_allclose(actual, np.interp(result["time_ns"]*1e-9, time, expected), atol=9e-4)
    assert result["stimulus"]["overlapping_edges"] == 0


def test_overlap_requires_opt_in_and_never_clips_weights():
    _, up, down = linear_driver()
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", pattern="bits", bits="0101",
                             warmup_bits=2, rate_gbps=10.)
    time = np.linspace(0., 4e-9, 8001)
    with pytest.raises(ValueError, match="重叠"):
        weights_for(time, cfg, up, down)
    weights, metadata = weights_for(time, replace(cfg, allow_overlap=True), up, down)
    assert metadata["overlapping_edges"] > 0 and metadata["clipped"] is False
    np.testing.assert_allclose(weights.sum(axis=-1), 1., atol=1e-8)
    assert weights.min() >= -1e-8 and weights.max() <= 1+1e-8
    assert np.max(abs(np.diff(weights, axis=0))) < .01
    invalid = replace(up, weights=up.weights+.01)
    with pytest.raises(ValueError, match="起止"):
        weights_for(time, cfg, invalid, down)


def test_nonlinear_finite_eye_load_change_and_prbs_period():
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", pattern="bits", bits="01011010",
                             warmup_bits=2, rate_gbps=1., step_ps=4., cell_ps=5.)
    result = simulate_nonlinear(pair(), cfg)
    eye = result["eye"]
    assert eye["voltage_v"].shape == (8, 257)
    assert eye["metadata"]["eye_height_at_half_ui_v"] > .5
    assert not eye["metadata"]["periodic_steady_state_claimed"]
    loaded = simulate_nonlinear(pair(), replace(cfg, differential_ohm=50.))
    assert (loaded["eye"]["metadata"]["eye_height_at_half_ui_v"]
            < eye["metadata"]["eye_height_at_half_ui_v"])
    _, prbs = pattern_bits(replace(cfg, pattern="prbs7"))
    assert len(prbs) == 127 and prbs.sum() == 64
    assert len({tuple(np.roll(prbs, i)[:7]) for i in range(127)}) == 127
    with pytest.raises(ValueError, match="二进制"):
        pattern_bits(replace(cfg, bits="0000"))
