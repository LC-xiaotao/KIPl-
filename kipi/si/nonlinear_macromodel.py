"""Checked reciprocal four-port S macromodels and voltage-wave MNA stamps.

Vector fitting and the all-frequency reciprocal passivity test use scikit-rf.
No measured high-frequency extension is claimed: the rational model is an
approximation of the supplied band, with separately reported excitation checks.
"""

from dataclasses import dataclass
import warnings

import numpy as np
from scipy.integrate import cumulative_trapezoid, trapezoid
from scipy.sparse import block_diag, csc_matrix, lil_matrix
from threadpoolctl import threadpool_limits

from kipi.core.progress import NULL


@dataclass
class ScatteringMacro:
    poles: np.ndarray
    residues: np.ndarray
    direct: np.ndarray
    reference: float
    metadata: dict

    def response(self, frequencies):
        s = 2j*np.pi*np.asarray(frequencies)
        value = np.broadcast_to(self.direct, (len(s), 4, 4)).astype(complex).copy()
        for pole, residue in zip(self.poles, self.residues):
            value += residue/(s[:, None, None]-pole)
            if pole.imag:
                value += residue.conj()/(s[:, None, None]-pole.conjugate())
        return value

    def stamp(self, mass, conductance, ports):
        # State variables are normalized so their magnitude is comparable to a
        # voltage, avoiding 1e10 residues next to unit-valued MNA coefficients.
        order = sum(2 if p.imag else 1 for p in self.poles)
        a = np.zeros((4*order, 4*order))
        b, c, tau = np.zeros((4*order, 4)), np.zeros((4, 4*order)), np.zeros(4*order)
        index = 0
        for column in range(4):
            for pole, residue in zip(self.poles, self.residues):
                scale = abs(pole)
                if pole.imag:
                    a[index:index+2, index:index+2] = [[pole.real/scale, -pole.imag/scale],
                                                     [pole.imag/scale, pole.real/scale]]
                    b[index, column] = 1.
                    c[:, index] = 2*residue[:, column].real/scale
                    c[:, index+1] = -2*residue[:, column].imag/scale
                    tau[index:index+2] = 1/scale
                    index += 2
                else:
                    a[index, index] = pole.real/scale
                    b[index, column] = 1.
                    c[:, index] = residue[:, column].real/scale
                    tau[index] = 1/scale
                    index += 1
        old = mass.shape[0]
        wave = np.arange(old, old+4)
        states = np.arange(old+4, old+4+len(tau))
        mass = block_diag((mass, csc_matrix((4, 4)), csc_matrix(np.diag(tau))), format="csc")
        k = lil_matrix(mass.shape)
        k[:old, :old] = conductance
        for i, port in enumerate(ports):
            # i_port = (2*a - v)/Z; v = (I+D)*a + C*x
            k[port, port] -= 1/self.reference
            k[port, wave[i]] += 2/self.reference
            k[wave[i], port] = 1.
        k[np.ix_(wave, wave)] = -np.eye(4)-self.direct
        if len(states):
            k[np.ix_(wave, states)] = -c
            k[np.ix_(states, states)] = -a
            k[np.ix_(states, wave)] = -b
        current = lil_matrix((2, mass.shape[0]))
        for i in range(2):
            current[i, ports[i]], current[i, wave[i]] = -1/self.reference, 2/self.reference
        return mass, k.tocsc(), current.tocsc()


