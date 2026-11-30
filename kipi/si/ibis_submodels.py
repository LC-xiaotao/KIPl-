"""IBIS 5.0 receiver submodels and accepted-step event handling.

Trigger detection is on accepted grid endpoints, never Newton trials. Pulses
start at their baseline, so starting one does not change that endpoint's KCL.
An already-running pulse cannot be retriggered: overlapping semantics are not
guessed. Production runs verify both voltage and event-grid convergence.
"""

from dataclasses import dataclass, replace
from collections import defaultdict

import numpy as np

from kipi.core.progress import NULL
from kipi.si.ibis import CORNER, _key, _model, _triplet, number
from kipi.si.ibis_submodel_timing import LEVEL_WEIGHTS, SubmodelTiming
from kipi.si.ibis_switching import DieCurrents, physical_curve


@dataclass
class PulseTable:
    time_s: np.ndarray
    voltages: tuple

    def values(self, corner):
        values = self.voltages[CORNER[corner]]
        if values[0] is None or values[-1] is None:
            raise ValueError("Pulse Table 所选列端点为 NA；请选择完整数据列，不自动替换波形。")
        valid = np.array([v is not None for v in values])
        return np.interp(self.time_s, self.time_s[valid], np.asarray(values, float)[valid])


@dataclass
class IbisSubmodel:
    name: str
    kind: str
    tables: dict
    spec: dict
    pulses: dict
    unsupported: list
    ramps: dict
    waveforms: dict


def parse_submodel(name, blocks):
    kind, spec, pulses, unsupported = "", {}, {}, []
    iv_blocks = [("model", name, ["Model_type Input"])]
    for key, value, rows in blocks:
        if key == "submodel":
            for row in rows:
                parts = row.replace("=", " ").split()
                if len(parts) == 2 and _key(parts[0]) == "submodel type":
                    kind = parts[1].lower()
                else:
                    unsupported.append(row)
        elif key == "submodel spec":
            for row in rows:
                parts = row.replace("=", " ").split()
                if not parts or _key(parts[0]) in spec:
                    raise ValueError(f"{name} Submodel Spec 参数为空或重复。")
                spec[_key(parts[0])] = _triplet(parts[1:], name+" Submodel Spec")
        elif key in ("gnd pulse table", "power pulse table"):
            clamp = key.replace("pulse table", "clamp")
            if clamp in pulses:
                raise ValueError(f"{name} Pulse Table 重复。")
            entries = []
            for row in rows:
                parts = row.split()
                if len(parts) != 4:
                    raise ValueError("Pulse Table 需要时间与 typ/min/max 四列。")
                entries.append(tuple(number(v) for v in parts))
            if (not 2 <= len(entries) <= 100 or any(v[0] is None or v[0] < 0 for v in entries)
                    or np.any(np.diff([v[0] for v in entries]) <= 0)):
                raise ValueError("Pulse Table 必须有 2–100 个非负、严格递增的时间点。")
            if entries[0][1] is None or entries[-1][1] is None:
                raise ValueError("Pulse Table 的 typ 首尾必须为数值。")
            pulses[clamp] = PulseTable(np.array([v[0] for v in entries]),
                                       tuple(tuple(v[j] for v in entries) for j in (1, 2, 3)))
        elif key in ("gnd clamp", "power clamp", "pullup", "pulldown", "ramp",
                     "rising waveform", "falling waveform"):
            iv_blocks.append((key, value, rows))
        else:
            unsupported.append(key)
    if kind not in ("dynamic_clamp", "bus_hold", "fall_back"):
        raise ValueError(f"{name} 缺少或使用未知 Submodel_type。")
    data = _model(name, iv_blocks)
    return IbisSubmodel(name, kind, data.tables, spec, pulses, unsupported, data.ramps, data.waveforms)


