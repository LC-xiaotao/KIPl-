"""Passive Touchstone devices inserted into a routed coupled channel, in frequency domain.

Positions are common normalized path coordinates, explicitly selected by the user.
Equal start/end inserts a lumped device. A nonzero interval replaces both PCB paths
in that interval, so copper already included in a device model is not counted twice.
Two-port models on P or N may only be inserted (replacement would remove the other
line's coupling too). No physical via/connector matching or time-domain extrapolation.
"""

from dataclasses import asdict, dataclass, replace
import hashlib
from pathlib import Path

import numpy as np

from kipi.core.model.touchstone import parse, ports_from_name, read_text
from kipi.core.progress import NULL
from kipi.si.coupled import CoupledChannel, _cascade, scattering
from kipi.si.losses import LOSSLESS

MAX_MODELS = 16


@dataclass(frozen=True)
class ModelSpec:
    path: str
    ports: tuple[int, ...] = (0, 1, 2, 3)
    start: float = .5
    stop: float = .5
    scope: str = "pair"          # pair: 4 ports; p/n/both: 2 ports
    label: str = ""
    reference_plane: str = ""

    def validate(self):
        size = 4 if self.scope == "pair" else 2
        if (self.scope not in ("pair", "p", "n", "both") or sorted(self.ports) != list(range(size))
                or any(type(p) is not int for p in self.ports)):
            raise ValueError("模型端口映射必须是 1…N 的完整排列；差分四端口需 4 个，其余需 2 个。")
        if (not np.isfinite(self.start) or not np.isfinite(self.stop)
                or not 0 <= self.start <= self.stop <= 1):
            raise ValueError("模型位置需满足 0% ≤ 起点 ≤ 终点 ≤ 100%。")
        if self.scope in ("p", "n") and self.stop > self.start:
            raise ValueError("单独 P/N 两端口只支持插入；替换区间需使用四端口或 P/N 同型两端口。")
        if not self.path.strip():
            raise ValueError("请选择器件模型文件。")


@dataclass
class PreparedModel:
    spec: ModelSpec
    s: np.ndarray               # already mapped, promoted to 4 ports and renormalized
    metadata: dict
    frequencies: np.ndarray


def ordered_specs(specs):
    if len(specs) > MAX_MODELS:
        raise ValueError(f"每次最多级联 {MAX_MODELS} 个器件模型。")
    for spec in specs:
        spec.validate()
    result = sorted(specs, key=lambda spec: spec.start)  # stable at coincident positions
    end = 0.
    for spec in result:
        if spec.start < end - 1e-12:
            raise ValueError("模型替换区间重叠，或插入位置落在已替换区间内；请检查位置和同位置的列表顺序。")
        end = max(end, spec.stop)
    return result


def through(count):
    result = np.zeros((count, 4, 4), complex)
    result[:, :2, 2:] = result[:, 2:, :2] = np.eye(2)
    return result


def _promote(s, scope):
    if scope == "pair":
        return s
    result = through(len(s))
    for indices in ((0, 2), (1, 3)):
        if scope == "both" or scope == ("p" if indices[0] == 0 else "n"):
            for i, row in enumerate(indices):
                for j, col in enumerate(indices):
                    result[:, row, col] = s[:, i, j]
    return result


