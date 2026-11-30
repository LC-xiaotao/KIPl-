"""Nonlinear IBIS with coupled PCB, packages, receivers and continuous records.

M x' + K x + P I_die(P.T x, t) = j. A sparse trapezoidal companion is
factored once per grid. A small die-port Schur Newton solve enforces transmitter
and optional receiver currents without replacing IBIS by a source resistance.
Initial conditions come from the nonlinear DC operating point. Optional passive
relaxation companions add skin/Debye loss; a checked full-channel S macromodel
can replace the PCB ladder when external devices are present.
"""

from dataclasses import asdict, dataclass, replace

import numpy as np
from scipy.sparse import bmat, block_diag, csc_matrix, lil_matrix
from scipy.sparse.linalg import splu

from kipi.core.progress import NULL
from kipi.si.ibis import read_ibis
from kipi.si.ibis import _pick
from kipi.si.ibis_package import PackageSelection, ZERO_PACKAGE, resolve_package
from kipi.si.ibis_switching import DieCurrents, recover_switching
from kipi.si.nonlinear_pattern import drive_commands, make_eye, pattern_duration, weights_for
from kipi.si.nonlinear_losses import build_relaxations, dielectric_infinite
from kipi.si.losses import LossSettings
from kipi.si.nonlinear_macromodel import ExcitationBandError, check_excitation_band
from kipi.si.nonlinear_termination import DynamicODT, LegLoad, leg_loads
from kipi.si.ibis_submodels import ReceiverSubmodels, compare_events
from kipi.si.ibis_fallback import TransmitterSubmodels


@dataclass(frozen=True)
class NonlinearSettings:
    path: str
    model: str
    corner: str = "typ"
    stop_ns: float = 4.
    step_ps: float = 2.
    cell_ps: float = 5.
    load_pf: float = 3.
    load_ohm: float = 0.
    differential_ohm: float = 100.
    bias_v: float = .55
    series_ohm: float = 0.
    rho_uohm_cm: float = 1.724
    reverse: bool = False
    tx_package: PackageSelection | None = None
    rx_path: str = ""
    rx_model: str = ""
    rx_corner: str = "typ"
    rx_package: PackageSelection | None = None
    pattern: str = "edge"
    rate_gbps: float = .5
    bits: str = "01011010"
    warmup_bits: int = 16
    allow_overlap: bool = False
    eye_shift_ns: float = 0.
    wideband: LossSettings | None = None
    use_macromodel: bool = False
    n_leg: LegLoad | None = None
    odt: DynamicODT | None = None
    configuration_note: str = ""
    fall_back_fixture_mode: str = ""

    def validate(self):
        if self.n_leg:
            self.n_leg.validate()
        if self.odt:
            self.odt.validate(self.step_ps)
        if self.wideband:
            self.wideband.validate()
        values = [v for v in asdict(self).values() if isinstance(v, (int, float))]
        if (not all(np.isfinite(values)) or min(self.stop_ns, self.step_ps, self.cell_ps) <= 0
                or min(self.load_pf, self.load_ohm, self.differential_ohm,
                       self.series_ohm, self.rho_uohm_cm) < 0):
            raise ValueError("时间/网格必须为正，电阻、电容和电阻率必须非负且有限。")
        if self.pattern == "edge" and self.stop_ns*1000/self.step_ps > 25000:
            raise ValueError("单边沿基础网格最多 25000 步，请缩短时间或增大时间步。")
        if self.rate_gbps <= 0 or not 1 <= self.warmup_bits <= 512:
            raise ValueError("码率必须为正；预热码元需为 1–512。")
        if not self.path or not self.model:
            raise ValueError("请选择 IBIS 文件和驱动模型。")
        if bool(self.rx_path) != bool(self.rx_model):
            raise ValueError("接收 IBIS 需要文件与模型。")
        if self.rx_package and not self.rx_path:
            raise ValueError("接收封装需要接收 IBIS 文件。")


@dataclass
class Circuit:
    mass: csc_matrix
    conductance: csc_matrix
    injection: np.ndarray
    tx: np.ndarray
    near: np.ndarray
    far: np.ndarray
    current: np.ndarray
    nodes: int
    cells: int
    max_delay_ps: float
    rx: np.ndarray
    tx_pin: np.ndarray
    pcb_c: csc_matrix
    skin_thickness: np.ndarray
    skin_resistance: np.ndarray
    port_current: csc_matrix | None = None


