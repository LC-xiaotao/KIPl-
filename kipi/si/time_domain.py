"""Band-limited four-port time response with explicit finite-data diagnostics.

By default ports match the frequency result's real reference resistance and the
input is an incident differential voltage. Optional linear terminals instead use
open-circuit Thevenin sources and compute all four pin voltages.
A Gaussian edge supplies the bandwidth limit; no extra window or forced causal
truncation is applied. Precursor/tail checks are diagnostics at that bandwidth,
not a proof of broadband causality, nor a rational macromodel or nonlinear IBIS solver.
"""

from dataclasses import asdict, dataclass
import csv
import json
import os
from pathlib import Path
import tempfile

import numpy as np
from scipy.integrate import cumulative_trapezoid
from scipy.special import ndtr

from kipi.core.progress import NULL

EDGE_FACTOR = 2.5631031310892007  # Gaussian 10–90% width / sigma
MAX_END_SPECTRUM = 1e-3
MAX_PRECURSOR_ENERGY = 1e-5
MAX_TAIL_ENERGY = 1e-5
MAX_SETTLING_ERROR = 2e-3
MAX_FFT_SAMPLES = 262144


@dataclass(frozen=True)
class TimeSettings:
    rise_ps: float = 200.
    swing_v: float = 1.
    rate_gbps: float = 2.
    stop_ns: float = 3.

    def validate(self):
        if not all(np.isfinite(v) and v > 0 for v in asdict(self).values()):
            raise ValueError("时域边沿、差分摆幅、数据率与显示时长必须为有限正数。")


def minimum_bandwidth_hz(rise_ps):
    return np.sqrt(-2*np.log(MAX_END_SPECTRUM)) / (2*np.pi*rise_ps*1e-12/EDGE_FACTOR)


def validate_sweep(frequencies, settings):
    settings.validate()
    f = np.asarray(frequencies, float)
    if (f.ndim != 1 or len(f) < 33 or not np.all(np.isfinite(f)) or f[0] != 0
            or np.any(np.diff(f) <= 0)):
        raise ValueError("时域转换需要从 0 Hz 开始的至少 33 个递增等间隔频点；不自动补 DC。")
    if not np.allclose(np.diff(f), f[1], rtol=1e-8, atol=1e-6):
        raise ValueError("时域转换需要等间隔频点。")
    minimum = minimum_bandwidth_hz(settings.rise_ps)
    if f[-1] < minimum:
        raise ValueError(f"带宽不足以覆盖 {settings.rise_ps:g} ps 边沿：终止频率需至少 "
                         f"{minimum/1e9:.3g} GHz，或放慢边沿；不会外推高频数据。")
    return f


@dataclass
class Kernel:
    time_s: np.ndarray
    step: np.ndarray              # dimensionless voltage ratios, time × out × in
    dc: np.ndarray
    safe_s: float
    diagnostics: dict


