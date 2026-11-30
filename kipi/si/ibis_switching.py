"""Two-fixture IBIS V-T switching recovery and nonlinear resistive-load replay.

Currents are positive into the die. At each time solve
    ku*Ipu(V) + kd*Ipd(V) = -C_comp*dV/dt - Iclamp(V) - (V-Vfixture)/Rfixture.
This is a fixed-supply driver testbench, not a PCB convolution or package solver.
Reference: https://ibis.org/summits/sep07a/chen.pdf (two equations / two unknowns).
"""

from dataclasses import dataclass

import numpy as np
from scipy.integrate import solve_ivp
from scipy.interpolate import PchipInterpolator
from scipy.optimize import brentq

from kipi.core.progress import NULL
from kipi.si.ibis import CORNER


def physical_curve(model, key, corner):
    table = model.tables[key]
    values = table.currents[CORNER[corner]]
    if any(v is None for v in values):
        raise ValueError(f"{key} 的 {corner} 数据含 NA。")
    reference = model.reference(key, corner)
    x = reference-table.voltage if key in ("pullup", "power clamp") else reference+table.voltage
    order = np.argsort(x)
    x, y = x[order], np.asarray(values, float)[order]
    lo, hi = x[0], x[-1]
    if "clamp" in key:
        lo = -np.inf if abs(y[0]) <= 1e-12 else lo
        hi = np.inf if abs(y[-1]) <= 1e-12 else hi
    return x, y, lo, hi


def table_current(curve, voltage, key):
    x, y, lo, hi = curve
    if np.any(np.asarray(voltage) < lo-1e-10) or np.any(np.asarray(voltage) > hi+1e-10):
        raise ValueError(f"非线性求解超出 {key} I-V 电压范围；不进行外推。")
    return np.interp(voltage, x, y)


class DieCurrents:
    """Prevalidated piecewise-linear physical-voltage I-V curves; no active extrapolation."""

    def __init__(self, model, corner, *, receiver=False, allow_submodels=False):
        if corner not in CORNER:
            raise ValueError("请选择有效 IBIS corner。")
        allowed = ("input", "i/o", "3-state", "terminator") if receiver else ("output", "i/o", "3-state")
        unsupported = set(model.unsupported)
        if receiver and allow_submodels:
            unsupported.discard("add submodel")
        if model.model_type.lower() not in allowed or unsupported:
            raise ValueError("V-T 提取仅支持不带外部电气子模型的推挽 Output/I/O/3-state。")
        excluded = {"driver schedule", "c comp model", "ttgnd", "ttpower"} & set(model.keywords)
        if excluded:
            raise ValueError("非线性台架暂不支持："+", ".join(sorted(excluded)))
        self.curves, self.bounds = {}, (-np.inf, np.inf)
        for key in ("pullup", "pulldown", "gnd clamp", "power clamp"):
            if receiver and key in ("pullup", "pulldown"):
                continue  # receiver is explicitly in the high-impedance input state
            if key not in model.tables:
                if "clamp" in key:
                    continue
                raise ValueError("V-T 提取需要 Pullup 和 Pulldown 两张 I-V 表。")
            self.curves[key] = physical_curve(model, key, corner)
            _, _, lo, hi = self.curves[key]
            self.bounds = max(self.bounds[0], lo), min(self.bounds[1], hi)

    def table(self, key, voltage):
        if key not in self.curves:
            return np.zeros_like(voltage, dtype=float)
        return table_current(self.curves[key], voltage, key)

    def clamps(self, voltage):
        return self.table("gnd clamp", voltage)+self.table("power clamp", voltage)

    def total(self, voltage, weights):
        return (weights[0]*self.table("pullup", voltage)+weights[1]*self.table("pulldown", voltage)
                + self.clamps(voltage))


@dataclass
class Switching:
    edge: str
    time_s: np.ndarray
    weights: np.ndarray
    diagnostics: dict
    fixtures: list

    def at(self, time):
        return np.array([np.interp(time, self.time_s, self.weights[:, i]) for i in range(2)])