def _iv(curve, v):
    x, y, lo, hi = curve
    if np.any(v < lo-1e-10) or np.any(v > hi+1e-10):
        raise ValueError("IBIS 子模型超出 I-V 范围，不进行活动电流外推。")
    index = np.clip(np.searchsorted(x, v, side="right")-1, 0, len(x)-2)
    slope = (y[index+1]-y[index])/(x[index+1]-x[index])
    slope[(v < x[0]) | (v > x[-1])] = 0.
    return np.interp(v, x, y), slope


def submodel_spec(sub, key, corner, fallbacks):
    if key not in sub.spec:
        raise ValueError(f"{sub.kind} {sub.name} 缺少 {key}。")
    values = sub.spec[key]
    value = values[CORNER[corner]]
    if value is None:
        fallbacks.append(f"{sub.name}/{key}/{corner}: NA -> typ")
        return values[0]
    return value


class BusHold:
    """One latched high/low state and a current-weight transition per leg."""

    def __init__(self, parent, sub, corner, step_s, read_spec, progress):
        self.name = sub.name
        self.fall = read_spec(sub, "v trigger f")
        self.rise = read_spec(sub, "v trigger r")
        self.delay = read_spec(sub, "off delay") if "off delay" in sub.spec else None
        inherited = replace(parent, tables=sub.tables)
        self.curves = {level: physical_curve(inherited, key, corner)
                       for level, key in enumerate(("pulldown", "pullup")) if key in sub.tables}
        if not self.curves:
            raise ValueError(f"Bus_hold {self.name} 需要 Pullup 或 Pulldown I-V。")
        if self.delay is not None and (len(self.curves) != 1 or self.delay <= 0):
            raise ValueError(f"Bus_hold {self.name} 的 Off_delay 需要正时间及单侧 Pullup/Pulldown。")
        if self.delay is not None and self.delay < 4*step_s*(1-1e-12):
            raise ValueError(f"Bus_hold {self.name} 的 Off_delay 至少需覆盖 4 个基础时间步。")
        self.off = 1-next(iter(self.curves)) if self.delay is not None else 0
        self.timing = SubmodelTiming(parent, sub, self.curves, corner, step_s, progress)
        self.target = np.full(2, self.off, dtype=int)
        self.origin = LEVEL_WEIGHTS[self.target].copy()
        self.started = np.zeros(2)
        self.deadline = np.full(2, np.inf)

    def dc_level(self, leg, level):
        self.target[leg] = level
        self.origin[leg] = LEVEL_WEIGHTS[level]

    def weights_at(self, time):
        return np.array([self.timing.at(time, origin, target, started)
                         for origin, target, started in zip(self.origin, self.target, self.started)])

    def evaluate(self, voltage, weights):
        current, slope = np.zeros(2), np.zeros(2)
        for level, curve in self.curves.items():
            fraction = weights[:, level]
            active = fraction != 0.
            if active.any():
                i, g = _iv(curve, voltage[active])
                current[active] += fraction[active]*i
                slope[active] += fraction[active]*g
        return current, slope

    def accept(self, time, old, new, events):
        weights = self.weights_at(time)
        for leg, target in enumerate(self.target):
            threshold = self.fall if target else self.rise
            crossed = old[leg] > threshold >= new[leg] if target else old[leg] < threshold <= new[leg]
            expired = time >= self.deadline[leg]
            if crossed or expired:
                self.origin[leg], self.target[leg], self.started[leg] = weights[leg], 1-target, time
                self.deadline[leg] = (time+self.delay if self.delay is not None
                                      and self.target[leg] != self.off else np.inf)
                events.append(dict(submodel=self.name, kind="Bus_hold", leg=leg,
                                   action="threshold" if crossed else "off_delay",
                                   state=int(self.target[leg]),
                                   time_ns=float(time*1e9), trigger_v=float(threshold) if crossed else None))

    def metadata(self):
        return dict(name=self.name, trigger_r_v=self.rise, trigger_f_v=self.fall, off_delay_s=self.delay,
                    rise_duration_s=self.timing.duration[1], fall_duration_s=self.timing.duration[0],
                    waveform_tables_present=bool(self.timing.profiles), **self.timing.metadata())