def make_circuit(channel, cfg, c_comp_pf, *, tx_package=ZERO_PACKAGE, rx_package=ZERO_PACKAGE,
                 rx_pf=None, rx_termination=None, macromodel=None):
    """Symmetric pi cells, preserving each original integrated L/C and Rdc."""
    if not channel.lc:
        raise ValueError("PCB 通道没有 L/C 截面。")
    rho = cfg.wideband.rho_uohm_cm if cfg.wideband and cfg.wideband.enabled else cfg.rho_uohm_cm
    if rho and len(channel.foils) != len(channel.lc):
        raise ValueError("直流铜阻需要线宽/厚度数据，请重新提取 PCB 或设电阻率为 0。")
    cells, thicknesses, max_delay = [], [], 0.
    for i, (l, c) in enumerate([] if macromodel is not None else channel.lc):
        for matrix in (l, c):
            if (np.shape(matrix) != (2, 2) or not np.isfinite(matrix).all()
                    or not np.allclose(matrix, matrix.T, atol=0., rtol=1e-9)
                    or np.linalg.eigvalsh(matrix).min() <= 0):
                raise ValueError("每段 L/C 必须为对称正定的有限 2×2 矩阵。")
        delay = float(np.sqrt(np.linalg.eigvals(l@c).real.max()))
        n = max(1, int(np.ceil(delay/(cfg.cell_ps*1e-12))))
        max_delay = max(max_delay, delay/n)
        r = np.zeros(2)
        if rho:
            for j, foil in enumerate(channel.foils[i]):
                if min(foil.length_mm, foil.width_mm, foil.thickness_mm) <= 0:
                    raise ValueError("无效的 PCB 铜箔尺寸。")
                r[j] = rho*1e-5*foil.length_mm/(foil.width_mm*foil.thickness_mm)
        if len(cells)+n > 2048:
            raise ValueError("细分后超过 2048 段，请增大单元延迟上限。")
        cells.extend([(l/n, c/n, r/n)]*n)
        if rho:
            thicknesses.extend([p.thickness_mm for p in channel.foils[i]]*n)
    count = len(cells)
    nodes = 4 if macromodel is not None else 2*(count+1)
    near = np.array([0, 1])
    far = np.array([2, 3]) if macromodel is not None else np.array([2*count, 2*count+1])
    links, caps = [], []

    def attach(pin, resistance, inductance):
        nonlocal nodes
        die = np.arange(nodes, nodes+2)
        nodes += 2
        links.append((die, pin, np.asarray(resistance), np.asarray(inductance)))
        return die

    loads = leg_loads(cfg)
    series = [leg.series_ohm for leg in loads]
    tx_pin = attach(near, series, [0.]*2) if any(series) else near
    tx, rx = tx_pin, far
    for package, pin, side in ((tx_package, tx_pin, "tx"), (rx_package, far, "rx")):
        caps.append((pin, [p.capacitance for p in package]))
        if any(p.resistance or p.inductance for p in package):
            die = attach(pin, [p.resistance for p in package], [p.inductance for p in package])
            if side == "tx":
                tx = die
            else:
                rx = die
    caps.extend(((tx, [c_comp_pf*1e-12]*2),
                 (rx, [(leg.load_pf if rx_pf is None else rx_pf)*1e-12 for leg in loads])))
    termination = rx_termination or {}
    if termination.get("rac"):
        ac = attach(rx, [termination["rac"]]*2, [0.]*2)
        caps.append((ac, [termination["cac"]]*2))
    branches = 2*(count+len(links))
    capacitance = lil_matrix((nodes, nodes))
    g = lil_matrix((nodes, nodes))
    incidence = lil_matrix((nodes, branches))
    inductances, resistances = [], []
    for i, (l, c, r) in enumerate(cells):
        for a in range(2):
            incidence[2*i+a, 2*i+a] = 1.
            incidence[2*i+2+a, 2*i+a] = -1.
            for b in range(2):
                capacitance[2*i+a, 2*i+b] += c[a, b]/2
                capacitance[2*i+2+a, 2*i+2+b] += c[a, b]/2
        inductances.append(l)
        resistances.append(np.diag(r))
    pcb_c = capacitance[:2*(count+1), :2*(count+1)].tocsc()
    capacitance *= dielectric_infinite(cfg.wideband)
    for i, (die, pin, resistance, inductance) in enumerate(links):
        for a in range(2):
            incidence[die[a], 2*(count+i)+a] = 1.
            incidence[pin[a], 2*(count+i)+a] = -1.
        inductances.append(np.diag(inductance))
        resistances.append(np.diag(resistance))
    for indices, values in caps:
        for index, value in zip(indices, values):
            capacitance[index, index] += value
    injection = np.zeros(nodes+branches)
    for a in range(2):
        if loads[a].load_ohm:
            g[far[a], far[a]] += 1/loads[a].load_ohm
            injection[far[a]] = loads[a].bias_v/loads[a].load_ohm
        for key, bias in (("rgnd", termination.get("gnd_v", 0.)),
                          ("rpower", termination.get("power_v", 0.))):
            if termination.get(key):
                g[rx[a], rx[a]] += 1/termination[key]
                injection[rx[a]] += bias/termination[key]
    if cfg.differential_ohm:
        for a in range(2):
            g[far[a], far[a]] += 1/cfg.differential_ohm
            g[far[a], far[1-a]] -= 1/cfg.differential_ohm
    inductance = (block_diag([csc_matrix(m) for m in inductances], format="csc")
                  if inductances else csc_matrix((0, 0)))
    resistance = (block_diag([csc_matrix(m) for m in resistances], format="csc")
                  if resistances else csc_matrix((0, 0)))
    mass = block_diag((capacitance, inductance), format="csc")
    k = bmat([[g, incidence], [-incidence.T, resistance]], format="csc")
    port_current = None
    if macromodel is not None:
        mass, k, port_current = macromodel.stamp(mass, k, np.r_[near, far])
        injection = np.pad(injection, (0, mass.shape[0]-len(injection)))
    return Circuit(mass, k, injection, tx, near, far, nodes+np.array([0, 1]), nodes,
                   count, max_delay*1e12, rx, tx_pin, pcb_c, np.asarray(thicknesses),
                   np.concatenate([v[2] for v in cells]) if cells else np.empty(0), port_current)


