"""Coupled SI against independent modal line solutions and electrostatic identities."""

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from kipi.ac.solver.physics import EPS0_F_PER_MM, MU0_H_PER_MM
from kipi.core.model.snapshot_io import load
from kipi.core.model.touchstone import write
from kipi.noise.extract.xsection import Band, GROUND, Rect, solve_matrix
from kipi.si.coupled import CoupledChannel, extract_pair, measured_scattering, mixed_mode, scattering


def channel(l, c):
    return CoupledChannel([(np.array(l), np.array(c))], ([], []), (50., 50.), [], 1)


def line_s(z, delay, f, reference=50.):
    theta = 2 * np.pi * f * delay
    den = 2 * np.cos(theta) + 1j * (z / reference + reference / z) * np.sin(theta)
    return 1j * (z / reference - reference / z) * np.sin(theta) / den, 2 / den


def test_matched_lines_delay_skew_and_mode_conversion():
    f = np.linspace(0, 5e9, 101)
    delay = np.array([.3e-9, .4e-9])
    s = scattering(channel(np.diag(50 * delay), np.diag(delay / 50)), f)
    wave = np.exp(-2j * np.pi * f[:, None] * delay)
    assert np.max(abs(s[:, :2, :2])) < 1e-12
    assert np.max(abs(s[:, 1, 0])) < 1e-12
    np.testing.assert_allclose(s[:, 2, 0], wave[:, 0], atol=1e-12)
    mm = mixed_mode(s)
    np.testing.assert_allclose(mm[:, 1, 0], wave.mean(axis=1), atol=1e-12)
    np.testing.assert_allclose(mm[:, 3, 0], (wave[:, 0] - wave[:, 1]) / 2, atol=1e-12)


def test_coupled_line_against_even_odd_modes_and_passivity():
    f = np.linspace(0, 5e9, 117)
    l = np.array([[20., 4.], [4., 20.]]) * 1e-9
    c = np.array([[8., -2.], [-2., 8.]]) * 1e-12
    s = scattering(channel(l, c), f)
    even = line_s(np.sqrt(24e-9 / 6e-12), np.sqrt(24e-9 * 6e-12), f)
    odd = line_s(np.sqrt(16e-9 / 10e-12), np.sqrt(16e-9 * 10e-12), f)
    np.testing.assert_allclose(s[:, 1, 0], (even[0] - odd[0]) / 2, atol=1e-12)
    np.testing.assert_allclose(s[:, 3, 0], (even[1] - odd[1]) / 2, atol=1e-12)
    mm = mixed_mode(s)
    np.testing.assert_allclose(mm[:, 0, 0], odd[0], atol=1e-12)
    np.testing.assert_allclose(mm[:, 1, 0], odd[1], atol=1e-12)
    assert abs(mm[:, 3, 0]).max() < 1e-12
    np.testing.assert_allclose(s, s.transpose(0, 2, 1), atol=1e-12)
    np.testing.assert_allclose(s.conj().transpose(0, 2, 1) @ s,
                               np.broadcast_to(np.eye(4), s.shape), atol=1e-12)
    sliced = channel(l, c)
    sliced.lc = [(l / 7, c / 7)] * 7
    np.testing.assert_allclose(scattering(sliced, f), s, atol=1e-12)


def test_electrostatic_matrix_identity_and_spacing():
    def cross(distance):
        rects = [Rect(-4, 4, -.035, 0, GROUND), Rect(-4, 4, .6, .635, GROUND),
                 Rect(-.1, .1, .28, .315, "p"),
                 Rect(distance - .1, distance + .1, .28, .315, "n")]
        return solve_matrix(rects, [Band(0, .6, 4.2)], (-4, 4, -.2, .8), ("p", "n"))
    c, l = cross(.4)
    far_c, _ = cross(1.5)
    assert c[0, 1] < 0 and l[0, 1] > 0 and abs(far_c[0, 1]) < abs(c[0, 1]) / 10
    assert np.linalg.eigvalsh(c).min() > 0 and np.linalg.eigvalsh(l).min() > 0
    np.testing.assert_allclose(l @ c / (MU0_H_PER_MM * EPS0_F_PER_MM * 4.2),
                               np.eye(2), atol=1e-9)


def pair_board():
    path = Path(__file__).parents[2] / "examples/validation/single_ended_si/stepped_line.kipi.json"
    snap = load(path)
    snap.tracks = [replace(snap.tracks[0], end=(20., 0.))]
    snap.pads[1].position = (20., 0.)
    # Translate both the pad centre and its polygon, retaining actual copper connectivity.
    from kipi.core.model.board import Poly
    snap.pads[1].shapes = {3: [Poly([(19.75, -.25), (20.25, -.25),
                                        (20.25, .25), (19.75, .25)])]}
    snap.tracks += [replace(t, net="CLK_N", start=(t.start[0], .7), end=(t.end[0], .7))
                    for t in list(snap.tracks)]
    snap.pads += [replace(p, id=p.id + "N", net="CLK_N", position=(p.position[0], .7),
                         shapes={3: [Poly([(x, y + .7) for x, y in poly.outline])
                                     for poly in p.shapes[3]]}) for p in list(snap.pads)]
    snap.nets.append(replace(snap.nets[0], name="CLK_N", code=3))
    snap.invalidate_index()
    return snap


def test_extract_real_geometry_pair_and_refuse_stubs():
    snap = pair_board()
    args = (snap, ("CLK", "CLK_N"), "GND", ("TX.1", "TX.1N"), ("RX.1", "RX.1N"))
    r = extract_pair(*args)
    # Ideal terminal pads remove 0.25 mm of trace at each end.
    assert r.lengths_mm == (19.5, 19.5) and r.coupled_slices == len(r.lc)
    assert all(c[0, 1] < 0 for _, c in r.lc)
    s = scattering(r, np.linspace(0, 3e9, 31))
    assert abs(s[:, 1, 0]).max() > 1e-4
    snap.tracks.append(replace(snap.tracks[0], start=(10., 0.), end=(10., 2.)))
    snap.invalidate_index()
    with pytest.raises(ValueError, match="支线"):
        extract_pair(*args)


def test_four_port_measurement_reference_order_and_band_limits(tmp_path):
    f = np.linspace(1e6, 3e9, 91)
    r = channel([[15e-9, 2e-9], [2e-9, 19e-9]], [[8e-12, -1e-12], [-1e-12, 7e-12]])
    s = scattering(r, f, 75.)
    order = [2, 0, 3, 1]
    file = write(tmp_path / "sample.s4p", f, s[:, order, :][:, :, order], 75.)
    actual = measured_scattering(file, np.argsort(order).tolist(), f, 50.)
    np.testing.assert_allclose(actual, scattering(r, f, 50.), atol=2e-11)
    with pytest.raises(ValueError, match="映射"):
        measured_scattering(file, [0, 0, 2, 3], f, 50.)
    with pytest.raises(ValueError, match="覆盖"):
        measured_scattering(file, [0, 1, 2, 3], [0., 4e9], 50.)
    with pytest.raises(ValueError):
        scattering(channel(np.eye(2), -np.eye(2)), f)