def solve_fixture_weights(waveforms, corner, edge, capacitance_pf, columns, progress,
                          *, clamp_current=None, fixture_current=None):
    """Solve the resistive fixture KCL for one or more independent I-V columns."""
    if len(waveforms) < len(columns):
        raise ValueError(f"{edge} 需要至少 {len(columns)} 组独立负载的 V-T 波形。")
    capacitance = capacitance_pf*1e-12
    loads = [wave.load(corner) for wave in waveforms]
    start, stop = max(w.time_s[0] for w in waveforms), min(w.time_s[-1] for w in waveforms)
    if stop <= start:
        raise ValueError("两组 V-T 波形没有共同时间范围。")
    time = np.unique(np.concatenate([w.time_s[(w.time_s >= start) & (w.time_s <= stop)] for w in waveforms]))
    if len(time) > 20000 or len(time) < 4:
        raise ValueError("共同 V-T 采样点须为 4–20000 个。")
    matrix = np.empty((len(time), len(waveforms), len(columns)))
    rhs = np.empty((len(time), len(waveforms)))
    for i, (wave, (resistance, bias)) in enumerate(zip(waveforms, loads)):
        progress.check_cancel()
        spline = PchipInterpolator(wave.time_s, wave.values(corner), extrapolate=False)
        voltage = spline(time)
        for j, (key, curve) in enumerate(columns):
            matrix[:, i, j] = table_current(curve, voltage, key)
        rhs[:, i] = -capacitance*spline.derivative()(time)-(voltage-bias)/resistance
        if clamp_current is not None:
            rhs[:, i] -= clamp_current(voltage)
        if fixture_current is not None:
            rhs[:, i] -= fixture_current(edge, time, wave, voltage)
    u, singular, vh = np.linalg.svd(matrix, full_matrices=False)
    condition = singular[:, 0]/np.maximum(singular[:, -1], 1e-30)
    if condition.max() > 1e8 or singular[:, -1].min() < 1e-12:
        raise ValueError("V-T 夹具方程欠定或病态；请提供能区分各 I-V 支路的负载。")
    weights = np.einsum("tji,tj->ti", vh, np.einsum("tji,tj->ti", u, rhs)/singular)
    residual = np.einsum("tij,tj->ti", matrix, weights)-rhs
    scale = max(float(abs(rhs).max()), 1e-9)
    if abs(residual).max()/scale > .05:
        raise ValueError("多夹具 V-T 方程残差超过 5%，模型数据不一致。")
    # Do not clip small negative weights or normalize ku+kd: neither is required
    # by the two independent current equations. Reject clearly unusable extraction.
    if weights.min() < -.25 or weights.max() > 2.:
        raise ValueError("V-T 开关系数超出本版诊断范围 [-0.25, 2]；请检查电容和波形质量。")
    return time, weights, dict(
        method="resistive fixture current equations; PCHIP dV/dt; SVD solve",
        capacitance_pf=capacitance_pf, fixture_count=len(waveforms), condition_max=float(condition.max()),
        auxiliary_current_subtracted=fixture_current is not None,
        residual_max_a=float(abs(residual).max()), residual_relative=float(abs(residual).max()/scale),
        coefficient_min=float(weights.min()), coefficient_max=float(weights.max()), clipped=False), loads


def recover_switching(model, corner, edge, progress=NULL, *, fixture_current=None):
    curves = DieCurrents(model, corner)
    waveforms = model.waveforms.get(edge, [])
    if len(waveforms) < 2:
        raise ValueError(f"{edge} 至少需要两组独立负载的 V-T 波形；不从 Ramp 猜测开关系数。")
    columns = [(key, curves.curves[key]) for key in ("pullup", "pulldown")]
    time, weights, diagnostics, loads = solve_fixture_weights(
        waveforms, corner, edge, model.capacitance_pf(corner), columns, progress,
        clamp_current=curves.clamps, fixture_current=fixture_current)
    expected = np.array([[0., 1.], [1., 0.]]) if edge == "rising" else np.array([[1., 0.], [0., 1.]])
    endpoint_error = float(abs(weights[[0, -1]]-expected).max())
    if endpoint_error > .1:
        raise ValueError("V-T 起止状态尚未收敛到相应高/低电平（系数误差 > 0.1）。")
    diagnostics.update(capacitance_origin=model.capacitance_origin, endpoint_coefficient_error=endpoint_error,
                       supply="fixed references; no ISSO/composite-current rail dynamics")
    return Switching(edge, time, weights, diagnostics, loads)