@threadpool_limits.wrap(limits=1, user_api="blas")
def fit_scattering(frequencies, spectrum, reference=50., progress=NULL):
    import skrf
    from skrf.vectorFitting import VectorFitting

    f, s = np.asarray(frequencies, float), np.asarray(spectrum, complex)
    if (f.ndim != 1 or len(f) < 65 or f[0] != 0 or np.any(np.diff(f) <= 0)
            or not np.isfinite(f).all() or s.shape != (len(f), 4, 4) or not np.isfinite(s).all()):
        raise ValueError("非线性器件宏模型需要从 DC 开始的至少 65 个递增四端口频点。")
    if not np.isfinite(reference) or reference <= 0 or abs(s[0].imag).max() > 1e-9:
        raise ValueError("宏模型需要正实端口阻抗和实数 DC。")
    if abs(s-s.transpose(0, 2, 1)).max() > 1e-7:
        raise ValueError("本版宏模型无源认证仅支持互易网络。")
    if np.linalg.svd(s, compute_uv=False).max() > 1+2e-6:
        raise ValueError("宏模型输入未通过无源检查。")
    metadata = dict(engine="scikit-rf VectorFitting "+skrf.__version__, bandwidth_hz=float(f[-1]),
        samples=len(f), reference_ohm=reference, reciprocal=True,
        limits="fitted band only; rational continuation is not additional measured data",
        max_s_error_limit=.005, dc_error_limit=1e-5, numerical_passivity_margin=1e-8)
    if abs(s-s[0]).max() < 1e-12:
        metadata.update(order=0, max_s_error=0., dc_error=0., passive=True, stable=True,
                        passivity_method="constant matrix singular values", warnings=[],
                        numerical_passivity_margin=0.)
        return ScatteringMacro(np.empty(0, complex), np.empty((0, 4, 4), complex),
                                s[0].real.copy(), reference, metadata)
    network = skrf.Network(f=f, s=s, z0=reference)
    messages, last_error = [], ""
    attempts = ((0, 2, True), (1, 4, True), (2, 8, True), (2, 12, True),
                (2, 16, False), (2, 24, False), (2, 32, False))
    for real_count, complex_count, constant in attempts:
        progress.check_cancel()
        progress.stage(f"拟合并认证器件通道宏模型：{real_count+2*complex_count} 阶")
        vf = VectorFitting(network)
        vf.max_iterations = 50
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                vf.vector_fit(n_poles_real=real_count, n_poles_cmplx=complex_count,
                              fit_constant=constant, fit_proportional=False, enforce_dc=False)
                # Roundoff reciprocity only; the supplied data was checked above.
                residues = vf.residues.reshape(4, 4, -1)
                vf.residues = (.5*(residues+residues.transpose(1, 0, 2))).reshape(16, -1)
                d = vf.constant_coeff.reshape(4, 4)
                vf.constant_coeff = (.5*(d+d.T)).ravel()
                # A tiny, reported contractivity margin avoids treating roundoff
                # at unit singular values as an active device. DC is still checked.
                vf.constant_coeff *= 1-1e-8
                vf.residues *= 1-1e-8
                preliminary = ScatteringMacro(vf.poles, vf.residues.reshape(4, 4, -1).transpose(2, 0, 1),
                                               vf.constant_coeff.reshape(4, 4), reference, {})
                preliminary_response = preliminary.response(f)
                if (np.linalg.svd(preliminary_response-s, compute_uv=False).max() > .005
                        or abs(preliminary_response[0]-s[0]).max() > 1e-5
                        or np.linalg.norm(preliminary.direct, 2) > 1.001):
                    last_error = "初始拟合/DC 或高频直通项不合格，增加阶数或使用严格真有理模型"
                    continue
                if len(vf.passivity_test()):
                    vf.passivity_enforce(n_samples=1000, f_max=float(f[-1]), preserve_dc=True)
                    residues = vf.residues.reshape(4, 4, -1)
                    vf.residues = (.5*(residues+residues.transpose(1, 0, 2))).reshape(16, -1)
                passive = not len(vf.passivity_test())
                messages = list(dict.fromkeys(str(w.message) for w in caught))
            progress.check_cancel()
            if not passive or np.any(vf.poles.real >= 0):
                last_error = "未通过稳定性或全频无源检查"
                continue
            model = ScatteringMacro(vf.poles.copy(), vf.residues.reshape(4, 4, -1).transpose(2, 0, 1).copy(),
                                     vf.constant_coeff.reshape(4, 4).copy(), reference, {})
            error = float(np.linalg.svd(model.response(f)-s, compute_uv=False).max())
            dc_error = float(abs(model.response([0])[0]-s[0]).max())
            middle = .5*(f[1:]+f[:-1])
            midpoint_error = float(np.linalg.svd(model.response(middle)-.5*(s[1:]+s[:-1]),
                                                 compute_uv=False).max())
            if max(error, midpoint_error) > .005 or dc_error > 1e-5:
                last_error = f"S 最大误差 {error:.4g} / DC {dc_error:.4g} 超标"
                continue
            check = np.r_[0., np.geomspace(max(1., f[1]*.01), f[-1]*100, 2001)]
            if np.linalg.svd(model.response(check), compute_uv=False).max() > 1+2e-6:
                last_error = "独立密集无源复核失败"
                continue
            metadata.update(order=int(sum(2 if p.imag else 1 for p in model.poles)),
                max_s_error=error, dc_error=dc_error, passive=True, stable=True,
                midpoint_interpolation_discrepancy=midpoint_error,
                fitted_direct_term=constant,
                passivity_method="reciprocal half-size test matrix plus dense singular-value check",
                warnings=messages, poles_rad_s=[[float(p.real), float(p.imag)] for p in model.poles])
            model.metadata = metadata
            return model
        except (ValueError, np.linalg.LinAlgError) as error:
            last_error = str(error)
    raise ValueError("器件通道宏模型未通过认证："+last_error)


