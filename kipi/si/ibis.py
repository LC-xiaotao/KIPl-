"""IBIS static data reader and explicitly approximate linear source estimation.

This reader also retains V-T fixtures, package/pin mapping and Terminator data.
Dynamic evaluation lives in ibis_switching/nonlinear_pcb; the static estimation
functions below remain explicit approximations. Vendor data is not board calibration.
"""

from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re

import numpy as np

from kipi.si.terminations import Terminations

CORNER = {"typ": 0, "min": 1, "max": 2}
_NUMBER = re.compile(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)([a-zA-Z]*)$")
_SCALE = dict(T=1e12, G=1e9, M=1e6, k=1e3, K=1e3, m=1e-3,
              u=1e-6, n=1e-9, p=1e-12, f=1e-15)
_UNITS = {"", "v", "a", "f", "h", "s", "ohm", "ohms"}


def number(token):
    if token.upper() == "NA":
        return None
    match = _NUMBER.fullmatch(token)
    if not match:
        raise ValueError(f"无法读取 IBIS 数值：{token}")
    value, suffix = float(match[1]), match[2]
    if suffix and suffix[0] in _SCALE:
        value *= _SCALE[suffix[0]]
        suffix = suffix[1:]
    if suffix.lower() not in _UNITS or not np.isfinite(value):
        raise ValueError(f"无效的 IBIS 数值或单位：{token}")
    return value


def _key(text):
    return " ".join(text.replace("_", " ").lower().split())


def _triplet(tokens, context):
    if len(tokens) != 3:
        raise ValueError(f"{context} 需要 typ/min/max 三列。")
    values = tuple(number(v) for v in tokens)
    if values[0] is None:
        raise ValueError(f"{context} 的 typ 不能是 NA。")
    return values


def _pick(values, corner, context):
    if corner not in CORNER:
        raise ValueError("IBIS corner 必须是 typ、min 或 max。")
    value = values[CORNER[corner]]
    if value is None:
        raise ValueError(f"{context} 的 {corner} 数据为 NA，请选择有数据的 corner；不自动替换为 typ。")
    return value


@dataclass
class IVTable:
    voltage: np.ndarray
    currents: tuple

    def at(self, voltage, corner, context, *, clamp=False):
        values = self.currents[CORNER[corner]]
        if any(v is None for v in values):
            raise ValueError(f"{context} 的 {corner} I-V 列含 NA。")
        lo, hi = self.voltage[0], self.voltage[-1]
        if voltage < lo-1e-10 or voltage > hi+1e-10:
            # An exactly-off diode tail may be continued as zero. Never extend a
            # nonzero clamp slope or an active-driver curve beyond its tabulation.
            endpoint = values[0] if voltage < lo else values[-1]
            if clamp and abs(endpoint) <= 1e-12:
                return 0.
            raise ValueError(f"{context} 的 I-V 范围不覆盖 {voltage:g} V，不进行外推。")
        return float(np.interp(voltage, self.voltage, values))