def replay_load(model, corner, switching, resistance, bias, extra_pf=0., progress=NULL, *, rtol=2e-7):
    if (not all(np.isfinite(v) for v in (resistance, bias, extra_pf)) or resistance <= 0 or extra_pf < 0):
        raise ValueError("测试负载须为正电阻、有限偏置和非负电容。")
    curves = DieCurrents(model, corner)
    capacitance = (model.capacitance_pf(corner)+extra_pf)*1e-12
    if capacitance <= 0:
        raise ValueError("非线性台架需要正的总电容。")
    initial = switching.weights[0]
    fn = lambda v: float(curves.total(v, initial)+(v-bias)/resistance)
    lo, hi = curves.bounds
    if not np.isfinite(lo+hi) or lo >= hi:
        raise ValueError("无法确定有效的 I-V 求解范围。")
    knots = np.unique(np.concatenate([[lo, hi], *[v[0] for v in curves.curves.values()]]))
    knots = knots[(knots >= lo) & (knots <= hi)]
    values = [fn(v) for v in knots]
    roots = [brentq(fn, a, b, xtol=1e-13) for a, b, ia, ib in
             zip(knots[:-1], knots[1:], values[:-1], values[1:]) if ia <= 0 <= ib and ib > ia]
    if not roots:
        raise ValueError("测试负载在有效 I-V 范围内没有稳定初始工作点。")
    rail = model.reference("pulldown" if switching.edge == "rising" else "pullup", corner)
    v0 = min(roots, key=lambda v: abs(v-rail))
    calls = 0

    def equation(t, value):
        nonlocal calls
        calls += 1
        if calls % 64 == 0:
            progress.check_cancel()
        v = value[0]
        return [-(curves.total(v, switching.at(t))+(v-bias)/resistance)/capacitance]

    time = switching.time_s
    progress.check_cancel()
    result = solve_ivp(equation, (time[0], time[-1]), [v0], method="Radau", t_eval=time,
                       max_step=(time[-1]-time[0])/1500, rtol=rtol, atol=2e-10)
    if not result.success or result.y.shape[1] != len(time) or np.any(~np.isfinite(result.y)):
        raise ValueError("非线性台架未收敛："+result.message)
    return result.y[0]


def validate_driver(model, corner, resistance, bias, extra_pf=0., progress=NULL):
    """Replay source fixtures and a user test load; retain errors instead of hiding them."""
    result = {}
    for edge in ("rising", "falling"):
        progress.stage("提取 IBIS "+edge+" 开关系数")
        switching = recover_switching(model, corner, edge, progress)
        replayed, errors = [], []
        for wave, (r, v) in zip(model.waveforms[edge], switching.fixtures):
            progress.stage("非线性重放 "+edge+f"：{r:g} Ω / {v:g} V")
            voltage = replay_load(model, corner, switching, r, v, progress=progress)
            original = PchipInterpolator(wave.time_s, wave.values(corner))(switching.time_s)
            error = voltage-original
            replayed.append((original, voltage))
            errors.append(dict(r_ohm=r, bias_v=v, rmse_v=float(np.sqrt(np.mean(error**2))),
                               max_error_v=float(abs(error).max())))
        progress.stage("非线性测试负载 "+edge)
        loaded = replay_load(model, corner, switching, resistance, bias, extra_pf, progress)
        result[edge] = dict(switching=switching, replayed=replayed, errors=errors, loaded=loaded)
    return result