class ExcitationBandError(ValueError):
    def __init__(self, report):
        self.diagnostics = report
        worst = max(report["coefficient_traces"], key=lambda item: item["outside_band_fraction"])
        super().__init__(f"器件频带未覆盖 IBIS 开关边沿：{worst['name']} 带外导数能量 "
                         f"{worst['outside_band_fraction']:.3g} > 0.001 "
                         f"（通道 {report['bandwidth_hz']/1e9:g} GHz）；请查看诊断报告。")


def _derivative_spectrum(time, values, frequencies, fmax, names, progress):
    delta = np.diff(values, axis=0)
    durations = np.diff(time)
    midpoint = .5*(time[1:]+time[:-1])
    energy = np.empty((len(frequencies), values.shape[1]))
    for start in range(0, len(frequencies), 128):
        progress.check_cancel()
        fs = frequencies[start:start+128, None]
        basis = np.sinc(fs*durations)*np.exp(-2j*np.pi*fs*midpoint)
        energy[start:start+128] = abs(basis@delta)**2
    total = trapezoid(energy, frequencies, axis=0)
    beyond = frequencies >= fmax
    tail = trapezoid(energy[beyond], frequencies[beyond], axis=0)
    cumulative = cumulative_trapezoid(energy, frequencies, axis=0, initial=0.)
    reports = []
    for i, name in enumerate(names):
        fraction = float(tail[i]/max(total[i], 1e-30))
        target = .999*total[i]
        index = min(int(np.searchsorted(cumulative[:, i], target)), len(frequencies)-1)
        reports.append(dict(name=name, outside_band_fraction=fraction,
            finite_scan_99_9_percent_hz=float(frequencies[index]),
            samples=len(time), min_sample_step_ps=float(durations.min()*1e12),
            max_sample_step_ps=float(durations.max()*1e12),
            total_variation=float(abs(delta[:, i]).sum()),
            net_change=float(values[-1, i]-values[0, i])))
    return reports


@threadpool_limits.wrap(limits=1, user_api="blas")
def check_excitation_band(model, rising, falling, progress=NULL, *, ibis_model=None, corner="typ"):
    fmax = model.metadata["bandwidth_hz"]
    # Include the actual band edge rather than rounding it to the next grid point.
    frequencies = np.unique(np.r_[np.linspace(0., 10*fmax, 4097), fmax])
    records = []
    for edge in (rising, falling):
        records.extend(_derivative_spectrum(edge.time_s, edge.weights, frequencies, fmax,
                       [edge.edge+" pullup", edge.edge+" pulldown"], progress))
    fractions = [r["outside_band_fraction"] for r in records]
    report = dict(kind="piecewise-linear V-T coefficient derivative energy; sampled through 10*fmax",
        bandwidth_hz=float(fmax), scan_stop_hz=float(frequencies[-1]),
        outside_band_fractions=fractions, coefficient_traces=records, limit=.001,
        passed=max(fractions) <= .001, fixture_voltage_traces=[],
        interpretation="derivative-energy diagnostic, not missing signal power or a voltage-error estimate",
        caveat="finite scan; percentile bandwidth is not a certified required file bandwidth",
        macro_fit=model.metadata)
    if not report["passed"]:
        if ibis_model is not None:
            for edge in ("rising", "falling"):
                for index, wave in enumerate(ibis_model.waveforms.get(edge, [])):
                    report["fixture_voltage_traces"].extend(_derivative_spectrum(
                        wave.time_s, np.asarray(wave.values(corner))[:, None], frequencies, fmax,
                        [f"{edge} fixture {index+1} voltage"], progress))
        report["next_action"] = ("check fixture sampling/quantization and extraction against vendor data; "
                                "use a wider characterized band and rerun; do not extrapolate the file "
                                "or assume coefficient derivative energy equals output voltage error")
        raise ExcitationBandError(report)
    return report