@dataclass
class IbisModel:
    name: str
    model_type: str
    polarity: str
    capacitance: tuple | None
    voltage: tuple | None
    references: dict
    tables: dict
    ramps: dict
    keywords: list
    unsupported: list = field(default_factory=list)
    waveforms: dict = field(default_factory=dict)
    capacitance_origin: str = "[Model] C_comp"
    termination: dict = field(default_factory=dict)
    submodel_refs: tuple = ()
    submodels: dict = field(default_factory=dict)

    def capacitance_pf(self, corner):
        if self.capacitance is None:
            raise ValueError(f"{self.name} 缺少 C_comp；分拆电容或外部模型暂不支持。")
        c = _pick(self.capacitance, corner, self.name+" C_comp")
        if c < 0:
            raise ValueError("C_comp 不能为负。")
        return c*1e12

    def supply(self, corner):
        if self.voltage is None:
            raise ValueError(f"{self.name} 缺少 [Voltage Range]。")
        v = _pick(self.voltage, corner, self.name+" Voltage Range")
        if v <= 0:
            raise ValueError("IBIS 供电电压必须为正。")
        return v

    def reference(self, key, corner):
        if key+" reference" in self.references:
            return _pick(self.references[key+" reference"], corner, self.name+" "+key+" reference")
        return self.supply(corner) if key in ("pullup", "power clamp") else 0.

    def current(self, voltage, state, corner):
        total = 0.
        for key in ("pullup" if state == "high" else "pulldown", "gnd clamp", "power clamp"):
            if key not in self.tables:
                if "clamp" in key:
                    continue
                raise ValueError(f"{self.name} 缺少 [{key}]。")
            reference = self.reference(key, corner)
            x = reference-voltage if key in ("pullup", "power clamp") else voltage-reference
            total += self.tables[key].at(x, corner, self.name+" "+key, clamp="clamp" in key)
        return total

    def unloaded_voltage(self, state, corner):
        """Find a stable piecewise-linear zero nearest the appropriate supply rail.

        Small tabulated leakage can put VOL just below ground or VOH above VDD.
        Search only the intersection of supported table domains, never extrapolate
        an active I-V curve or force a root to the nominal rail.
        """
        active = "pullup" if state == "high" else "pulldown"
        if active not in self.tables:
            raise ValueError(f"{self.name} 缺少 [{active}]。")
        rail = self.reference(active, corner)
        lo, hi, knots = -np.inf, np.inf, [rail]
        for key in (active, "gnd clamp", "power clamp"):
            if key not in self.tables:
                continue
            table = self.tables[key]
            currents = table.currents[CORNER[corner]]
            if any(v is None for v in currents):
                raise ValueError(f"{self.name} {key} 的 {corner} I-V 列含 NA。")
            reference = self.reference(key, corner)
            x = reference-table.voltage if key in ("pullup", "power clamp") else reference+table.voltage
            order = np.argsort(x)
            x, y = x[order], np.asarray(currents)[order]
            lower, upper = x[0], x[-1]
            if "clamp" in key:
                if abs(y[0]) <= 1e-12:
                    lower = -np.inf
                if abs(y[-1]) <= 1e-12:
                    upper = np.inf
            lo, hi = max(lo, lower), min(hi, upper)
            knots.extend(x)
        if lo >= hi:
            raise ValueError("I-V 表的有效电压范围没有交集。")
        x = np.unique([lo, hi, *(v for v in knots if lo <= v <= hi)])
        y = [self.current(v, state, corner) for v in x]
        roots = [a-ia*(b-a)/(ib-ia) for a, b, ia, ib in zip(x[:-1], x[1:], y[:-1], y[1:])
                 if ia <= 0 <= ib and ib > ia]
        if not roots:
            raise ValueError(f"{self.name} {state} 在已给 I-V 范围内没有稳定的零电流交点。")
        return float(min(roots, key=lambda v: abs(v-rail)))

    def estimate_driver(self, corner):
        if self.model_type.lower() not in ("output", "i/o", "3-state"):
            raise ValueError(f"{self.name} 的 Model_type={self.model_type} 不是支持的推挽输出。")
        if self.unsupported:
            raise ValueError(f"{self.name} 包含不支持的电气结构：{', '.join(self.unsupported)}。")
        self.capacitance_pf(corner)
        low_ref, high_ref = self.reference("pulldown", corner), self.reference("pullup", corner)
        if high_ref <= low_ref:
            raise ValueError("Pullup Reference 必须高于 Pulldown Reference。")
        low = self.unloaded_voltage("low", corner)
        high = self.unloaded_voltage("high", corner)
        if high-low <= 1e-6:
            raise ValueError("IBIS 静态电平跨度不足。")
        bias = .5*(high+low)
        low_i, high_i = self.current(bias, "low", corner), self.current(bias, "high", corner)
        if low_i <= 0 or high_i >= 0:
            raise ValueError("IBIS 半电源点的拉高/拉低电流符号不符合推挽输出，不能估算正源阻抗。")
        r_low, r_high = (bias-low)/low_i, (high-bias)/-high_i
        return dict(low_v=low, high_v=high, bias_v=bias, pullup_secant_ohm=r_high,
                    pulldown_secant_ohm=r_low, source_ohm=.5*(r_low+r_high),
                    source_pf=self.capacitance_pf(corner), differential_swing_v=2*(high-low),
                    method="mean high/low half-swing secant resistance; constant linear approximation")


@dataclass
class IbisFile:
    path: str
    sha256: str
    version: str
    models: dict[str, IbisModel]
    components: dict = field(default_factory=dict)
    selectors: dict = field(default_factory=dict)
    submodels: dict = field(default_factory=dict)


