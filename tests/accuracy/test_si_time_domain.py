"""Four-port time response checked against analytical delay, RC and periodic Fourier series."""

from dataclasses import replace

import numpy as np
import pytest
from scipy.special import ndtr, erfcx

from kipi.core.progress import Canceled, ProgressReporter
from kipi.si.components import ModelSpec, cascade_models, prepare_models
from kipi.core.model.touchstone import write
from kipi.si.time_domain import TimeSettings, checked_kernel, prbs7, simulate_time, EDGE_FACTOR
from tests.accuracy.test_si_components import abcd_s, board, device, four_port, line


def delayed(f, delay, gain=1.):
    out = np.zeros((len(f), 2, 2), complex)
    out[:, 0, 1] = out[:, 1, 0] = gain*np.exp(-2j*np.pi*f*delay)
    return four_port(out, out)


def test_ideal_delay_gaussian_step_pulse_eye_and_dc_voltage_scale():
    f = np.linspace(0., 12e9, 601)
    settings = TimeSettings(swing_v=1.2)
    delay, gain = .37e-9, .8
    result = simulate_time(f, delayed(f, delay, gain), settings)
    sigma = settings.rise_ps*1e-12/EDGE_FACTOR
    t = result.time_ns*1e-9
    expected = gain*settings.swing_v*ndtr((t-delay)/sigma)
    np.testing.assert_allclose(result.step_v["rx_diff"], expected, atol=4e-4)
    np.testing.assert_allclose(result.step_v["rx_p"], expected*.5, atol=2e-4)
    np.testing.assert_allclose(result.step_v["rx_n"], -expected*.5, atol=2e-4)
    np.testing.assert_allclose(result.step_v["rx_common"], 0., atol=1e-14)
    expected_pulse = expected - gain*settings.swing_v*ndtr((t-delay-1e-9/settings.rate_gbps)/sigma)
    np.testing.assert_allclose(result.pulse_v, expected_pulse, atol=4e-4)
    assert result.metrics["eye_alignment_ns"] == pytest.approx(.37, abs=.004)
    assert result.metrics["eye_height_at_half_ui_v"] == pytest.approx(.96, abs=.005)
    assert result.diagnostics["broadband_causality_proven"] is False
    assert sum(result.bits) == 64 and len(set(tuple(np.roll(result.bits, i)) for i in range(127))) == 127


def test_rc_step_against_exgaussian_and_eye_against_fourier_series():
    f = np.linspace(0., 12e9, 601)
    settings = TimeSettings(swing_v=.8, rate_gbps=4.)
    tau = .25e-9
    response = delayed(f, .0)
    response *= (1/(1+2j*np.pi*f*tau))[:, None, None]
    result = simulate_time(f, response, settings)
    sigma = settings.rise_ps*1e-12/EDGE_FACTOR
    t = result.time_ns*1e-9
    # Gaussian-smoothed RC step: stable ex-Gaussian CDF in the negative tail.
    z = (sigma/tau-t/sigma)/np.sqrt(2)
    correction = np.empty_like(t)
    positive = z > 0
    correction[positive] = .5*np.exp(-.5*(t[positive]/sigma)**2)*erfcx(z[positive])
    correction[~positive] = np.exp(-t[~positive]/tau+.5*(sigma/tau)**2)*ndtr(-np.sqrt(2)*z[~positive])
    expected = settings.swing_v*(ndtr(t/sigma)-correction)
    np.testing.assert_allclose(result.step_v["rx_diff"], expected, atol=2e-4)
    # Independent periodic NRZ Fourier coefficients, evaluated at eye sample centers.
    bits = prbs7()
    ui = 1e-9/settings.rate_gbps
    harmonics = np.arange(1, 3001)
    freqs = harmonics/(127*ui)
    coefficients = (np.fft.fft(bits)[harmonics % 127]/127
                    * np.sinc(harmonics/127)*np.exp(-1j*np.pi*harmonics/127))
    coefficients *= 1/(1+2j*np.pi*freqs*tau)*np.exp(-.5*(2*np.pi*freqs*sigma)**2)
    samples = (np.arange(127)+.5)*ui + result.metrics["eye_alignment_ns"]*1e-9
    expected_centers = settings.swing_v*(bits.mean()-.5 + 2*np.real(
        np.exp(2j*np.pi*samples[:, None]*freqs) @ coefficients))
    mid = int(np.argmin(abs(result.eye_phase-.5)))
    np.testing.assert_allclose(result.eye_v[:, mid], expected_centers, atol=6e-4)
    assert result.metrics["eye_height_at_half_ui_v"] < .3