class ReceiverSubmodels:
    def __init__(self, model, corner, step_s, progress=NULL):
        self.branches, self.events, self.ignored, self.fallbacks = [], [], [], []
        self.holds, self.inactive_fall_back, self.initial_hold_states = [], [], {}

        def read_spec(sub, key):
            return submodel_spec(sub, key, corner, self.fallbacks)

        for name, mode in model.submodel_refs:
            sub = model.submodels[name]
            if sub.kind == "fall_back":
                self.inactive_fall_back.append(name)
            if mode == "driving":
                self.ignored.append(name)
            if mode == "driving" or sub.kind == "fall_back":
                continue
            if sub.kind == "bus_hold":
                if sub.unsupported or set(sub.spec)-{"v trigger r", "v trigger f", "off delay"}:
                    raise ValueError(f"Bus_hold {name} 含不支持的参数/关键字。")
                self.holds.append(BusHold(model, sub, corner, step_s, read_spec, progress))
                continue
            if sub.unsupported or set(sub.spec)-{"v trigger r", "v trigger f"}:
                raise ValueError(f"动态钳位 {name} 含不支持的参数/关键字。")
            inherited = replace(model, tables=sub.tables, unsupported=[], submodel_refs=(), submodels={})
            curves = DieCurrents(inherited, corner, receiver=True)
            if not curves.curves:
                raise ValueError(f"动态钳位 {name} 缺少钳位 I-V。")
            if set(sub.pulses)-set(curves.curves):
                raise ValueError(f"动态钳位 {name} 的 Pulse Table 缺少对应 I-V。")
            for key, curve in curves.curves.items():
                pulse = sub.pulses.get(key)
                trigger, times, offsets = None, np.array([0.]), np.array([0.])
                if pulse:
                    trigger_key = "v trigger f" if key == "gnd clamp" else "v trigger r"
                    trigger = read_spec(sub, trigger_key)
                    times, offsets = pulse.time_s, pulse.values(corner)
                    if abs(offsets[0]-offsets[-1]) > 1e-12:
                        raise ValueError(f"动态钳位 {name} 脉冲首尾偏移必须相同。")
                    if np.diff(times).min() < 4*step_s*(1-1e-12):
                        raise ValueError("动态钳位每个脉冲表区间至少需要 4 个基础时间步；请减小时间步。")
                self.branches.append(dict(name=name, key=key, curve=curve, trigger=trigger,
                    times=times, offsets=offsets, started=np.full(2, -np.inf)))

    @property
    def dynamic(self):
        return bool(self.holds) or any(b["trigger"] is not None for b in self.branches)

    @property
    def enabled(self):
        return bool(self.branches or self.holds)

    def initialize(self, dc_voltage):
        # Evaluate both possible DC levels at a pin while holding the other
        # states fixed. Repeat until every coupled decision is self-consistent.
        variables = [(hold, leg) for hold in self.holds if hold.delay is None for leg in range(2)]
        seen = set()
        while variables:
            initial = tuple(hold.target[leg] for hold, leg in variables)
            if initial in seen or len(seen) >= 32:
                raise ValueError("Bus_hold 的耦合 DC 初始状态不收敛；请检查偏置和阈值。")
            seen.add(initial)
            for hold, leg in variables:
                hold.dc_level(leg, 0)
                low = dc_voltage()[leg]
                hold.dc_level(leg, 1)
                high = dc_voltage()[leg]
                low_valid = low < hold.fall and low <= hold.rise
                high_valid = high > hold.rise and high >= hold.fall
                level = high_valid if low_valid != high_valid else low > .5*(hold.fall+hold.rise)
                hold.dc_level(leg, int(level))
            if initial == tuple(hold.target[leg] for hold, leg in variables):
                break
        self.initial_hold_states = {hold.name: hold.target.tolist() for hold in self.holds}

    def controls_at(self, time):
        offsets = [np.interp(time-b["started"], b["times"], b["offsets"]) for b in self.branches]
        return offsets, [hold.weights_at(time) for hold in self.holds]

    def evaluate(self, voltage, controls):
        offsets, fractions = controls
        current, slope = np.zeros(2), np.zeros(2)
        for b, offset in zip(self.branches, offsets):
            # Both physical-voltage I-V curves move by +offset: the POWER
            # table's subtract rule reverses again on conversion from Vref-Vdie.
            i, g = _iv(b["curve"], voltage-offset)
            current += i
            slope += g
        for hold, fraction in zip(self.holds, fractions):
            i, g = hold.evaluate(voltage, fraction)
            current += i
            slope += g
        return current, slope

    def accept(self, time, old_voltage, voltage):
        for hold in self.holds:
            hold.accept(time, old_voltage, voltage, self.events)
        for b in self.branches:
            trigger = b["trigger"]
            if trigger is None:
                continue
            crossed = ((old_voltage > trigger) & (voltage <= trigger) if b["key"] == "gnd clamp"
                       else (old_voltage < trigger) & (voltage >= trigger))
            for leg in np.flatnonzero(crossed):
                if time-b["started"][leg] < b["times"][-1]-1e-18:
                    raise ValueError(f"动态钳位 {b['name']} 脉冲尚未结束就再次触发；暂不猜测重触发规则。")
                b["started"][leg] = time
                self.events.append(dict(submodel=b["name"], clamp=b["key"], leg=int(leg),
                                        time_ns=float(time*1e9), trigger_v=float(trigger)))

    def metadata(self, step_ps):
        names = list(dict.fromkeys([b["name"] for b in self.branches]+[h.name for h in self.holds]))
        kinds = (["Dynamic_clamp"] if self.branches else [])+(["Bus_hold"] if self.holds else [])
        return dict(enabled=self.enabled, dynamic=self.dynamic, names=names, kinds=kinds,
                    ignored_driving_only=self.ignored, spec_na_fallbacks=self.fallbacks,
                    inactive_fall_back=self.inactive_fall_back, bus_hold=[h.metadata() for h in self.holds],
                    initial_bus_hold_state_p_n=self.initial_hold_states,
                    events=self.events, event_grid_ps=step_ps,
                    trigger_method="first accepted grid endpoint across die-voltage threshold; no DC trigger",
                    initialization="pulse baseline; Bus_hold DC threshold/midpoint; timed latches start off",
                    repeat_policy="Dynamic_clamp retrigger before pulse completion rejected",
                    current="additive to parent die currents; C_comp inherited once from parent")