@dataclass
class Waveform:
    time_s: np.ndarray
    voltages: tuple
    fixture: dict

    def values(self, corner):
        values = self.voltages[CORNER[corner]]
        if any(v is None for v in values):
            raise ValueError(f"V-T 波形的 {corner} 列含 NA。")
        return np.asarray(values, float)

    def load(self, corner):
        r = self.fixture.get("r fixture")
        v = self.fixture.get("v fixture "+corner, self.fixture.get("v fixture"))
        if r is None or r <= 0 or v is None:
            raise ValueError("V-T 波形需要正 R_fixture 和有效 V_fixture。")
        extras = {k: v for k, v in self.fixture.items()
                  if k not in ("r fixture", "v fixture", "v fixture min", "v fixture max") and v != 0}
        if extras:
            raise ValueError("当前 V-T 提取仅支持纯电阻夹具；不支持："+", ".join(extras))
        return r, v


def _waveform(rows, name):
    fixture, values = {}, []
    for row in rows:
        pieces = row.replace("=", " ").split()
        if not pieces:
            continue
        if pieces[0][0].isalpha() and pieces[0].upper() != "NA":
            if len(pieces) != 2:
                raise ValueError(f"{name} 的 V-T 夹具参数格式错误。")
            fixture[_key(pieces[0])] = number(pieces[1])
        else:
            if len(pieces) != 4:
                raise ValueError(f"{name} V-T 表需要时间及三列电压。")
            t = number(pieces[0])
            if t is None or t < 0:
                raise ValueError("V-T 时间必须非负。")
            values.append((t, *_triplet(pieces[1:], name+" V-T")))
    if len(values) < 4 or np.any(np.diff([v[0] for v in values]) <= 0):
        raise ValueError(f"{name} V-T 时间必须严格递增，且至少四个点。")
    return Waveform(np.asarray([v[0] for v in values]),
                    tuple(tuple(v[j] for v in values) for j in (1, 2, 3)), fixture)


def _model(name, blocks):
    params, tables, refs, ramps, keywords = {}, {}, {}, {}, []
    waveforms, cap_corner, termination = {"rising": [], "falling": []}, {}, {}
    voltage = None
    submodel_refs = []
    for key, value, rows in blocks:
        keywords.append(key)
        if key == "model":
            for row in rows:
                pieces = row.replace("=", " ").split()
                if pieces:
                    params[_key(pieces[0])] = pieces[1:]
        elif key == "add submodel":
            for row in rows:
                pieces = row.split()
                if len(pieces) != 2 or pieces[1].lower() not in ("all", "driving", "non-driving"):
                    raise ValueError("[Add Submodel] 需要名称和 Driving/Non-Driving/All。")
                if pieces[0] in [r[0] for r in submodel_refs]:
                    raise ValueError("[Add Submodel] 引用重复。")
                submodel_refs.append((pieces[0], pieces[1].lower()))
        elif key == "c comp corner":
            for row in rows:
                pieces = row.replace("=", " ").split()
                if pieces:
                    cap_corner[_key(pieces[0])] = _triplet(pieces[1:], name+" C Comp Corner")
        elif key in ("rising waveform", "falling waveform"):
            waveforms[key.split()[0]].append(_waveform(rows, name))
        elif key in ("rgnd", "rpower", "rac", "cac"):
            termination[key] = _triplet((value+" "+" ".join(rows)).split(), name+" "+key)
        elif key in ("voltage range", "pullup reference", "pulldown reference",
                     "gnd clamp reference", "power clamp reference"):
            tokens = (value+" "+" ".join(rows)).split()
            triplet = _triplet(tokens, name+" "+key)
            if key == "voltage range":
                voltage = triplet
            else:
                refs[key] = triplet
        elif key in ("pullup", "pulldown", "gnd clamp", "power clamp"):
            if key in tables:
                raise ValueError(f"{name} 的 [{key}] 重复。")
            values = []
            for row in rows:
                tokens = row.split()
                if len(tokens) != 4:
                    raise ValueError(f"{name} [{key}] I-V 表需要电压及三列电流。")
                x = number(tokens[0])
                if x is None:
                    raise ValueError("I-V 表电压不能为 NA。")
                values.append((x, *_triplet(tokens[1:], name+" "+key)))
            if len(values) < 2:
                raise ValueError(f"{name} [{key}] 需要至少两个点。")
            delta = np.diff([v[0] for v in values])
            if np.all(delta < 0):
                values.reverse()
            elif not np.all(delta > 0):
                raise ValueError(f"{name} [{key}] 电压必须严格单调，不能有重复点。")
            tables[key] = IVTable(np.array([v[0] for v in values]),
                                  tuple(tuple(v[j] for v in values) for j in (1, 2, 3)))
        elif key == "ramp":
            for row in rows:
                pieces = row.replace("=", " ").split()
                if pieces and pieces[0].lower() in ("dv/dt_r", "dv/dt_f"):
                    if len(pieces) != 4:
                        raise ValueError("[Ramp] 需要三列 dV/dt。")
                    values = []
                    for token in pieces[1:]:
                        if token.upper() == "NA":
                            values.append(None)
                            continue
                        dv, slash, dt = token.partition("/")
                        if not slash:
                            raise ValueError("[Ramp] dV/dt 必须保留电压/时间分式。")
                        pair = number(dv), number(dt)
                        if any(v is None or v <= 0 for v in pair):
                            raise ValueError("[Ramp] 电压幅度和时间必须为正。")
                        values.append(pair)
                    ramps[pieces[0].lower()] = values
                elif pieces and pieces[0].lower() == "r_load":
                    if len(pieces) != 2:
                        raise ValueError("[Ramp] 的 R_load 需要一个数值。")
                    ramps["r_load"] = number(pieces[1])
    model_type = " ".join(params.get("model type", []))
    if not model_type:
        raise ValueError(f"{name} 缺少 Model_type。")
    caps = cap_corner or {k: _triplet(v, name+" "+k) for k, v in params.items() if k.startswith("c comp")}
    origin = "[C Comp Corner]" if cap_corner else "[Model]"
    capacitance = caps.get("c comp")
    if capacitance is not None:
        origin += " C_comp (split alternatives not added)"
    elif caps:
        keys = ("c comp pullup", "c comp pulldown", "c comp power clamp", "c comp gnd clamp")
        parts = [caps[k] for k in keys if k in caps]
        if parts:
            capacitance = tuple(None if any(p[i] is None for p in parts) else sum(p[i] for p in parts)
                                for i in range(3))
            origin += " sum of split C_comp_*; fixed supply references"
    unsupported = [k for k in keywords if k in (
        "external model", "external circuit", "add submodel", "series current", "series mosfet")]
    return IbisModel(name, model_type, " ".join(params.get("polarity", ["unspecified"])),
                     capacitance, voltage, refs, tables, ramps, keywords, unsupported, waveforms, origin,
                     termination, tuple(submodel_refs))