def test_common_mode_conversion_voltage_factor_from_skew():
    f = np.linspace(0., 12e9, 601)
    p, n = abcd_s(line(f, .2e-9)), abcd_s(line(f, .35e-9))
    settings = TimeSettings()
    result = simulate_time(f, four_port(p, n), settings)
    sigma = settings.rise_ps*1e-12/EDGE_FACTOR
    t = result.time_ns*1e-9
    common = .25*(ndtr((t-.2e-9)/sigma)-ndtr((t-.35e-9)/sigma))
    np.testing.assert_allclose(result.step_v["rx_common"], common, atol=2e-4)
    assert result.metrics["common_mode_step_peak_v"] > .15


def test_device_insertion_changes_wave_and_eye_against_independent_chain(tmp_path):
    f = np.linspace(0., 12e9, 601)
    a = device(f, resistance=25., inductance=.5e-9, capacitance=3e-12)
    file = write(tmp_path/'synthetic.s2p', f, abcd_s(a))
    models = prepare_models([ModelSpec(str(file), (0, 1), .25, .25, "both")], f)
    settings = TimeSettings(rate_gbps=4.)
    checked_kernel(f, models[0].s, settings, name="synthetic")
    s = cascade_models(board(), f, models)
    result = simulate_time(f, s, settings)
    reference = abcd_s(line(f, .1e-9) @ a @ line(f, .3e-9))
    expected = simulate_time(f, four_port(reference, reference), settings)
    np.testing.assert_allclose(result.step_v["rx_diff"], expected.step_v["rx_diff"], atol=1e-10)
    np.testing.assert_allclose(result.eye_v, expected.eye_v, atol=1e-10)
    bare = simulate_time(f, delayed(f, .4e-9), settings)
    assert result.metrics["eye_height_at_half_ui_v"] < bare.metrics["eye_height_at_half_ui_v"]*.8


def test_refuse_advance_short_window_bad_dc_bandwidth_and_nonuniform_sweep():
    f = np.linspace(0., 12e9, 601)
    settings = TimeSettings()
    with pytest.raises(ValueError, match="提前响应"):
        simulate_time(f, delayed(f, -.8e-9), settings)
    with pytest.raises(ValueError, match="频点"):
        simulate_time(f+1e6, delayed(f, .1e-9), settings)
    with pytest.raises(ValueError, match="等间隔"):
        simulate_time(f**1.1, delayed(f, .1e-9), settings)
    with pytest.raises(ValueError, match="带宽不足"):
        simulate_time(f, delayed(f, .1e-9), replace(settings, rise_ps=10.))
    s = delayed(f, .1e-9)
    s[0, 0, 0] = .01j
    with pytest.raises(ValueError, match="DC"):
        simulate_time(f, s, settings)
    with pytest.raises(ValueError, match="无源"):
        simulate_time(f, delayed(f, .1e-9, 1.2), settings)
    with pytest.raises(ValueError, match="时窗"):
        simulate_time(f, delayed(f, .1e-9), settings, source_spacing_hz=200e6)
    # A late but causal response must not be quietly truncated to open the eye.
    with pytest.raises(ValueError, match="尾部"):
        simulate_time(f, delayed(f, 19.9e-9), settings)
    with pytest.raises(ValueError, match="提前响应|尾部"):
        simulate_time(f, delayed(f, 0.)/(1+2j*np.pi*f[:, None, None]*8e-9), settings)
    progress = ProgressReporter()
    progress.cancel()
    with pytest.raises(Canceled):
        simulate_time(f, delayed(f, .1e-9), settings, progress)


def test_dc_blocked_channel_and_polarity_inversion():
    f = np.linspace(0., 12e9, 601)
    cfg = TimeSettings()
    highpass = 2j*np.pi*f*.5e-9/(1+2j*np.pi*f*.5e-9)
    result = simulate_time(f, delayed(f, 0.)*highpass[:, None, None], cfg)
    assert abs(result.step_v["rx_diff"][-1]) < .004
    assert np.all(np.isfinite(result.eye_v))
    inverted = simulate_time(f, -delayed(f, .2e-9), cfg)
    assert inverted.metrics["expected_dc_polarity"] == -1
    assert inverted.metrics["eye_height_at_half_ui_v"] > .99
    inverted_ac = simulate_time(f, -delayed(f, 0.)*highpass[:, None, None], cfg)
    assert inverted_ac.metrics["eye_height_at_half_ui_v"] == pytest.approx(
        result.metrics["eye_height_at_half_ui_v"], abs=1e-12)
    terminated = simulate_time(f, np.zeros((len(f), 4, 4), complex), cfg)
    assert not terminated.metrics["alignment_valid"]
    assert terminated.metrics["eye_height_at_half_ui_v"] == 0.
