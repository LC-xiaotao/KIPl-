"""Four-port quasi-TEM coupled lines and mixed-mode scattering parameters.

Port order is P near, N near, P far, N far. Each extracted slice stores integrated
L and C. Unequal route lengths scale each row/column by sqrt(length) to retain
reciprocity, passivity and each conductor's uncoupled delay. Optional losses use
signal-foil internal impedance and causal effective dielectric dispersion.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from kipi.core.model.touchstone import read
from kipi.core.progress import NULL
from kipi.noise.extract.capacitive import BoardCuts, Segment, split_tracks
from kipi.noise.extract.xsection import GROUND, VICTIM, Rect, solve_matrix
from kipi.si.channel import Channel, Section, _topology
from kipi.si.losses import LOSSLESS, Foil, dielectric_factor, foil_impedance


@dataclass
class CoupledChannel:
    lc: list[tuple[np.ndarray, np.ndarray]]
    routes: tuple[list[Segment], list[Segment]]
    lengths_mm: tuple[float, float]
    notes: list[str]
    coupled_slices: int
    foils: list[tuple[Foil, Foil]] = field(default_factory=list)
    spans: list[tuple[float, float]] = field(default_factory=list)


def _route(snap, net, tx, rx, progress):
    if any(any(z.filled.values()) for z in snap.items_on_net(net)[3]):
        raise ValueError("耦合通道需由走线、焊盘和过孔组成，信号铺铜暂不支持。")
    edges, receiver = _topology(snap, net, split_tracks(snap, net, 2.), tx, rx, progress)
    sections = [Section(a, b, *((s.b, s.a) if reverse else (s.a, s.b)),
                        s.layer, 0, 0) for a, b, s, reverse in edges]
    path = Channel(sections, receiver).route()
    if len(path) != len(edges):
        raise ValueError("四端口提取需选择两条点对点通道，当前网络含支线。")
    widths = {b: s.width_mm for _, b, s, _ in edges}
    return [Segment(s.a, s.b, s.layer, widths[s.child]) for s in path]


def _at(route, fractions, u):
    i = min(np.searchsorted(fractions, u, side="right") - 1, len(route) - 1)
    s = route[i]
    fraction = (u - fractions[i]) / (fractions[i + 1] - fractions[i])
    point = np.array(s.a) + fraction * np.subtract(s.b, s.a)
    direction = np.subtract(s.b, s.a) / s.length_mm
    return s, point, direction


def extract_pair(snap, nets, reference, txs, rxs, default_er=4.3, progress=NULL):
    if (len(nets) != 2 or len(txs) != 2 or len(rxs) != 2 or len(set(nets)) != 2
            or reference in nets or not reference):
        raise ValueError("请选择两个不同信号网络及独立的参考网络。")
    progress.stage("提取差分收发路径")
    routes = tuple(_route(snap, net, tx, rx, progress) for net, tx, rx in zip(nets, txs, rxs))
    lengths = tuple(sum(s.length_mm for s in route) for route in routes)
    fractions = [np.r_[0., np.cumsum([s.length_mm for s in route])] / length
                 for route, length in zip(routes, lengths)]
    # Union of both routes' boundaries retains corners, width changes and layer changes.
    stations = np.unique(np.concatenate(fractions))
    window = max(3., 4 * snap.stackup.board_thickness_mm)
    cuts = [BoardCuts(snap, net, [], window, default_er, reference) for net in nets]
    cache = {}
    matrices, foils, spans, coupled = [], [], [], 0
    progress.stage("提取双导体电容与电感矩阵")
    for index, (lo, hi) in enumerate(zip(stations, stations[1:])):
        progress.check_cancel()
        if hi - lo < 1e-9:
            continue
        a, pa, da = _at(routes[0], fractions[0], (lo + hi) / 2)
        b, pb, db = _at(routes[1], fractions[1], (lo + hi) / 2)
        along = float(np.dot(pb - pa, da))
        offset = pb - pa
        across = float(da[0] * offset[1] - da[1] * offset[0])
        aligned = (np.dot(da, db) > .95 and abs(along) <= max(.25, a.width_mm + b.width_mm)
                   and abs(across) + b.width_mm / 2 < window)
        samples = []
        for segment, point, direction, cut in zip((a, b), (pa, pb), (da, db), cuts):
            probe = Segment(tuple(point - direction * .001), tuple(point + direction * .001),
                            segment.layer, segment.width_mm)
            rects, bands, box = cut.section(probe)
            if not any(r.group == GROUND for r in rects):
                raise ValueError("所选通道局部缺少参考铜，无法提取耦合参数。")
            samples.append((rects, bands, box))
        if aligned:
            rects, bands, box = samples[0]
            layer = snap.stackup.layer(b.layer)
            other = Rect(across - b.width_mm / 2, across + b.width_mm / 2,
                         layer.z_bottom_mm, layer.z_top_mm, "second")
            first = rects[0]
            if (min(first.x1, other.x1) > max(first.x0, other.x0)
                    and min(first.z1, other.z1) > max(first.z0, other.z0)):
                raise ValueError("所选信号的截面铜重叠，请检查网络、端口和布线。")
            # A projected neighbouring trace must not cut through reference copper.
            # At bends the projection can fail although the original board is valid.
            aligned = not any(min(r.x1, other.x1) > max(r.x0, other.x0)
                              and min(r.z1, other.z1) > max(r.z0, other.z0)
                              for r in rects if r.group == GROUND)
        if aligned:
            rects = [*rects, other]
            key = (tuple(rects), tuple(bands), box)
            if key not in cache:
                cache[key] = solve_matrix(rects, bands, box, (VICTIM, "second"))
            c, l = cache[key]
            coupled += 1
        else:
            diagonal = []
            for rects, bands, box in samples:
                key = (tuple(rects), tuple(bands), box)
                if key not in cache:
                    cache[key] = solve_matrix(rects, bands, box, (VICTIM,))
                diagonal.append(cache[key])
            c = np.diag([m[0][0, 0] for m in diagonal])
            l = np.diag([m[1][0, 0] for m in diagonal])
        scale = np.sqrt(np.array(lengths) * (hi - lo))
        matrices.append((l * np.outer(scale, scale), c * np.outer(scale, scale)))
        spans.append((float(lo), float(hi)))
        foils.append(tuple(Foil(length * (hi - lo), segment.width_mm,
                                snap.stackup.layer(segment.layer).thickness_mm)
                           for length, segment in zip(lengths, (a, b))))
        progress.fraction((index + 1) / (len(stations) - 1))
    notes = [
        "准 TEM 截面模型，未指定器件模型的过孔和焊盘按理想连接处理。",
        "两路径按归一化长度配对采样；局部平行且纵向对齐的段使用耦合矩阵。",
        f"{len(matrices) - coupled}/{len(matrices)} 段采用独立线近似，弯角及分离段的三维耦合未计入。",
    ]
    return CoupledChannel(matrices, routes, lengths, notes, coupled, foils, spans)


def scattering(channel, frequencies, reference=50., progress=NULL, *, losses=LOSSLESS):
    """Reciprocal coupled lines, with a stable scattering cascade when losses are on."""
    f = np.asarray(frequencies, float)
    if (not np.isfinite(reference) or reference <= 0 or f.ndim != 1 or not f.size
            or np.any(~np.isfinite(f)) or np.any(f < 0)):
        raise ValueError("频率和端口参考阻抗无效。")
    if not channel.lc:
        raise ValueError("通道没有可求解的走线截面。")
    losses.validate()
    if losses.active:
        return _lossy_scattering(channel, f, reference, losses, progress)
    transfer = np.tile(np.eye(4, dtype=complex), (len(f), 1, 1))
    for index, (l, c) in enumerate(channel.lc):
        progress.check_cancel()
        for matrix in (l, c):
            if (matrix.shape != (2, 2) or not np.all(np.isfinite(matrix))
                    or not np.allclose(matrix, matrix.T, rtol=1e-9, atol=0)
                    or np.linalg.eigvalsh(matrix).min() <= 0):
                raise ValueError("耦合电容和电感必须是有限的对称正定 2×2 矩阵。")
        generator = np.block([[np.zeros((2, 2)), -l / reference],
                              [-c * reference, np.zeros((2, 2))]])
        eigenvalues, vectors = np.linalg.eig(generator)
        if np.max(np.abs(eigenvalues.imag)) > 1e-15:
            raise ValueError("耦合矩阵产生无效传播模式。")
        phase = np.exp(2j * np.pi * f[:, None] * eigenvalues[None, :])
        section = (vectors[None, :, :] * phase[:, None, :]) @ np.linalg.inv(vectors)
        transfer = section @ transfer
        progress.fraction((index + 1) / len(channel.lc))
    return _from_transfer(transfer)


def _from_transfer(transfer):
    a, b = transfer[:, :2, :2], transfer[:, :2, 2:]
    c, d = transfer[:, 2:, :2], transfer[:, 2:, 2:]
    k, h = a - b - c + d, a + b - c - d
    identity = np.broadcast_to(np.eye(2), k.shape)
    near = np.linalg.solve(k, -h)
    backward = np.linalg.solve(k, 2 * identity)
    out = np.empty_like(transfer)
    out[:, :2, :2], out[:, :2, 2:] = near, backward
    out[:, 2:, :2] = a + b + (a - b) @ near
    out[:, 2:, 2:] = (a - b) @ backward - identity
    return out


def _cascade(a, b):
    """Redheffer product with internal far-a / near-b ports eliminated."""
    a11, a12, a21, a22 = a[:, :2, :2], a[:, :2, 2:], a[:, 2:, :2], a[:, 2:, 2:]
    b11, b12, b21, b22 = b[:, :2, :2], b[:, :2, 2:], b[:, 2:, :2], b[:, 2:, 2:]
    k = np.eye(2) - a22 @ b11
    x, y = np.linalg.solve(k, a21), np.linalg.solve(k, a22 @ b12)
    out = np.empty_like(a)
    out[:, :2, :2], out[:, :2, 2:] = a11 + a12 @ b11 @ x, a12 @ (b12 + b11 @ y)
    out[:, 2:, :2], out[:, 2:, 2:] = b21 @ x, b22 + b21 @ y
    return out


def _lossy_scattering(channel, f, reference, losses, progress):
    from scipy.linalg import expm
    if losses.rho_uohm_cm and len(channel.foils) != len(channel.lc):
        raise ValueError("有损仿真缺少各截面的线宽和铜厚，请重新从 PCB 提取通道。")
    output = np.empty((len(f), 4, 4), complex)
    for start in range(0, len(f), 64):
        frequencies = f[start:start + 64]
        s = 2j * np.pi * frequencies
        dielectric = dielectric_factor(s, losses)
        through = np.zeros((len(s), 4, 4), complex)
        through[:, :2, 2:] = through[:, 2:, :2] = np.eye(2)
        for index, (l, c) in enumerate(channel.lc):
            progress.check_cancel()
            for matrix in (l, c):
                if (matrix.shape != (2, 2) or not np.all(np.isfinite(matrix))
                        or not np.allclose(matrix, matrix.T, rtol=1e-9, atol=0)
                        or np.linalg.eigvalsh(matrix).min() <= 0):
                    raise ValueError("耦合电容和电感必须是有限的对称正定 2×2 矩阵。")
            z = s[:, None, None] * l
            if losses.rho_uohm_cm:
                for conductor, foil in enumerate(channel.foils[index]):
                    z[:, conductor, conductor] += foil_impedance(s, foil, losses)
            y = (s * dielectric)[:, None, None] * c
            generator = np.zeros((len(s), 4, 4), complex)
            generator[:, :2, 2:] = -z / reference
            generator[:, 2:, :2] = -y * reference
            # Bound each local transfer matrix, then cascade S matrices. Long lossy
            # channels must not subtract exponentially large forward/backward waves.
            subdivisions = max(1, int(np.ceil(np.max(np.sum(abs(generator), axis=2)) / 4)))
            if subdivisions > 4096:
                raise ValueError("截面电长度过大，请缩小频率范围或使用更短的通道分段。")
            section = _from_transfer(expm(generator / subdivisions))
            # Repeated squaring avoids thousands of identical cascades at high loss.
            count = subdivisions
            while count:
                progress.check_cancel()
                if count & 1:
                    through = _cascade(through, section)
                count //= 2
                if count:
                    section = _cascade(section, section)
            progress.fraction((start + len(s) * (index + 1) / len(channel.lc)) / len(f))
        output[start:start + len(s)] = through
    if not np.all(np.isfinite(output)):
        raise ValueError("有损通道计算产生非有限结果，请检查几何和损耗参数。")
    return output


def mixed_mode(s):
    """Power waves ordered d-near, d-far, c-near, c-far; Zdiff=2Z, Zcommon=Z/2."""
    transform = np.array([[1, -1, 0, 0], [0, 0, 1, -1],
                          [1, 1, 0, 0], [0, 0, 1, 1]]) / np.sqrt(2)
    return transform @ s @ transform.T


def measured_scattering(path, ports, frequencies, reference):
    """Reorder and renormalize measured single-ended four-port data before comparison."""
    frequencies = np.asarray(frequencies, float)
    if (frequencies.ndim != 1 or not frequencies.size or np.any(~np.isfinite(frequencies))
            or np.any(frequencies < 0) or np.any(np.diff(frequencies) <= 0)
            or not np.isfinite(reference) or reference <= 0):
        raise ValueError("比较频率和参考阻抗无效。")
    network = read(path)
    if network.n_ports != 4 or sorted(ports) != [0, 1, 2, 3]:
        raise ValueError("需要四端口文件，端口映射必须是 1、2、3、4 的排列。")
    f = network.freqs_hz
    if (len(f) < 2 or not np.all(np.isfinite(f)) or np.any(np.diff(f) <= 0)
            or np.any(~np.isfinite(network.z0)) or np.any(~np.isfinite(network.s))
            or not network.covers(frequencies[0], frequencies[-1])):
        raise ValueError("测量频率需严格递增且覆盖整个比较频段，参考阻抗必须有限。")
    s = network.s_at(frequencies)[:, ports, :][:, :, ports]
    ratio = np.sqrt(reference / network.z0[ports])
    a, b = np.diag((ratio + 1 / ratio) / 2), np.diag((ratio - 1 / ratio) / 2)
    return np.linalg.solve(a - s @ b, s @ a - b)