def read_ibis(path):
    path = Path(path).resolve()
    if path.stat().st_size > 32 << 20:
        raise ValueError("IBIS 文件超过 32 MiB。")
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin1")
    version, comment, current, block, ended = "", "|", None, None, False
    models, collected, all_blocks, sub_collected = {}, {}, [], {}
    sub_current = None
    for line in text.splitlines():
        declaration = re.match(r"^\s*\[Comment[ _]Char\]\s*(\S)_char(?:\s|$)", line, re.I)
        if declaration:
            comment = declaration[1]
            continue
        line = line.split(comment, 1)[0].strip()
        if not line:
            continue
        match = re.match(r"^\[([^]]+)\]\s*(.*)$", line)
        if match:
            key, value = _key(match[1]), match[2].strip()
            if key == "comment char":
                if not value or not value.endswith("_char"):
                    raise ValueError("无效的 [Comment Char]。")
                comment = value[0]
            elif key == "ibis ver":
                version = value
            elif key == "model":
                if not value or value in collected:
                    raise ValueError("IBIS 模型名称缺失或重复。")
                current = value
                sub_current = None
                collected[current] = []
            elif key == "submodel":
                if not value or value in sub_collected:
                    raise ValueError("IBIS 子模型名称缺失或重复。")
                current, sub_current = None, value
                sub_collected[value] = []
            elif key in ("component", "end"):
                current = sub_current = None
                if key == "end":
                    ended = True
                    break
            elif key == "model selector":
                current = sub_current = None
            block = (key, value, [])
            all_blocks.append(block)
            if current:
                collected[current].append(block)
            if sub_current:
                sub_collected[sub_current].append(block)
        elif block is not None:
            block[2].append(line)
    if not version or not ended or not collected:
        raise ValueError("需要包含 [IBIS Ver]、[Model] 与 [End] 的 IBIS 文件。")
    for name, blocks in collected.items():
        models[name] = _model(name, blocks)
    # Import locally: the submodel reader reuses the checked I-V table parser.
    from kipi.si.ibis_submodels import parse_submodel
    submodels = {name: parse_submodel(name, blocks) for name, blocks in sub_collected.items()}
    for model in models.values():
        for name, mode in model.submodel_refs:
            if name not in submodels:
                raise ValueError(f"{model.name} 引用了不存在的子模型 {name}。")
            kind = model.model_type.lower()
            if ((kind == "input" and mode == "driving")
                    or (kind.startswith(("output", "open")) and mode == "non-driving")
                    or kind in ("series", "series_switch")):
                raise ValueError(f"{model.name} 的子模型模式 {mode} 与 Model_type 冲突。")
            model.submodels[name] = submodels[name]
    components, selectors, component = {}, {}, None
    for key, value, rows in all_blocks:
        if key == "component":
            component = dict(pins={}, package={})
            components[value] = component
        elif key == "model selector":
            selectors[value] = {r.split()[0]: " ".join(r.split()[1:]) for r in rows if r.split()}
        elif component is not None and key == "package":
            for row in rows:
                pieces = row.split()
                if pieces:
                    component["package"][_key(pieces[0])] = _triplet(pieces[1:], "Package")
        elif component is not None and key in ("package model", "alternate package models"):
            component["advanced_package"] = value or key
        elif component is not None and key == "pin":
            headers = [_key(v) for v in value.split()]
            for row in rows:
                pieces = row.split()
                if len(pieces) not in (3, 6):
                    raise ValueError("IBIS [Pin] 行必须有三列或六列。")
                parasitics = {}
                if len(pieces) == 6:
                    if sorted(headers[2:]) != ["c pin", "l pin", "r pin"]:
                        raise ValueError("IBIS [Pin] 六列数据需要 R_pin/L_pin/C_pin 列标题。")
                    parasitics = dict(zip(headers[2:], (number(v) for v in pieces[3:])))
                component["pins"][pieces[0]] = dict(signal=pieces[1], model=pieces[2],
                    rlc=tuple(parasitics.get(k) for k in ("r pin", "l pin", "c pin")))
    return IbisFile(str(path), hashlib.sha256(raw).hexdigest(), version, models,
                    components, selectors, submodels)


