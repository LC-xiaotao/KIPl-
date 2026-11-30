"""Device cascade against independent ABCD chains, reference changes and energy bounds."""

from dataclasses import replace

import numpy as np
import pytest

from kipi.core.model.touchstone import write
from kipi.core.progress import Canceled, ProgressReporter
from kipi.si.components import (
    ModelSpec, cascade_models, channel_interval, ordered_specs, prepare_models,
)
from kipi.si.coupled import CoupledChannel, scattering
from kipi.si.losses import Foil, LossSettings


def line(f, delay, z=50.):
    theta = 2 * np.pi * f * delay
    result = np.zeros((len(f), 2, 2), complex)
    result[:, 0, 0] = result[:, 1, 1] = np.cos(theta)
    result[:, 0, 1] = 1j * z * np.sin(theta)
    result[:, 1, 0] = 1j * np.sin(theta) / z
    return result


def device(f, resistance=6., inductance=.35e-9, capacitance=.3e-12):
    """Series R/L followed by shunt C; reversal is intentionally not equivalent."""
    z, y = resistance + 2j*np.pi*f*inductance, 2j*np.pi*f*capacitance
    result = np.zeros((len(f), 2, 2), complex)
    result[:, 0, 0], result[:, 0, 1] = 1 + z*y, z
    result[:, 1, 0], result[:, 1, 1] = y, 1
    return result


def abcd_s(abcd, references=(50., 50.)):
    """Textbook power-wave equations with independent real reference impedances."""
    a, b, c, d = (abcd[:, i, j] for i, j in ((0, 0), (0, 1), (1, 0), (1, 1)))
    r1, r2 = references
    den = a*r2 + b + c*r1*r2 + d*r1
    result = np.empty_like(abcd)
    result[:, 0, 0] = (a*r2 + b - c*r1*r2 - d*r1) / den
    result[:, 1, 1] = (-a*r2 + b - c*r1*r2 + d*r1) / den
    result[:, 1, 0] = 2*np.sqrt(r1*r2) / den
    result[:, 0, 1] = 2*(a*d - b*c)*np.sqrt(r1*r2) / den
    return result


def four_port(p, n):
    result = np.zeros((len(p), 4, 4), complex)
    for s, indices in ((p, (0, 2)), (n, (1, 3))):
        for i, row in enumerate(indices):
            for j, col in enumerate(indices):
                result[:, row, col] = s[:, i, j]
    return result


def board(delay=.4e-9):
    foil = Foil(60., .2, .035)
    return CoupledChannel([(np.eye(2)*50*delay, np.eye(2)*delay/50)],
                          ([], []), (60., 60.), [], 0, [(foil, foil)], [(0., 1.)])


def test_multiple_devices_against_independent_noncommuting_abcd(tmp_path):
    f = np.linspace(0, 10e9, 211)
    a, b = device(f), device(f, 12., .1e-9, .7e-12)
    file_a = write(tmp_path / "a.s2p", f, abcd_s(a))
    file_b = write(tmp_path / "b.s2p", f, abcd_s(b))
    specs = [ModelSpec(str(file_a), (0, 1), .25, .25, "p"),
             ModelSpec(str(file_b), (0, 1), .25, .25, "p")]
    prepared = prepare_models(specs, f)
    actual = cascade_models(board(), f, prepared)
    expected = four_port(abcd_s(line(f, .1e-9) @ a @ b @ line(f, .3e-9)),
                         abcd_s(line(f, .4e-9)))
    np.testing.assert_allclose(actual, expected, atol=4e-11)
    reversed_order = cascade_models(board(), f, prepare_models(specs[::-1], f))
    assert abs(actual - reversed_order).max() > .1
    assert np.linalg.svd(actual, compute_uv=False).max() < 1 + 1e-11
    np.testing.assert_allclose(actual, actual.transpose(0, 2, 1), atol=3e-11)
    # Interpolation followed by unequal-reference renormalization is checked below;
    # provenance must identify this file independently from its display label.
    assert len(prepared[0].metadata["sha256_utf8"]) == 64
    assert prepared[0].metadata["ports"] == [1, 2]
    assert prepared[0].metadata["causality_checked"] is False