def _currents(curves, voltage, weights):
    if callable(curves):
        return curves(voltage, weights)
    if isinstance(curves, tuple):
        parts = [_currents(c, voltage[2*i:2*i+2], weights) for i, c in enumerate(curves)]
        return tuple(np.concatenate([p[i] for p in parts]) for i in range(2))
    current, derivative = np.zeros(2), np.zeros(2)
    for key in curves.curves:
        x, y, lo, hi = curves.curves[key]
        if np.any(voltage < lo-1e-10) or np.any(voltage > hi+1e-10):
            raise ValueError("PCB 非线性求解超出 IBIS I-V 电压范围，不进行外推。")
        scale = weights[:, 0] if key == "pullup" else weights[:, 1] if key == "pulldown" else 1.
        value = np.interp(voltage, x, y)
        index = np.clip(np.searchsorted(x, voltage, side="right")-1, 0, len(x)-2)
        slope = (y[index+1]-y[index])/(x[index+1]-x[index])
        slope[(voltage < x[0]) | (voltage > x[-1])] = 0.
        current += scale*value
        derivative += scale*slope
    return current, derivative


class Companion:
    def __init__(self, matrix, circuit, source_g, ports=None):
        self.tx, self.g = circuit.tx if ports is None else ports, source_g
        count = len(self.tx)
        self.identity = np.eye(count)
        size = matrix.shape[0]
        p = np.zeros((size, count))
        p[self.tx, np.arange(count)] = 1.
        conditioned = matrix + csc_matrix((np.broadcast_to(source_g, count), (self.tx, self.tx)),
                                          shape=matrix.shape)
        try:
            self.lu = splu(conditioned)
        except RuntimeError as error:
            raise ValueError("PCB 电路矩阵奇异，无法建立非线性求解。") from error
        self.response = self.lu.solve(p)
        self.reduced = self.response[self.tx]

    def solve(self, rhs, guess, curves, weights):
        linear = self.lu.solve(rhs)
        voltage = np.asarray(guess, float).copy()
        residual = np.inf
        for iteration in range(32):
            current, slope = _currents(curves, voltage, weights)
            f = voltage-linear[self.tx]+self.reduced@(current-self.g*voltage)
            residual = float(abs(f).max())
            if residual < 2e-10:
                state = linear-self.response@(current-self.g*voltage)
                return state, current, iteration+1, residual
            conductance = np.diag(slope) if slope.ndim == 1 else slope
            jac = self.identity+self.reduced@(conductance-self.g*self.identity)
            try:
                delta = np.linalg.solve(jac, -f)
            except np.linalg.LinAlgError as error:
                raise ValueError("IBIS Newton 方程奇异，请检查模型与端接。") from error
            alpha = 1.
            for _ in range(24):
                candidate = voltage+alpha*delta
                try:
                    value, _ = _currents(curves, candidate, weights)
                    trial = candidate-linear[self.tx]+self.reduced@(value-self.g*candidate)
                    if abs(trial).max() < residual:
                        voltage = candidate
                        break
                except ValueError:
                    pass  # damp the Newton trial, never extend the table
                alpha *= .5
            else:
                raise ValueError("IBIS 非线性迭代未收敛或越出 I-V 范围；请减小时间步并检查模型。")
        raise ValueError(f"IBIS Newton 迭代超过 32 次（电压残差 {residual:g}）。")