def checked_kernel(frequencies, s, settings, progress=NULL, *, source_spacing_hz=0., name="通道",
                   voltage_transfer=False):
    """Check all input-port columns, including non-transmission responses."""
    f = validate_sweep(frequencies, settings)
    progress.check_cancel()
    s = np.asarray(s, complex)
    if s.shape != (len(f), 4, 4) or not np.all(np.isfinite(s)):
        raise ValueError(f"{name}：需要有限的四端口频率响应。")
    if np.max(abs(s[0].imag)) > 1e-8:
        raise ValueError(f"{name}：DC 频率响应须为实数，不能直接丢弃虚部。")
    if not voltage_transfer and np.linalg.svd(s, compute_uv=False).max() > 1 + 2e-6:
        raise ValueError(f"{name}：频率响应未通过无源检查。")
    if not np.isfinite(source_spacing_hz) or source_spacing_hz < 0:
        raise ValueError(f"{name}：原始文件频率间隔无效。")
    sigma = settings.rise_ps * 1e-12 / EDGE_FACTOR
    period = 1 / f[1]
    # Zero padding refines the plot; it does not extend the measured time window.
    n = 1 << int(np.ceil(np.log2(max(8*(len(f)-1), 12*period/(settings.rise_ps*1e-12)))))
    if n > MAX_FFT_SAMPLES:
        raise ValueError("时域采样量过大，请缩小扫频范围/点数或放慢边沿。")
    dt = period / n
    safe = .4 / max(f[1], source_spacing_hz)
    guard = 6*sigma + 2*dt
    if settings.stop_ns*1e-9 + guard >= safe or guard >= .1*safe:
        raise ValueError(f"{name}：原始频点间隔限制有效时窗约为 {safe*1e9:.3g} ns，"
                         "请缩短显示时长或提供更密的原始扫频；插值不增加时窗。")
    time = (np.arange(n) - n//2) * dt
    window = np.exp(-.5*(2*np.pi*f*sigma)**2)
    impulse = np.fft.fftshift(np.fft.irfft(s*window[:, None, None], n=n, axis=0), axes=0)
    # The discrete impulse already includes dt; cumulative integration is dimensionless.
    energy = np.sum(impulse**2, axis=(0, 1))
    denominator = np.maximum(energy, 1e-30)
    pre = np.sum(impulse[time < -guard]**2, axis=(0, 1)) / denominator
    tail = np.sum(impulse[time > safe-guard]**2, axis=(0, 1)) / denominator
    step = cumulative_trapezoid(impulse, axis=0, initial=0.)
    settled = (time >= safe-guard) & (time <= safe)
    error = float(abs(step[settled] - s[0].real).max())
    diagnostics = dict(kind="finite-band Gaussian precursor/tail diagnostic",
                       response_kind="loaded voltage transfer" if voltage_transfer else "matched S",
                       broadband_causality_proven=False, dc="file/computed real DC; no extrapolation",
                       frequency_step_hz=float(f[1]), source_spacing_hz=float(source_spacing_hz),
                       bandwidth_hz=float(f[-1]), fft_samples=n, time_step_ps=dt*1e12,
                       edge_guard_ps=guard*1e12, safe_window_ns=safe*1e9,
                       end_spectrum=float(window[-1]),
                       precursor_energy_by_input=pre.tolist(), tail_energy_by_input=tail.tolist(),
                       settling_max_abs_error=error,
                       precursor_energy_limit=MAX_PRECURSOR_ENERGY, tail_energy_limit=MAX_TAIL_ENERGY,
                       settling_error_limit=MAX_SETTLING_ERROR)
    if np.max(pre) > MAX_PRECURSOR_ENERGY:
        raise ValueError(f"{name}：存在明显提前响应（能量比例 {np.max(pre):.3g}）；"
                         "请核对因果性、参考面及原始频点密度，不自动平移或截断响应。")
    if np.max(tail) > MAX_TAIL_ENERGY or error > MAX_SETTLING_ERROR:
        raise ValueError(f"{name}：响应尾部尚未收敛（能量 {np.max(tail):.3g}，"
                         f"DC 误差 {error:.3g}），请提供更密的原始扫频。")
    keep = (time >= -guard) & (time <= safe)
    return Kernel(time[keep], step[keep], s[0].real, safe, diagnostics)


def _differential(matrix, voltage_transfer=False):
    # Incident or open-source Vp=Vdiff/2, Vn=-Vdiff/2, according to the matrix kind.
    ports = .5*(matrix[..., :, 0] - matrix[..., :, 1])
    result = dict(rx_diff=ports[..., 2] - ports[..., 3],
                rx_common=.5*(ports[..., 2] + ports[..., 3]),
                rx_p=ports[..., 2], rx_n=ports[..., 3])
    result["tx_diff" if voltage_transfer else "reflected_diff"] = ports[..., 0]-ports[..., 1]
    return result


def prbs7():
    state, result = 0x7f, []
    for _ in range(127):
        result.append(state & 1)
        state = (state >> 1) | (((state ^ (state >> 1)) & 1) << 6)
    return np.asarray(result, int)


@dataclass
class TimeResult:
    settings: TimeSettings
    time_ns: np.ndarray
    step_v: dict[str, np.ndarray]
    pulse_v: np.ndarray
    eye_phase: np.ndarray
    eye_v: np.ndarray
    bits: np.ndarray
    metrics: dict
    diagnostics: dict


def save_time_csv(path, result, *, eye=False, pcb_only=None, metadata=None):
    """A rectangular table with complete conditions and finite-band checks in its header."""
    path = Path(path)
    record = dict(channel=metadata or {}, settings=asdict(result.settings),
                  checks=result.diagnostics, metrics=result.metrics,
                  bits=result.bits.tolist(), pcb_only_metrics=pcb_only.metrics if pcb_only else None)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="",
                                         dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write("# " + json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
            writer = csv.writer(stream)
            if eye:
                names = [f"sim_bit_{i:03d}_v" for i in range(len(result.bits))]
                columns = list(result.eye_v)
                if pcb_only is not None:
                    names += [f"pcb_only_bit_{i:03d}_v" for i in range(len(pcb_only.bits))]
                    columns += list(pcb_only.eye_v)
                writer.writerow(["phase_ui", *names])
                writer.writerows(zip(result.eye_phase, *columns))
            else:
                data = {"sim_"+key+"_v": value for key, value in result.step_v.items()}
                data["sim_pulse_diff_v"] = result.pulse_v
                if pcb_only is not None:
                    data.update({"pcb_only_"+key+"_v": np.interp(result.time_ns, pcb_only.time_ns, value)
                                 for key, value in pcb_only.step_v.items()})
                    data["pcb_only_pulse_diff_v"] = np.interp(
                        result.time_ns, pcb_only.time_ns, pcb_only.pulse_v)
                writer.writerow(["time_ns", *data])
                writer.writerows(zip(result.time_ns, *data.values()))
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def simulate_time(frequencies, s, settings, progress=NULL, *, source_spacing_hz=0., name="通道",
                  terminals=None, reference=50.):
    voltage_transfer = terminals is not None
    if terminals is not None:
        from kipi.si.terminations import loaded_transfer
        s = loaded_transfer(frequencies, s, reference, terminals, progress)
    kernel = checked_kernel(frequencies, s, settings, progress,
                            source_spacing_hz=source_spacing_hz, name=name, voltage_transfer=voltage_transfer)
    progress.stage("计算带限阶跃、单比特脉冲与 PRBS7 眼图")
    t = kernel.time_s
    step, dc = _differential(kernel.step, voltage_transfer), _differential(kernel.dc, voltage_transfer)
    sigma, ui = settings.rise_ps*1e-12/EDGE_FACTOR, 1e-9/settings.rate_gbps
    # Align the eye to the dominant transmitted impulse, not an ideal/assumed board delay.
    slope = np.gradient(step["rx_diff"], t)
    peak = int(np.argmax(abs(slope)))
    alignment_valid = bool(np.ptp(step["rx_diff"]) > 1e-10)
    alignment = float(t[peak]) if alignment_valid else 0.
    points = max(128, int(np.ceil(12*ui/(settings.rise_ps*1e-12))))
    points += points % 2  # include exactly 0.5 UI in the reported sampling grid
    if points > 2048:
        raise ValueError("眼图位周期与边沿相差过大，请提高数据率或放慢边沿。")
    phase = np.linspace(0., 2., 2*points+1)
    bits = prbs7()
    sample_t = (np.arange(len(bits))[:, None] + phase) * ui + alignment
    first = int(np.floor((sample_t.min()-t[-1]) / ui))-1
    last = int(np.ceil((sample_t.max()-t[0]) / ui))+1
    if last-first > 8192:
        raise ValueError("眼图通道记忆长度过大，请降低数据率或使用更短通道。")
    eye = np.full(sample_t.shape, -.5*float(dc["rx_diff"]))
    # Linear superposition with periodic bit history; no circular convolution of a
    # short record, startup zeros, or arbitrary warm-up truncation at an open eye.
    for index in range(first, last+1):
        progress.check_cancel()
        if bits[index % len(bits)]:
            local = sample_t - index*ui
            eye += np.interp(local, t, step["rx_diff"], left=0., right=dc["rx_diff"])
            eye -= np.interp(local-ui, t, step["rx_diff"], left=0., right=dc["rx_diff"])
    eye *= settings.swing_v
    polarity_basis = dc["rx_diff"] if abs(dc["rx_diff"]) > 1e-10 else slope[peak]
    polarity = 1 if polarity_basis >= 0 else -1
    center = eye[:, points//2] * polarity
    opening = float(center[bits == 1].min() - center[bits == 0].max())
    selected = t <= settings.stop_ns*1e-9
    shown = t[selected]
    step_v = {key: values[selected]*settings.swing_v for key, values in step.items()}
    step_v["source_diff" if voltage_transfer else "incident_diff"] = settings.swing_v*ndtr(shown/sigma)
    pulse = (step["rx_diff"][selected]
             - np.interp(shown-ui, t, step["rx_diff"], left=0., right=dc["rx_diff"])) * settings.swing_v
    metrics = dict(eye_height_at_half_ui_v=opening, eye_alignment_ns=alignment*1e9,
                   alignment="peak magnitude of transmitted Gaussian impulse; no CDR",
                   alignment_valid=alignment_valid, expected_dc_polarity=polarity,
                   polarity_basis="DC gain, or dominant impulse sign for a DC-blocked channel",
                   differential_dc_gain=float(dc["rx_diff"]),
                   common_mode_step_peak_v=float(abs(step_v["rx_common"]).max()),
                   differential_step_peak_v=float(step_v["rx_diff"].max()),
                   prbs="PRBS7, x^7+x^6+1, 127-bit periodic history",
                   eye_kind="deterministic linear ISI; no jitter/noise/nonlinear switching/equalizer",
                   drive=("Thevenin open-circuit differential NRZ +/- swing_v/2; linear R/C terminations"
                          if voltage_transfer else "incident differential NRZ +/- swing_v/2; matched ports"),
                   terminations=asdict(terminals) if terminals is not None else None)
    return TimeResult(settings, shown*1e9, step_v, pulse, phase, eye, bits, metrics, kernel.diagnostics)