def test_position_changes_round_trip_reflection_and_n_scope(tmp_path):
    f = np.linspace(1e6, 5e9, 91)
    s = abcd_s(device(f, 20., 0., 0.))
    file = write(tmp_path / "series-r.s2p", f, s)
    spec = ModelSpec(str(file), (0, 1), .25, .25, "n")
    near = cascade_models(board(), f, prepare_models([spec], f))
    far = cascade_models(board(), f, prepare_models([replace(spec, start=.75, stop=.75)], f))
    np.testing.assert_allclose(far[:, 1, 1] / near[:, 1, 1],
                               np.exp(-2j*np.pi*f*.4e-9), atol=1e-11)
    np.testing.assert_allclose(near[:, 0, 0], 0., atol=1e-12)
    np.testing.assert_allclose(far[:, 3, 1], near[:, 3, 1], atol=1e-12)


def test_ideal_insertion_and_replacement_remove_exact_geometry_and_loss(tmp_path):
    f = np.linspace(0, 10e9, 81)
    ideal = abcd_s(line(f, 0.))
    file = write(tmp_path / "through.s4p", f, four_port(ideal, ideal))
    original = board()
    l, c = original.lc[0]
    foil = original.foils[0][0]
    # An extraction boundary lies inside the replacement, both end slices are partial.
    divided = replace(original, lc=[(l*.3, c*.3), (l*.7, c*.7)],
                      foils=[(replace(foil, length_mm=18.),)*2,
                             (replace(foil, length_mm=42.),)*2], spans=[(0., .3), (.3, 1.)])
    for cfg in (LossSettings(), LossSettings(True)):
        spec = ModelSpec(str(file), start=.25, stop=.25)
        inserted = cascade_models(divided, f, prepare_models([spec], f), losses=cfg)
        np.testing.assert_allclose(inserted, scattering(original, f, losses=cfg), atol=2e-11)
        spec = replace(spec, start=.2, stop=.7)
        shortened = replace(original, lc=[(l*.5, c*.5)],
                            foils=[(replace(foil, length_mm=30.),)*2])
        replaced = cascade_models(divided, f, prepare_models([spec], f), losses=cfg)
        np.testing.assert_allclose(replaced, scattering(shortened, f, losses=cfg), atol=2e-11)
    extracted = channel_interval(divided, .2, .7)
    assert sum(pair[0].length_mm for pair in extracted.foils) == pytest.approx(30.)
    # Replacing everything is allowed, with no residual PCB delay/loss.
    spec = replace(spec, start=0., stop=1.)
    np.testing.assert_allclose(cascade_models(divided, f, prepare_models([spec], f)),
                               four_port(ideal, ideal), atol=1e-12)


def test_four_port_order_and_unequal_reference_renormalization(tmp_path):
    f = np.linspace(0, 8e9, 97)
    abcd_p, abcd_n = device(f), device(f, 2., .7e-9, .2e-12)
    original = four_port(abcd_s(abcd_p, (40., 70.)), abcd_s(abcd_n, (60., 80.)))
    z0 = np.array([40., 60., 70., 80.])
    order = [2, 0, 3, 1]
    file = write(tmp_path / "ordered.ts", f, original[:, order, :][:, :, order])
    data = file.read_text(encoding="ascii")
    header = ("[Version] 2.0\n[Number of Ports] 4\n[Reference] "
              + " ".join(str(z) for z in z0[order]) + "\n[Network Data]\n")
    file.write_text(header + data + "\n[End]\n", encoding="ascii")
    spec = ModelSpec(str(file), tuple(int(p) for p in np.argsort(order)), 0., 1.)
    actual = cascade_models(board(), f, prepare_models([spec], f, 50.))
    expected = four_port(abcd_s(abcd_p), abcd_s(abcd_n))
    np.testing.assert_allclose(actual, expected, atol=3e-11)
    # Reversing an asymmetric 2-port must reverse both reflection ports.
    file = write(tmp_path / "reverse.s2p", f, abcd_s(abcd_p, (75., 75.)), 75.)
    spec = ModelSpec(str(file), (1, 0), 0., 1., "both")
    prepared = prepare_models([spec], f)
    expected2 = abcd_s(abcd_p)[:, ::-1, ::-1]
    np.testing.assert_allclose(cascade_models(board(), f, prepared),
                               four_port(expected2, expected2), atol=3e-11)


