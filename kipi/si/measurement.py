"""Common-bandwidth TDR comparison of a routed channel and Touchstone reflection data.

Both spectra receive the same Gaussian edge and rectangular acquisition bandwidth.
The inverse real FFT yields the impulse response; trapezoidal integration gives
the step reflection. Time zero is the incident edge's 50% crossing.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
from scipy.fft import fftshift, irfft
from scipy.integrate import cumulative_trapezoid

from kipi.core.model.touchstone import Network, parse, ports_from_name, read_text
from kipi.core.progress import NULL
from kipi.si.solver import reflection
from kipi.si.losses import LOSSLESS


@dataclass(frozen=True)
class Conditions:
    port: int = 0
    rise_ps: float = 200.
    bandwidth_ghz: float = 0.       # zero uses the file's highest frequency
    remove_delay_ns: float = 0.    # round-trip delay removed from measured reflection
    start_ns: float = 0.2
    stop_ns: float = 2.
    one_port_load_ohm: float = 50.  # zero means open
    reference_plane: str = ""
    deembedding: str = ""
    termination: str = ""
    dc_mode: str = "hold"          # use first point's real part, or user supplied real DC
    dc_rho: float = 0.


@dataclass
class Measurement:
    network: Network
    path: str
    sha256: str


def read_measurement(path):
    text = read_text(path)
    network = parse(text, ports_from_name(str(path)))
    if network.n_ports not in (1, 2):
        raise ValueError("单端校准支持一端口或二端口 Touchstone 文件。")
    f = network.freqs_hz
    if (len(f) < 3 or not np.all(np.isfinite(f)) or f[0] < 0
            or np.any(np.diff(f) <= 0) or not np.all(np.isfinite(network.z0))):
        raise ValueError("需要至少三个有限、非负且严格递增的频点，以及有限参考阻抗。")
    return Measurement(network, str(Path(path).resolve()),
                       hashlib.sha256(text.encode("utf-8")).hexdigest())


@dataclass
class Comparison:
    time_ns: np.ndarray
    simulated_rho: np.ndarray
    measured_rho: np.ndarray
    simulated_ohm: np.ndarray
    measured_ohm: np.ndarray
    metrics: dict
    metadata: dict
    notes: list[str]

    def save(self, path):
        """One UTF-8 CSV contains the conditions, metrics and all displayed samples."""
        stream = io.StringIO()
        for key, value in (("metadata", self.metadata), ("metrics", self.metrics), ("notes", self.notes)):
            stream.write("# " + key + " " + json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n")
        writer = csv.writer(stream)
        writer.writerow(["time_ns", "simulated_rho", "measured_rho", "simulated_ohm",
                         "measured_ohm", "measured_minus_simulated_ohm"])
        writer.writerows(zip(self.time_ns, self.simulated_rho, self.measured_rho,
                             self.simulated_ohm, self.measured_ohm,
                             self.measured_ohm - self.simulated_ohm))
        path = Path(path)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                             dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                output.write(stream.getvalue())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def _impedance(rho, z0):
    # Open or nonphysical negative apparent impedances remain undefined in the plot.
    valid = (1 - rho > 1e-6) & (rho >= -1)
    return np.divide(z0 * (1 + rho), 1 - rho, out=np.full_like(rho, np.nan), where=valid)


def compare(channel, measurement, conditions, progress=NULL, *, losses=LOSSLESS):
    c, network = conditions, measurement.network
    vals = [c.rise_ps, c.bandwidth_ghz, c.remove_delay_ns, c.start_ns, c.stop_ns,
            c.one_port_load_ohm, c.dc_rho]
    if (not all(np.isfinite(vals)) or c.rise_ps <= 0 or c.bandwidth_ghz < 0
            or not 0 <= c.start_ns < c.stop_ns or c.one_port_load_ohm < 0
            or not 0 <= c.port < network.n_ports or c.dc_mode not in ("hold", "manual")
            or abs(c.dc_rho) > 1):
        raise ValueError("请检查端口、边沿、带宽、DC 反射系数与误差统计时间区间。")
    f = network.freqs_hz
    bandwidth = c.bandwidth_ghz * 1e9 or f[-1]
    if not f[1] <= bandwidth <= f[-1]:
        raise ValueError("比较带宽必须在文件频率范围内，并包含至少两个测量频点。")
    gaps = np.diff(np.r_[0., f[f < bandwidth], bandwidth])
    spacing = max(gaps.max(), bandwidth / 65536)
    intervals = int(bandwidth / spacing)
    if intervals < 16:
        raise ValueError("带宽内频点过稀，需要至少 16 个有效频率间隔。")
    frequencies = np.linspace(0, bandwidth, intervals + 1)
    df = frequencies[1]
    sigma_ns = c.rise_ps * .001 / 2.5631031311
    safe_ns = .45e9 / df
    if c.stop_ns + abs(c.remove_delay_ns) + 4 * sigma_ns >= safe_ns:
        raise ValueError(f"频率间隔限制有效时窗为约 {safe_ns:.3g} ns，请缩短区间或使用更密的扫频。")
    progress.stage("转换实测 TDR 并对齐比较带宽")
    data = network.s[:, c.port, c.port]
    dc = c.dc_rho if c.dc_mode == "manual" else float(data[0].real)
    freqs = np.r_[0., f[f > 0]]
    values = np.r_[complex(dc), data[f > 0]]
    measured = np.interp(frequencies, freqs, values.real) + 1j * np.interp(
        frequencies, freqs, values.imag)
    measured *= np.exp(2j * np.pi * frequencies * c.remove_delay_ns * 1e-9)
    reference = float(network.z0[c.port])
    load = (float(network.z0[1 - c.port]) if network.n_ports == 2
            else c.one_port_load_ohm or np.inf)
    simulated = reflection(channel, frequencies, reference, load, progress, losses=losses)
    window = np.exp(-.5 * (2 * np.pi * frequencies * sigma_ns * 1e-9) ** 2)
    n = intervals * 8
    time_ns = (np.arange(n) - n // 2) * 1e9 / (n * df)
    impulse = fftshift(irfft(np.array([simulated, measured]) * window, n=n, axis=1), axes=1)
    rho = cumulative_trapezoid(impulse, axis=1, initial=0)
    z = _impedance(rho, reference)
    selected = (time_ns >= c.start_ns) & (time_ns <= c.stop_ns)
    finite = selected & np.all(np.isfinite(z), axis=0)
    if np.count_nonzero(selected) < 3:
        raise ValueError("统计区间过短，请增加区间宽度或测量带宽。")
    error = z[1, finite] - z[0, finite]
    metrics = dict(samples=int(selected.sum()), finite_impedance_samples=int(finite.sum()),
                   reflection_rmse=float(np.sqrt(np.mean(np.diff(rho[:, selected], axis=0) ** 2))))
    metrics.update(impedance_rmse_ohm=float(np.sqrt(np.mean(error ** 2))) if len(error) else None,
                   impedance_max_error_ohm=float(np.max(np.abs(error))) if len(error) else None,
                   simulated_mean_ohm=float(np.mean(z[0, finite])) if len(error) else None,
                   measured_mean_ohm=float(np.mean(z[1, finite])) if len(error) else None)
    # The selected interval identifies the event. A later echo may be its strongest edge.
    edge_times = []
    for row in rho:
        slope = np.abs(np.gradient(row, time_ns))
        i = np.flatnonzero(selected)[np.argmax(slope[selected])]
        edge_times.append(float(time_ns[i]) if np.ptp(row[selected]) > 1e-4 else None)
    metrics["strongest_edge_ns"] = dict(simulated=edge_times[0], measured=edge_times[1])
    metrics["edge_time_error_ns"] = (edge_times[1] - edge_times[0]
                                     if all(v is not None for v in edge_times) else None)
    notes = ["两条曲线使用相同带宽与高斯边沿，时间零点为入射边沿的 50% 点。",
             "最大边沿时间取自所选统计区间，区间可用于选择首次反射或支线回波。",
             losses.description()]
    if f[0] > 0:
        notes.append(f"文件缺少 DC，使用反射系数 {dc:.6g} 补点；低频段为线性插值。")
    if window[-1] > .01:
        notes.append("测量带宽限制了所选边沿，高频截断可能引入振铃。")
    if network.n_ports == 2:
        notes.append(f"文件端口 {c.port + 1} 对应 PCB TX，另一端口以 {load:g} Ω 匹配至 PCB RX。")
    if not c.reference_plane or not c.deembedding or not c.termination:
        notes.append("测量条件尚未完整记录，请补充参考面、去嵌方式及端接说明。")
    metadata = dict(conditions=asdict(c), source=measurement.path, sha256_utf8=measurement.sha256,
                    file_start_hz=float(f[0]), file_stop_hz=float(f[-1]),
                    bandwidth_hz=float(bandwidth), frequency_step_hz=float(df),
                    reference_ohm=reference, receiver_ohm=load if np.isfinite(load) else "open",
                    dc_rho=dc, edge="Gaussian 10–90%", safe_window_ns=float(safe_ns),
                    losses=losses.metadata())
    keep = (time_ns >= -4 * sigma_ns) & (time_ns <= c.stop_ns + 4 * sigma_ns)
    return Comparison(time_ns[keep], *rho[:, keep], *z[:, keep], metrics, metadata, notes)
