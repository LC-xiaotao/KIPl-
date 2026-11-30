"""Broadband loss limits, independent Debye integral, ABCD and energy checks."""

from dataclasses import replace

import numpy as np
import pytest
from scipy.integrate import quad_vec

from kipi.ac.solver.physics import slab_impedance
from kipi.si.channel import Channel, Section
from kipi.si.coupled import CoupledChannel, mixed_mode, scattering
from kipi.si.losses import Foil, LossSettings, dielectric_factor, foil_impedance, group_delay_ps
from kipi.si.solver import Settings, _merge_uniform, _transfer, reflection, simulate


def line_abcd(z, y, reference=50.):
    propagation = np.sqrt(z * y)
    factor = np.ones_like(propagation)
    np.divide(np.sinh(propagation), propagation, out=factor, where=abs(propagation) > 1e-15)
    b, c = z * factor, y * factor
    denominator = 2 * np.cosh(propagation) + b / reference + c * reference
    return (b / reference - c * reference) / denominator, 2 / denominator


def test_slab_dc_skin_limit_and_existing_diffusion_solution():
    cfg, foil = LossSettings(True, tan_delta=0.), Foil(100., .2, .035)
    rho = cfg.rho_uohm_cm * 1e-5
    assert foil_impedance(0., foil, cfg) == pytest.approx(rho * 100 / (.2 * .035))
    for f in (1., 1e3, 1e6, 1e9, 1e12):
        actual = foil_impedance(2j * np.pi * f, foil, cfg)
        expected = slab_impedance(rho, .035, 2 * np.pi * f)[0] * 100 / .2
        assert actual == pytest.approx(expected, rel=1e-10)
    z = foil_impedance(2j * np.pi * np.array([1e9, 4e9]), foil, cfg)
    assert z[1] / z[0] == pytest.approx(2.)
    assert z[0].real == pytest.approx(z[0].imag)
    with pytest.raises(ValueError, match="线宽"):
        foil_impedance(1j, Foil(1, 0, .035), cfg)


def test_causal_dielectric_against_positive_debye_spectrum():
    cfg = LossSettings(True)
    cfg.validate()
    anchor = dielectric_factor(2j * np.pi * 1e9, cfg)
    assert anchor == pytest.approx(1 - .02j, rel=1e-12)
    s = 2j * np.pi * np.geomspace(1, 1e14, 40) + 100.
    # Independent numerical integral of passive Debye relaxations, uniform in ln(ω).
    lo, hi = np.log(2 * np.pi * np.array([cfg.low_hz, cfg.high_hz]))
    integral, _ = quad_vec(lambda u: np.exp(u) / (s + np.exp(u)), lo, hi)
    ref_integral, _ = quad_vec(lambda u: np.exp(u) / (2j*np.pi*1e9 + np.exp(u)), lo, hi)
    strength = cfg.tan_delta / -ref_integral.imag
    infinity = 1 - strength * ref_integral.real
    expected = infinity + strength * integral
    np.testing.assert_allclose(dielectric_factor(s, cfg), expected, rtol=1e-12)
    assert np.min((s * expected).real) > 0
    np.testing.assert_allclose(dielectric_factor(s.conj(), cfg), expected.conj(), rtol=1e-12)
    assert dielectric_factor(0., cfg).imag == 0
    with pytest.raises(ValueError, match="非正"):
        replace(cfg, tan_delta=.5).validate()


def single_line(length=150., width=.15, delay=1.):
    return Channel([Section(0, 1, (0, 0), (length, 0), 3, 50., delay, length, width, .035)], 1)


def test_single_lossy_transfer_and_tdr_against_abcd():
    cfg, channel = LossSettings(True), single_line()
    f = np.r_[0, np.geomspace(1e3, 20e9, 70)]
    s = 1e-3 + 2j * np.pi * f
    foil = Foil(150., .15, .035)
    z = s * 50e-9 + foil_impedance(s, foil, cfg)
    y = s * 20e-12 * dielectric_factor(s, cfg)
    r, transmission = line_abcd(z, y)
    np.testing.assert_allclose(reflection(channel, f, 50., 50., losses=cfg), r, atol=2e-12)
    yin, gain = _transfer(channel, {1}, s * 1e-9, 1/50., cfg)
    np.testing.assert_allclose(2 * gain / (1 + 50 * yin), transmission, atol=2e-12)
    assert abs(transmission[-1]) < abs(transmission[10])
    # Merging must retain conductor length even around corners.
    first = replace(channel.sections[0], b=(75., 0), length_mm=75., flight_ns=.5)
    second = replace(first, parent=1, child=2, a=(75., 0), b=(75., 75.))
    merged = _merge_uniform(Channel([first, second], 2), cfg)
    assert merged.sections[0].length_mm == 150.
    np.testing.assert_allclose(reflection(merged, f, 50., 50., losses=cfg), r, atol=2e-12)