def _integrate(channel, model, cfg, rising, falling, progress, *, tx_package=ZERO_PACKAGE,
               rx_package=ZERO_PACKAGE, receiver=None, loss_band_hz=None, macromodel=None):
    termination = {}
    if receiver is not None:
        termination = {k: _pick(v, cfg.rx_corner, receiver.name+" "+k)
                       for k, v in receiver.termination.items()}
        if termination and receiver.model_type.lower() != "terminator":
            raise ValueError("Rgnd/Rpower/Rac/Cac 只支持 Terminator 接收模型。")
        if any(not np.isfinite(v) or v <= 0 for v in termination.values()):
            raise ValueError("接收端接参数必须为有限正值。")
        if ("rac" in termination) != ("cac" in termination):
            raise ValueError("接收 AC 端接需要同时给出 Rac 和 Cac。")
        if "rgnd" in termination:
            termination["gnd_v"] = receiver.reference("gnd clamp", cfg.rx_corner)
        if "rpower" in termination:
            termination["power_v"] = receiver.reference("power clamp", cfg.rx_corner)
    circuit = make_circuit(channel, cfg, model.capacitance_pf(cfg.corner), tx_package=tx_package,
                           rx_package=rx_package, rx_termination=termination,
                           rx_pf=receiver.capacitance_pf(cfg.rx_corner) if receiver else None,
                           macromodel=macromodel)
    tx_submodels = (TransmitterSubmodels(model, cfg.corner, cfg.step_ps*1e-12, cfg.fall_back_fixture_mode,
                                        progress)
                    if model.submodel_refs else None)
    tx_active = bool(tx_submodels and tx_submodels.branches)
    tx_parent = tx_submodels.parent if tx_submodels else model
    tx_curves = DieCurrents(tx_parent, cfg.corner)
    submodels = ReceiverSubmodels(receiver, cfg.rx_corner, cfg.step_ps*1e-12, progress) if receiver else None
    if macromodel is not None and submodels and submodels.dynamic:
        raise ValueError("接收动态子模型的附加频带尚未认证，请使用 PCB 线路求解而非器件宏模型。")
    if macromodel is not None and tx_active:
        raise ValueError("发送 Fall_back 的附加频带尚未认证，请用 PCB 线路求解。")
    rx_curves = (DieCurrents(receiver, cfg.rx_corner, receiver=True, allow_submodels=True)
                 if receiver else None)
    curves = (tx_curves, rx_curves) if receiver else tx_curves
    with_rx_ports = receiver is not None or cfg.odt is not None
    ports = np.r_[circuit.tx, circuit.rx] if with_rx_ports else circuit.tx
    rx_active = bool(submodels and submodels.enabled)
    extra_currents = bool(tx_active or cfg.odt or rx_active)
    if extra_currents:
        def scheduled_currents(voltage, excitation):
            drive, fraction, tx_controls, rx_controls = excitation
            tx_i, tx_g = _currents(tx_curves, voltage[:2], drive)
            if tx_active:
                sub_i, sub_g = tx_submodels.evaluate(voltage[:2], tx_controls)
                tx_i += sub_i
                tx_g += sub_g
            if not with_rx_ports:
                return tx_i, tx_g
            rx_i, rx_g = (_currents(rx_curves, voltage[2:], drive) if receiver else
                          (np.zeros(2), np.zeros(2)))
            odt_i, odt_g = (cfg.odt.currents(voltage[2:], fraction) if cfg.odt else
                            (np.zeros(2), np.zeros((2, 2))))
            if rx_active:
                sub_i, sub_g = submodels.evaluate(voltage[2:], rx_controls)
                rx_i += sub_i
                rx_g += sub_g
            jacobian = np.diag(np.r_[tx_g, rx_g])
            jacobian[2:, 2:] += odt_g
            return np.r_[tx_i, rx_i+odt_i], jacobian
        curves = scheduled_currents
    estimate = tx_parent.estimate_driver(cfg.corner)
    g = np.array([1/estimate["source_ohm"]]*2+([.001]*2 if with_rx_ports else []))
    steps = int(np.ceil(cfg.stop_ns*1000/cfg.step_ps))
    if steps > 1000000:
        raise ValueError("非线性网格超过 1000000 步，请缩短码型或增大时间步。")
    time = np.linspace(0., cfg.stop_ns*1e-9, steps+1)
    h = time[1]
    relaxations, loss_info = (build_relaxations(circuit, cfg, h, loss_band_hz or 1/h)
                             if macromodel is None else
                             ([], dict(enabled=bool(cfg.wideband and cfg.wideband.active),
                                       kind="losses included in full-channel S macromodel")))
    weights, stimulus = weights_for(time, cfg, rising, falling)
    commands = {}
    if tx_active:
        for at, levels in drive_commands(cfg):
            # Process a command at the first accepted step on or after its time.
            index = int(np.searchsorted(time, at-h*1e-9))
            if index < len(time):
                if index in commands:
                    raise ValueError("多个 Fall_back 发送命令落在同一时间步，请减小时间步。")
                commands[index] = levels
    if cfg.odt:
        cfg.odt.validate(cfg.step_ps, cfg.stop_ns)
    odt_fraction = cfg.odt.fractions(time*1e9) if cfg.odt else np.zeros(len(time))

    def excitation(n):
        return ((weights[n], odt_fraction[n], tx_submodels.controls_at(time[n]) if tx_active else None,
                 submodels.controls_at(time[n]) if rx_active else None)
                if extra_currents else weights[n])
    initial = [estimate["low_v"], estimate["high_v"]]
    if cfg.reverse:
        initial.reverse()
    if with_rx_ports:
        initial += initial.copy()
    progress.stage(f"PCB 非线性 DC 工作点：{circuit.cells} 段")
    dc = Companion(circuit.conductance, circuit, g, ports)
    if submodels and submodels.holds:
        def trial_rx_voltage():
            progress.check_cancel()
            state, *_ = dc.solve(circuit.injection, initial, curves, excitation(0))
            return state[circuit.rx]

        submodels.initialize(trial_rx_voltage)
    dc_excitation = excitation(0)
    state, current, iterations, residual = dc.solve(circuit.injection, initial, curves, dc_excitation)
    initial_dc = state.copy()
    left = 2*circuit.mass/h+circuit.conductance
    right = 2*circuit.mass/h-circuit.conductance
    for term in relaxations:
        term.initialize(state)
        left += term.stamp(left.shape[0])
    companion = Companion(left, circuit, g, ports)
    indices = np.r_[circuit.tx, circuit.near, circuit.far]
    traces = np.empty((steps+1, 8))
    clamps = np.empty((steps+1, 2))
    rx_clamps, rx_die, tx_pin = np.empty_like(clamps), np.empty_like(clamps), np.empty_like(clamps)
    odt_current = np.zeros_like(clamps)
    submodel_current = np.zeros_like(clamps)
    tx_submodel_current = np.zeros_like(clamps) if tx_active else None

    def record(n):
        traces[n, :6] = state[indices]
        traces[n, 6:] = (state[circuit.current] if circuit.port_current is None
                         else circuit.port_current@state)
        clamps[n] = tx_curves.clamps(state[circuit.tx])
        rx_clamps[n] = rx_curves.clamps(state[circuit.rx]) if receiver else 0.
        rx_die[n], tx_pin[n] = state[circuit.rx], state[circuit.tx_pin]
        if cfg.odt:
            odt_current[n] = cfg.odt.currents(state[circuit.rx], odt_fraction[n])[0]
        if rx_active:
            submodel_current[n] = submodels.evaluate(state[circuit.rx], submodels.controls_at(time[n]))[0]
        if tx_active:
            controls = tx_submodels.controls_at(time[n])
            tx_submodel_current[n] = tx_submodels.evaluate(state[circuit.tx], controls)[0]

    if tx_active:
        tx_submodels.accept(time[0], state[circuit.tx], commands.get(0))
    record(0)
    max_iterations, max_residual = iterations, residual
    progress.stage(f"PCB 非线性梯形积分：{steps} 步")
    for n in range(1, steps+1):
        if n % 32 == 0:
            progress.check_cancel()
            progress.fraction(n/steps)
        rhs = right@state+2*circuit.injection
        rhs[ports] -= current
        for term in relaxations:
            term.history(rhs)
        previous_rx = state[circuit.rx].copy() if submodels and submodels.dynamic else None
        state, current, count, error = companion.solve(rhs, state[ports], curves, excitation(n))
        if tx_active:
            tx_submodels.accept(time[n], state[circuit.tx], commands.get(n))
        if previous_rx is not None:
            submodels.accept(time[n], previous_rx, state[circuit.rx])
        for term in relaxations:
            term.advance(state)
        max_iterations, max_residual = max(max_iterations, count), max(max_residual, error)
        record(n)
    if not np.isfinite(traces).all():
        raise ValueError("非线性 PCB 结果出现非有限值。")
    dc_residual = circuit.conductance@initial_dc-circuit.injection
    dc_residual[ports] += _currents(curves, initial_dc[ports], dc_excitation)[0]
    return dict(time_ns=time*1e9, traces=traces, clamps_a=clamps, weights=weights,
        rx_die_v=rx_die, tx_pin_v=tx_pin, rx_clamps_a=rx_clamps,
        odt_fraction=odt_fraction, odt_current_a=odt_current,
        rx_submodel_a=submodel_current,
        **({"tx_submodel_a": tx_submodel_current} if tx_active else {}),
        transmitter_submodels=(tx_submodels.metadata(h*1e12) if tx_submodels else
                              dict(enabled=False, events=[])),
        receiver_submodels=submodels.metadata(h*1e12) if submodels else dict(enabled=False, events=[]),
        stimulus=stimulus,
        loss_info=loss_info,
        current_kind="first PCB cell branch" if macromodel is None else "full-channel near-port input",
        diagnostics=dict(cells=circuit.cells, max_cell_delay_ps=circuit.max_delay_ps, steps=steps,
            actual_step_ps=h*1e12, newton_max_iterations=max_iterations,
            newton_max_voltage_residual_v=max_residual,
            dc_kcl_max_a=float(abs(dc_residual[:circuit.nodes]).max()),
            dc_kvl_max_v=float(abs(dc_residual[circuit.nodes:]).max())))


