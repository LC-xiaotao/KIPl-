"""Finite NRZ records for nonlinear integration, with explicit overlap policy.

Isolated edges retain raw weights. Repeated edges close small extraction endpoint
errors independently per coefficient, then superpose increments; never impose
ku+kd=1 or clip weights. Overlapping intrinsic transitions require explicit opt-in.
This behavioral stitching is not a transistor-level overclocking model.
"""

import numpy as np

from kipi.si.time_domain import prbs7


def pattern_bits(cfg):
    if cfg.pattern == "prbs7":
        bits = prbs7()
    elif cfg.pattern == "clock":
        bits = np.tile([0, 1], 16)
    elif cfg.pattern == "bits":
        if not 4 <= len(cfg.bits) <= 512 or set(cfg.bits) != {"0", "1"}:
            raise ValueError("自定义码型需为含 0 和 1 的 4–512 位二进制字符串。")
        bits = np.array([int(b) for b in cfg.bits])
    else:
        raise ValueError("未知非线性码型。")
    if cfg.reverse:
        bits = 1-bits
    warmup = np.resize(bits, int(np.ceil(cfg.warmup_bits/len(bits)))*len(bits))[-cfg.warmup_bits:]
    return np.r_[warmup, bits, bits[:2]], bits


def pattern_duration(cfg, rising, falling, channel):
    bits, _ = pattern_bits(cfg)
    delay = max(rising.time_s[-1], falling.time_s[-1])
    flight = sum(float(np.sqrt(np.linalg.eigvals(l@c).real.max())) for l, c in channel.lc)
    return len(bits)/cfg.rate_gbps+2*(delay+flight)*1e9+abs(cfg.eye_shift_ns)


def drive_commands(cfg):
    """Logic activation times shared by V-T weighting and driver submodels."""
    if cfg.pattern == "edge":
        high = int(not cfg.reverse)
        return [(0., (high, 1-high))]
    bits, _ = pattern_bits(cfg)
    ui = 1e-9/cfg.rate_gbps
    transitions = np.flatnonzero(np.diff(np.r_[1-bits[0], bits]))
    return [(index*ui, (int(bits[index]), 1-int(bits[index]))) for index in transitions]


def weights_for(time, cfg, rising, falling):
    if cfg.pattern == "edge":
        edges = (falling, rising) if cfg.reverse else (rising, falling)
        weights = np.stack([np.stack([np.interp(time, e.time_s, e.weights[:, i])
                                     for i in range(2)], axis=-1) for e in edges], axis=1)
        return weights, dict(kind="single complementary edge; raw V-T timing and weights")
    bits, measured = pattern_bits(cfg)
    ui = 1e-9/cfg.rate_gbps
    commands = drive_commands(cfg)
    weights = np.empty((len(time), 2, 2))
    overlap, maximum_adjustment, support = 0, 0., {}
    for e in (rising, falling):
        first, last = e.weights[[0, -1]]
        start = np.array([0., 1.]) if e.edge == "rising" else np.array([1., 0.])
        end = 1-start
        error = float(abs(e.weights[[0, -1]]-np.array([start, end])).max())
        if error > .005:
            raise ValueError("连续码型要求 V-T 起止系数误差 ≤ 0.005；不能用较大修正强制闭合周期。")
        normalized = start+(e.weights-first)/(last-first)*(end-start)
        maximum_adjustment = max(maximum_adjustment, float(abs(normalized-e.weights).max()))
        active = (np.max(abs(normalized-start), axis=1) > .005) & (
                  np.max(abs(normalized-end), axis=1) > .005)
        if not active.any():
            raise ValueError("V-T 缺少可解析的连续边沿。")
        indices = np.flatnonzero(active)
        support[e.edge] = normalized, e.time_s[indices[0]], e.time_s[indices[-1]]
    for leg in range(2):
        initial = bits[0] if leg else 1-bits[0]
        weights[:, leg, :] = [initial, 1-initial]
        previous_end = -np.inf
        for command, levels in commands:
            high = levels[leg]
            edge = rising if high else falling
            normalized, start, end = support[edge.edge]
            if command+start < previous_end:
                overlap += 1
            previous_end = command+end
            delta = normalized-normalized[0]
            for coefficient in range(2):
                weights[:, leg, coefficient] += np.interp(time-command, edge.time_s,
                                                          delta[:, coefficient], left=0.)
    if overlap and not cfg.allow_overlap:
        raise ValueError(f"检测到 {overlap} 处本征开关边沿重叠；请降低码率，或明确启用系数叠加近似。")
    if weights.min() < -.25 or weights.max() > 2.:
        raise ValueError("叠加后的开关系数越出 [-0.25, 2]；请降低码率，不裁剪结果。")
    return weights, dict(kind=cfg.pattern, bits=measured.tolist(), warmup_bits=cfg.warmup_bits,
        rate_gbps=cfg.rate_gbps, ui_ns=ui*1e9, overlapping_edges=overlap,
        overlap_approximation_enabled=cfg.allow_overlap,
        coefficient_endpoint_adjustment_max=maximum_adjustment,
        method="independent endpoint closure (<=0.005), additive switching-coefficient increments",
        initial_state="DC before first command", periodic_steady_state_claimed=False,
        warning="finite record; overlap is behavioral approximation, not transistor-calibrated overclocking",
        clipped=False)


def make_eye(result, cfg, rising, falling, channel):
    _, bits = pattern_bits(cfg)
    middle = []
    for edge in (rising, falling):
        delta = abs(edge.weights[:, 0]-edge.weights[0, 0])
        index = np.flatnonzero(delta >= .5*abs(edge.weights[-1, 0]-edge.weights[0, 0]))[0]
        middle.append(edge.time_s[index])
    flight = sum(float(np.sqrt(np.linalg.eigvals(l@c).real.max())) for l, c in channel.lc)
    offset = float(np.mean(middle)+flight)*1e9+cfg.eye_shift_ns
    ui = 1/cfg.rate_gbps
    phase = np.linspace(0., 2., 257)
    samples = (cfg.warmup_bits+np.arange(len(bits)))[:, None]*ui+phase*ui+offset
    if samples.min() < 0 or samples.max() > result["time_ns"][-1]:
        raise ValueError("眼图参考延迟超出已计算时间范围。")
    voltage = result["rx_die_v"][:, 0]-result["rx_die_v"][:, 1]
    eye = np.interp(samples, result["time_ns"], voltage)
    center = eye[:, 64]
    opening = float(center[bits == 1].min()-center[bits == 0].max())
    odt_info = {}
    if getattr(cfg, "odt", None) is not None:
        # An eye that mixes termination modes is a transient stress view, not
        # the steady operating eye of either ODT state.
        fraction = cfg.odt.fractions(samples)
        lo, hi = float(fraction.min()), float(fraction.max())
        odt_info = dict(fraction_range=[lo, hi], mixed_states=hi-lo > 1e-9,
                        interpretation="finite transient eye; may mix ODT states and switching transients")
    return dict(phase_ui=phase, voltage_v=eye, bits=bits,
        metadata=dict(offset_ns=offset, user_shift_ns=cfg.eye_shift_ns,
            alignment="mean V-T coefficient midpoint + LC flight estimate + user shift; no CDR",
            eye_height_at_half_ui_v=opening, warmup_bits=cfg.warmup_bits,
            periodic_steady_state_claimed=False, signal="RX die P minus N", odt=odt_info))