def ibis_terminals(tx_path, tx_name, rx_path, rx_name, corner, *, series_ohm=0., load_ohm=0.,
                   differential_ohm=100., receiver_pf=None):
    tx_file = read_ibis(tx_path)
    rx_file = read_ibis(rx_path) if receiver_pf is None else None
    if tx_name not in tx_file.models or (rx_file and rx_name not in rx_file.models):
        raise ValueError("所选 IBIS 模型不在当前文件内，请重新加载选择。")
    if not np.isfinite(series_ohm) or series_ohm < 0:
        raise ValueError("附加串阻必须为有限非负值。")
    tx, rx = tx_file.models[tx_name], rx_file.models[rx_name] if rx_file else None
    if rx and (rx.model_type.lower() not in ("input", "i/o", "3-state") or rx.unsupported):
        raise ValueError("接收模型必须是 Input/I/O/3-state，且不使用外部电气子模型。")
    estimate = tx.estimate_driver(corner)
    terminals = Terminations(estimate["source_ohm"], estimate["source_pf"],
                             load_ohm, rx.capacitance_pf(corner) if rx else receiver_pf,
                             differential_ohm, series_ohm)
    terminals.validate()
    metadata = dict(kind="IBIS static linear estimate; NOT nonlinear IBIS transient",
                    corner=corner, estimate=estimate, series_ohm=series_ohm,
                    tx=dict(path=tx_file.path, sha256=tx_file.sha256, model=tx_name, version=tx_file.version,
                            model_type=tx.model_type, polarity=tx.polarity, ramps=tx.ramps,
                            file_model_keywords=tx.keywords, capacitance_origin=tx.capacitance_origin),
                    rx=(dict(path=rx_file.path, sha256=rx_file.sha256, model=rx_name, version=rx_file.version,
                            model_type=rx.model_type, file_model_keywords=rx.keywords,
                            capacitance_origin=rx.capacitance_origin) if rx else
                        dict(kind="manual receiver capacitance; no receiver IBIS",
                             capacitance_pf=receiver_pf)),
                    omissions=["package RLC and pin mapping", "nonlinear time-varying I-V and clamps",
                               "V-T and ramp switching recovery", "power-aware models", "AMI"],
                    edge="user Gaussian edge; Ramp includes C_comp/fixture and is not reused as source",
                    pair="identical single-ended equivalents driven complementarily; no pin auto-binding",
                    clamp_extrapolation="zero beyond exactly-off clamp endpoint; no active I-V extrapolation")
    return terminals, estimate["differential_swing_v"], metadata