def prepare_models(specs, frequencies, reference=50., progress=NULL):
    f = np.asarray(frequencies, float)
    if (f.ndim != 1 or not f.size or np.any(~np.isfinite(f)) or np.any(f < 0)
            or np.any(np.diff(f) <= 0) or not np.isfinite(reference) or reference <= 0):
        raise ValueError("模型级联的频率和参考阻抗无效。")
    prepared = []
    for index, spec in enumerate(ordered_specs(specs)):
        progress.check_cancel()
        path = Path(spec.path).resolve()
        text = read_text(path)
        network = parse(text, ports_from_name(path.name))
        n = 4 if spec.scope == "pair" else 2
        if network.n_ports != n:
            raise ValueError(f"{path.name}：当前接法需要 {n} 端口模型，文件为 {network.n_ports} 端口。")
        nf = network.freqs_hz
        if (len(nf) < 2 or not np.all(np.isfinite(nf)) or nf[0] < 0 or np.any(np.diff(nf) <= 0)
                or np.any(~np.isfinite(network.s)) or np.any(~np.isfinite(network.z0))
                or np.any(network.z0 <= 0)):
            raise ValueError(f"{path.name}：需要有限的网络数据、正实参考阻抗及至少两个递增频点。")
        if not network.covers(f[0], f[-1]):
            raise ValueError(f"{path.name}：文件频段 {nf[0]:g}–{nf[-1]:g} Hz 未覆盖仿真频段，不进行外推。")
        # Check all original samples, including out-of-sweep samples; linear complex
        # interpolation of passive S matrices at fixed real references is contractive.
        peak = float(np.linalg.svd(network.s, compute_uv=False).max())
        if peak > 1 + 1e-6:
            raise ValueError(f"{path.name}：模型未通过无源检查，最大奇异值 {peak:.6g} > 1；未自动修正。")
        ports = list(spec.ports)
        s = network.s_at(f)[:, ports, :][:, :, ports]
        ratio = np.sqrt(reference / network.z0[ports])
        a, b = np.diag((ratio + 1/ratio) / 2), np.diag((ratio - 1/ratio) / 2)
        try:
            s = np.linalg.solve(a - s @ b, s @ a - b)
        except np.linalg.LinAlgError as error:
            raise ValueError(f"{path.name}：参考阻抗换算失败。") from error
        if not np.all(np.isfinite(s)):
            raise ValueError(f"{path.name}：参考阻抗换算产生非有限结果。")
        metadata = asdict(spec)
        metadata.update(path=str(path), ports=[p + 1 for p in ports],
                        id=f"M{index + 1}", sha256_utf8=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                        source_reference_ohm=network.z0[ports].tolist(), reference_ohm=reference,
                        mapped_port_names=[network.names[p] for p in ports],
                        file_start_hz=float(nf[0]), file_stop_hz=float(nf[-1]),
                        source_spacing_hz=float(np.max(np.diff(nf)[(nf[:-1] < f[-1])
                                                                  & (nf[1:] > f[0])], initial=0.)),
                        max_source_singular_value=peak, causality_checked=False,
                        reciprocity_error=float(np.max(abs(s - s.transpose(0, 2, 1)))))
        prepared.append(PreparedModel(spec, _promote(s, spec.scope), metadata, f.copy()))
    return prepared


def channel_interval(channel, start, stop):
    """Retain the exact fraction of every C/L slice and foil between two path stations."""
    if not 0 <= start < stop <= 1:
        raise ValueError("PCB 分段位置无效。")
    spans = channel.spans or ([(0., 1.)] if len(channel.lc) == 1 else [])
    if len(spans) != len(channel.lc):
        raise ValueError("通道缺少截面位置，请重新提取 PCB。")
    matrices, foils = [], []
    for i, ((lo, hi), (l, c)) in enumerate(zip(spans, channel.lc)):
        if not np.isfinite(lo + hi) or not 0 <= lo < hi <= 1 + 1e-12:
            raise ValueError("通道截面位置无效。")
        overlap = min(stop, hi) - max(start, lo)
        if overlap > 1e-15:
            scale = overlap / (hi - lo)
            matrices.append((l * scale, c * scale))
            if channel.foils:
                foils.append(tuple(replace(foil, length_mm=foil.length_mm * scale)
                                   for foil in channel.foils[i]))
    if not matrices:
        return None  # tiny gaps removed while extracting the route are ideal connections
    return CoupledChannel(matrices, ([], []), tuple(v * (stop - start) for v in channel.lengths_mm),
                          channel.notes, 0, foils)


def cascade_models(channel, frequencies, prepared, reference=50., progress=NULL, *, losses=LOSSLESS):
    """PCB intervals and user models, with the original model losses kept in every baseline."""
    if not prepared:
        return scattering(channel, frequencies, reference, progress, losses=losses)
    prepared = sorted(prepared, key=lambda model: model.spec.start)
    ordered_specs([model.spec for model in prepared])
    if any(model.s.shape != (len(frequencies), 4, 4)
           or model.metadata["reference_ohm"] != reference
           or not np.array_equal(model.frequencies, frequencies) for model in prepared):
        raise ValueError("器件模型需按本次扫频及参考阻抗重新准备。")
    result, cursor = through(len(frequencies)), 0.

    def append_pcb(start, stop, current):
        if stop <= start + 1e-15:
            return current
        piece = channel_interval(channel, start, stop)
        if piece is None:
            return current
        progress.stage(f"计算 PCB 区间 {start*100:.3f}%–{stop*100:.3f}%")
        return _cascade(current, scattering(piece, frequencies, reference, progress, losses=losses))

    try:
        for model in prepared:
            progress.check_cancel()
            result = append_pcb(cursor, model.spec.start, result)
            result = _cascade(result, model.s)
            cursor = model.spec.stop
        result = append_pcb(cursor, 1., result)
    except np.linalg.LinAlgError as error:
        raise ValueError("器件连接产生奇异网络，请检查端口方向、参考阻抗和隔离端口。") from error
    if not np.all(np.isfinite(result)):
        raise ValueError("器件级联产生非有限结果，请检查模型。")
    return result