def test_coupled_model_preserves_reciprocity_and_passivity(tmp_path):
    f = np.linspace(0, 6e9, 123)
    # Independent even/odd modal circuits mixed into a four-port device.
    transform = np.array([[1, 1], [1, -1]]) / np.sqrt(2)
    rotation = np.kron(np.eye(2), transform)
    s = four_port(abcd_s(device(f, 7., .2e-9, .2e-12)),
                  abcd_s(device(f, 3., .6e-9, .5e-12)))
    coupled = rotation @ s @ rotation.T
    file = write(tmp_path / "coupled.s4p", f, coupled)
    spec = ModelSpec(str(file), start=.4, stop=.6)
    result = cascade_models(board(), f, prepare_models([spec], f), losses=LossSettings(True))
    assert abs(result[:, 1, 0]).max() > .01
    assert np.linalg.svd(result, compute_uv=False).max() < 1 + 1e-10
    np.testing.assert_allclose(result, result.transpose(0, 2, 1), atol=1e-10)


def test_reject_invalid_mapping_overlap_band_active_model_and_stale_sweep(tmp_path):
    f = np.array([1e6, 1e9, 3e9])
    file = write(tmp_path / "device.s2p", f, abcd_s(device(f)))
    spec = ModelSpec(str(file), (0, 1), scope="both")
    for change, match in ((dict(ports=(0, 0)), "映射"), (dict(start=-.1), "位置"),
                          (dict(start=.1, stop=.9, scope="p"), "只支持插入")):
        with pytest.raises(ValueError, match=match):
            prepare_models([replace(spec, **change)], f)
    with pytest.raises(ValueError, match="重叠"):
        ordered_specs([replace(spec, start=.2, stop=.7), spec])
    with pytest.raises(ValueError, match="4 端口"):
        prepare_models([ModelSpec(str(file))], f)
    with pytest.raises(ValueError, match="覆盖"):
        prepare_models([spec], np.array([0., 4e9]))
    prepared = prepare_models([spec], f)
    with pytest.raises(ValueError, match="重新准备"):
        cascade_models(board(), f * .5, prepared)
    with pytest.raises(ValueError, match="重新准备"):
        cascade_models(board(), f, prepared, 75.)
    write(file, f, 2 * np.broadcast_to(np.eye(2), (len(f), 2, 2)))
    with pytest.raises(ValueError, match="无源"):
        prepare_models([spec], f)
    progress = ProgressReporter()
    progress.cancel()
    with pytest.raises(Canceled):
        prepare_models([spec], f, progress=progress)
    with pytest.raises(Canceled):
        cascade_models(board(), f, prepared, progress=progress)


def test_interpolation_keeps_passivity_and_checks_out_of_band_samples(tmp_path):
    source_f = np.array([0., 5e9, 10e9])
    file = write(tmp_path / "coarse.s2p", source_f, abcd_s(device(source_f)))
    spec = ModelSpec(str(file), (0, 1), scope="both")
    f = np.linspace(1e6, 9e9, 121)
    model = prepare_models([spec], f)[0]
    assert np.linalg.svd(model.s, compute_uv=False).max() < 1 + 1e-11
    invalid = abcd_s(device(source_f))
    invalid[-1] = np.eye(2)*1.1
    write(file, source_f, invalid)
    with pytest.raises(ValueError, match="无源"):
        prepare_models([spec], np.array([1e6, 1e9]))