def test_time_response_causality_and_loaded_dc_limit():
    channel = single_line()
    cfg = Settings(rise_ps=100, driver_ohm=50., series_ohm=(0.,), load_ohm=50., load_pf=0.,
                   losses=LossSettings(True, rho_uohm_cm=3.))
    result = simulate(channel, cfg)
    dc_r = 3e-5 * 150 / (.15 * .035)
    final = cfg.high_v * 50 / (100 + dc_r)
    assert result.receiver_v[0, -1] == pytest.approx(final, rel=.004)
    # Earliest wavefront uses the high-frequency capacitance limit, not the nominal delay.
    fastest = float(np.sqrt(dielectric_factor(1e30, cfg.losses).real))
    early = result.receiver_v[0, result.time_ns < .9 * fastest]
    assert np.max(abs(early)) < .002 * cfg.high_v
    ideal = simulate(channel, replace(cfg, losses=LossSettings()))
    assert result.receiver_v[0, -1] < ideal.receiver_v[0, -1]
    assert np.all(np.isfinite(result.tdr_ohm))


def test_lossy_coupled_modes_reciprocity_passivity_and_reference():
    f = np.r_[0., np.geomspace(1e5, 10e9, 91)]
    s = 2j * np.pi * f
    cfg = LossSettings(True)
    foil = Foil(100, .15, .035)
    l = np.array([[40., 8.], [8., 40.]]) * 1e-9
    c = np.array([[16., -4.], [-4., 16.]]) * 1e-12
    channel = CoupledChannel([(l, c)], ([], []), (100., 100.), [], 1, [(foil, foil)])
    result = scattering(channel, f, losses=cfg)
    mm = mixed_mode(result)
    zi = foil_impedance(s, foil, cfg)
    odd = line_abcd(s * 32e-9 + zi, s * 20e-12 * dielectric_factor(s, cfg))
    even = line_abcd(s * 48e-9 + zi, s * 12e-12 * dielectric_factor(s, cfg))
    np.testing.assert_allclose(mm[:, 1, 0], odd[1], atol=2e-12)
    np.testing.assert_allclose(mm[:, 0, 0], odd[0], atol=2e-12)
    np.testing.assert_allclose(result[:, 3, 0], (even[1] - odd[1]) / 2, atol=2e-12)
    np.testing.assert_allclose(result, result.transpose(0, 2, 1), atol=2e-12)
    assert np.linalg.svd(result, compute_uv=False).max() <= 1 + 2e-12
    assert np.linalg.svd(result[-1], compute_uv=False).max() < .9
    assert abs(mm[:, 3, 0]).max() < 2e-12
    # Independently subdividing the physical line must not change the solution.
    divided = replace(channel, lc=[(l / 13, c / 13)] * 13,
                      foils=[(replace(foil, length_mm=100/13),) * 2] * 13)
    np.testing.assert_allclose(scattering(divided, f, losses=cfg), result, atol=2e-12)
    # Perfect-conductor and lossless defaults also work on analytical channels with no geometry.
    no_geometry = replace(channel, foils=[])
    with pytest.raises(ValueError, match="铜厚"):
        scattering(no_geometry, f, losses=cfg)
    assert np.all(np.isfinite(scattering(no_geometry, f, losses=replace(cfg, rho_uohm_cm=0))))


def test_high_attenuation_scattering_is_stable():
    foil = Foil(3000., .01, .018)
    channel = CoupledChannel([(np.eye(2)*1e-6, np.eye(2)*4e-10)], ([], []),
                             (3000., 3000.), [], 0, [(foil, foil)])
    cfg = LossSettings(True, rho_uohm_cm=10., tan_delta=.1)
    s = scattering(channel, np.array([1e9, 2e9]), losses=cfg)
    assert np.all(np.isfinite(s)) and abs(s[:, 2:, :2]).max() < 1e-12
    assert np.linalg.svd(s, compute_uv=False).max() < 1.


def test_group_delay_and_null_mask():
    f = np.linspace(1e6, 10e9, 101)
    wave = .7 * np.exp(-2j * np.pi * f * .12e-9)
    np.testing.assert_allclose(group_delay_ps(f, wave), 120., atol=1e-9)
    wave[50] = 0
    assert np.all(np.isnan(group_delay_ps(f, wave)[49:52]))