def simulate_nonlinear(channel, cfg, progress=NULL, *, macromodel=None):
    cfg.validate()
    if cfg.use_macromodel and macromodel is None:
        raise ValueError("已选择器件宏模型，但没有通过认证的四端口模型。")
    progress.check_cancel()
    file = read_ibis(cfg.path)
    if cfg.model not in file.models:
        raise ValueError("所选 IBIS 模型不在当前文件内，请重新加载。")
    model = file.models[cfg.model]
    tx_package, tx_package_info = resolve_package(file, cfg.tx_package, cfg.model, cfg.corner)
    rx_file = read_ibis(cfg.rx_path) if cfg.rx_path else None
    receiver = rx_file.models.get(cfg.rx_model) if rx_file else None
    if rx_file and receiver is None:
        raise ValueError("所选接收 IBIS 模型不存在。")
    rx_package, rx_package_info = (resolve_package(rx_file, cfg.rx_package, cfg.rx_model, cfg.rx_corner)
                                  if rx_file else (ZERO_PACKAGE, dict(enabled=False)))
    device_args = dict(tx_package=tx_package, rx_package=rx_package, receiver=receiver,
                       loss_band_hz=1/(cfg.step_ps*1e-12), macromodel=macromodel)
    progress.stage("恢复 IBIS 上升/下降开关系数")
    tx_submodels = (TransmitterSubmodels(model, cfg.corner, cfg.step_ps*1e-12, cfg.fall_back_fixture_mode,
                                        progress)
                    if model.submodel_refs else None)
    tx_active = bool(tx_submodels and tx_submodels.branches)
    if tx_active and macromodel is not None:
        raise ValueError("发送 Fall_back 的附加频带尚未认证，请用 PCB 线路求解。")
    parent = tx_submodels.parent if tx_submodels else model
    fixture_current = (tx_submodels.fixture_current if tx_active and
                       cfg.fall_back_fixture_mode == "includes_fall_back" else None)
    rising = recover_switching(parent, cfg.corner, "rising", progress, fixture_current=fixture_current)
    falling = recover_switching(parent, cfg.corner, "falling", progress, fixture_current=fixture_current)
    try:
        band_check = (check_excitation_band(macromodel, rising, falling, progress,
                                            ibis_model=model, corner=cfg.corner) if macromodel else None)
    except ExcitationBandError as error:
        error.diagnostics["source"] = dict(path=file.path, sha256=file.sha256, model=model.name,
                                           corner=cfg.corner)
        raise
    if cfg.pattern != "edge":
        cfg = replace(cfg, stop_ns=pattern_duration(cfg, rising, falling, channel))
    if cfg.odt:
        cfg.odt.validate(cfg.step_ps, cfg.stop_ns)
        if macromodel and cfg.odt.events:
            # Time-varying boundaries generate additional bandwidth. Certifying
            # only the TX spectrum is insufficient for this combination.
            raise ValueError("动态 ODT 暂不与器件宏模型组合：时变边界的额外带宽尚未认证；"
                             "请使用 PCB 线路求解。")
    # Retain each file's delay and asymmetric edge timing. Never shift into the
    # plotting window to manufacture a response from an insufficient stop time.
    for edge in (rising, falling):
        changed = np.max(abs(edge.weights-edge.weights[0]), axis=1) > .1
        if not changed.any() or cfg.stop_ns*1e-9 <= edge.time_s[np.flatnonzero(changed)[0]]:
            raise ValueError("结束时间早于 IBIS 有效翻转，请增大显示时间；不自动平移 V-T。")
    coarse = _integrate(channel, model, cfg, rising, falling, progress, **device_args)
    progress.stage("复核时间步与线路网格：同时减半")
    fine = _integrate(channel, model, replace(cfg, step_ps=cfg.step_ps/2, cell_ps=cfg.cell_ps/2),
                       rising, falling, progress, **device_args)
    def check_submodel_grid(side, current_key, label):
        report = compare_events(coarse[side], fine[side], label)
        current_comparison = np.column_stack([
            np.interp(coarse["time_ns"], fine["time_ns"], fine[current_key][:, i]) for i in range(2)])
        current_error = float(abs(current_comparison-coarse[current_key]).max())
        current_tolerance = max(1e-4, .02*float(abs(fine[current_key]).max()))
        if current_error > current_tolerance:
            raise ValueError(f"{label}电流网格复核未通过：{current_error*1e3:.3g} mA > "
                             f"{current_tolerance*1e3:.3g} mA；请减小时间步。")
        return dict(report, max_current_difference_a=current_error, current_tolerance_a=current_tolerance)

    submodel_refinement = (check_submodel_grid("receiver_submodels", "rx_submodel_a", "接收子模型")
                           if receiver and receiver.submodel_refs else None)
    tx_submodel_refinement = (check_submodel_grid("transmitter_submodels", "tx_submodel_a", "发送 Fall_back")
                              if tx_active else None)
    voltages = lambda r: np.column_stack((r["traces"][:, :6], r["rx_die_v"], r["tx_pin_v"]))
    fv, cv = voltages(fine), voltages(coarse)
    comparison = np.column_stack([np.interp(coarse["time_ns"], fine["time_ns"], fv[:, i])
                                  for i in range(fv.shape[1])])
    error = float(abs(comparison-cv).max())
    tolerance = max(.002, .005*model.supply(cfg.corner))
    if error > tolerance:
        raise ValueError(f"网格复核未通过：端口电压差 {error*1000:.3g} mV > {tolerance*1000:.3g} mV；"
                         "请减小时间步及单元延迟上限。")
    v = fine["traces"]
    fine["metadata"] = dict(kind="nonlinear IBIS + coupled PCB transient",
        settings=asdict(cfg), source=dict(path=file.path, sha256=file.sha256, model=model.name,
            version=file.version, corner=cfg.corner, capacitance_pf=model.capacitance_pf(cfg.corner),
            capacitance_origin=model.capacitance_origin),
        voltage="absolute pin/die voltages from nonlinear DC operating point; fixed supply references",
        solver="sparse MNA trapezoidal rule with damped die-port Schur Newton at every time step",
        tx_package=tx_package_info, rx_package=rx_package_info,
        manual_loads=dict(p=asdict(leg_loads(cfg)[0]), n=asdict(leg_loads(cfg)[1]),
                          independent_n=cfg.n_leg is not None,
                          capacitance_used=receiver is None),
        odt=cfg.odt.metadata() if cfg.odt else dict(enabled=False),
        receiver_submodels=fine["receiver_submodels"], submodel_refinement=submodel_refinement,
        transmitter_submodels=fine["transmitter_submodels"], tx_submodel_refinement=tx_submodel_refinement,
        configuration=dict(note=cfg.configuration_note,
                           status="user-selected assumptions; not board/firmware verified"),
        receiver=(dict(path=rx_file.path, sha256=rx_file.sha256, model=receiver.name,
                       corner=cfg.rx_corner, capacitance_pf=receiver.capacitance_pf(cfg.rx_corner),
                       state="input/high-Z; clamp I-V, Terminator R/C and receiver submodels",
                       termination=receiver.termination) if receiver else dict(kind="manual R/C")),
        stimulus=fine["stimulus"],
        wideband=fine["loss_info"],
        switching=dict(rising=rising.diagnostics, falling=falling.diagnostics),
        coarse_grid=coarse["diagnostics"], fine_grid=fine["diagnostics"],
        refinement=dict(max_port_difference_v=error, tolerance_v=tolerance,
                        method=("time step halved with fixed certified S macromodel" if macromodel else
                                "time step and maximum cell delay halved together"), passed=True),
        macromodel=macromodel.metadata if macromodel else None, excitation_band_check=band_check,
        current_kind=fine["current_kind"],
        metrics=dict(rx_differential_initial_v=float(v[0, 4]-v[0, 5]),
                     rx_differential_final_v=float(v[-1, 4]-v[-1, 5]),
                     rx_pin_min_v=float(v[:, 4:6].min()), rx_pin_max_v=float(v[:, 4:6].max()),
                     tx_clamp_peak_a=float(abs(fine["clamps_a"]).max())),
        omissions=["return-conductor losses/roughness/proximity redistribution",
                   "coupled/external package models",
                   "firmware-driven ODT, TX Dynamic_clamp and TX Bus_hold",
                   "transistor-calibrated overclocking",
                   "power supply dynamics", "AMI"],
        load="IBIS receiver C_comp replaces manual C; manual R at PCB, Terminator R/C at die" if receiver
             else "manual receiver R/C (P/N may differ); not a receiver IBIS model")
    if cfg.pattern != "edge":
        fine["eye"] = make_eye(fine, cfg, rising, falling, channel)
        fine["metadata"]["eye"] = fine["eye"]["metadata"]
    return fine