def compare_events(coarse, fine, label="接收子模型"):
    if coarse.get("initial_bus_hold_state_p_n") != fine.get("initial_bus_hold_state_p_n"):
        raise ValueError("Bus_hold 粗细网格的初始保持状态不同。")
    # Independent branches can swap ordering when their crossings are close.
    def groups(events):
        grouped = defaultdict(list)
        for event in events:
            grouped[event["submodel"], event["leg"]].append(event)
        return grouped

    ga, gb = groups(coarse["events"]), groups(fine["events"])
    if ga.keys() != gb.keys() or any(len(ga[k]) != len(gb[k]) for k in ga):
        raise ValueError(f"{label}粗细网格触发次数不同，请减小时间步并检查阈值附近振铃。")
    difference = 0.
    for key, events in ga.items():
        # GND and POWER pulses are independent even on the same pad.
        ordered = lambda items: sorted(items, key=lambda e: e.get("clamp", ""))
        for a, b in zip(ordered(events), ordered(gb[key])):
            fields = ("clamp", "action", "state", "edge")
            if any(a.get(field) != b.get(field) for field in fields):
                raise ValueError(f"{label}粗细网格的触发类型或状态顺序不同。")
            difference = max(difference, abs(a["time_ns"]-b["time_ns"])*1000)
    limit = 2*coarse["event_grid_ps"]
    if difference > limit+1e-8:
        raise ValueError(f"{label}触发时刻网格复核未通过，请减小时间步。")
    return dict(passed=True, max_event_difference_ps=float(difference), tolerance_ps=limit)
