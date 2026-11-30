"""IBIS Fall_back driving state, driven by logic commands and TX die voltage.

The auxiliary I-V is additive. Current weights are continuous at both
commands and accepted threshold events, preserving the MNA history current.
"""

from dataclasses import replace

import numpy as np

from kipi.core.progress import NULL
from kipi.si.ibis_submodels import _iv, submodel_spec
from kipi.si.ibis_submodel_timing import LEVEL_WEIGHTS, SubmodelTiming
from kipi.si.ibis_switching import physical_curve


def has_fall_back(model):
    return any(mode != "non-driving" and model.submodels[name].kind == "fall_back"
               for name, mode in model.submodel_refs)


class FallBackBranch:
    def __init__(self, parent, sub, corner, step_s, fallbacks, progress):
        self.name = sub.name
        if sub.unsupported or set(sub.spec)-{"v trigger f", "v trigger r"}:
            raise ValueError(f"Fall_back {self.name} 含不支持的参数或关键字，不能使用 Off_delay。")
        keys = [k for k in ("pulldown", "pullup") if k in sub.tables]
        if len(keys) != 1:
            raise ValueError(f"Fall_back {self.name} 必须恰有一组 Pullup 或 Pulldown。")
        key = keys[0]
        self.on = int(key == "pullup")
        self.curve = physical_curve(replace(parent, tables=sub.tables), key, corner)
        self.threshold = [submodel_spec(sub, k, corner, fallbacks) for k in ("v trigger f", "v trigger r")]
        self.timing = SubmodelTiming(parent, sub, {self.on: self.curve}, corner, step_s, progress)
        self.target = np.full(2, 1-self.on, dtype=int)
        self.origin = LEVEL_WEIGHTS[self.target].copy()
        self.started = np.zeros(2)
        self.cycle = [None, None]

    def weights_at(self, time):
        return np.array([self.timing.at(time, origin, target, started)
                         for origin, target, started in zip(self.origin, self.target, self.started)])

    def _passed(self, direction, voltage):
        threshold = self.threshold[direction]
        return voltage > threshold if direction else voltage < threshold

    def _transition(self, leg, time, target, action, voltage, direction, events):
        if self.target[leg] == target:
            return
        origin = self.timing.at(time, self.origin[leg], self.target[leg], self.started[leg])
        self.origin[leg], self.target[leg], self.started[leg] = origin, target, time
        events.append(dict(submodel=self.name, kind="Fall_back", leg=leg, state=target,
                           auxiliary_on=target == self.on, action=action, time_ns=float(time*1e9),
                           die_voltage_v=float(voltage), trigger_v=self.threshold[direction],
                           edge="rising" if direction else "falling"))

    def command(self, leg, time, direction, voltage, events):
        if self._passed(direction, voltage):
            self.cycle[leg] = None
            return
        self.cycle[leg] = direction
        self._transition(leg, time, direction, "command", voltage, direction, events)

    def accept(self, time, voltage, events):
        for leg, direction in enumerate(self.cycle):
            if direction is not None and self._passed(direction, voltage[leg]):
                self.cycle[leg] = None
                self._transition(leg, time, 1-direction, "threshold", voltage[leg], direction, events)

    def evaluate(self, voltage, weights):
        weight = weights[:, self.on]
        active = weight != 0.
        current, slope = np.zeros_like(voltage), np.zeros_like(voltage)
        if active.any():
            i, g = _iv(self.curve, voltage[active])
            current[active], slope[active] = weight[active]*i, weight[active]*g
        return current, slope

    def fixture_current(self, direction, time, wave_time, wave_voltage, voltage):
        """Replay one command on a known fixture voltage; interpolate its first crossing."""
        if self._passed(direction, wave_voltage[0]):
            return np.zeros_like(time)
        off = LEVEL_WEIGHTS[1-self.on]
        weights = self.timing.at(time, off, direction, 0.)
        crossings = np.flatnonzero(self._passed(direction, wave_voltage))
        if len(crossings):
            i = crossings[0]
            threshold = self.threshold[direction]
            alpha = (threshold-wave_voltage[i-1])/(wave_voltage[i]-wave_voltage[i-1])
            t = wave_time[i-1]+alpha*(wave_time[i]-wave_time[i-1])
            after = time >= t
            at_cross = self.timing.at(t, off, direction, 0.)
            weights[after] = self.timing.at(time[after], at_cross, 1-direction, t)
        return self.evaluate(voltage, weights)[0]

    def metadata(self):
        return dict(name=self.name, branch="pullup" if self.on else "pulldown",
                    trigger_f_v=self.threshold[0], trigger_r_v=self.threshold[1],
                    fall_duration_s=self.timing.duration[0], rise_duration_s=self.timing.duration[1],
                    waveform_tables_present=bool(self.timing.profiles),
                    final_auxiliary_on_p_n=(self.target == self.on).tolist(), **self.timing.metadata())


class TransmitterSubmodels:
    def __init__(self, model, corner, step_s, fixture_mode, progress=NULL):
        self.branches, self.events, self.ignored, self.fallbacks = [], [], [], []
        self.corner, self.fixture_mode = corner, fixture_mode
        for name, mode in model.submodel_refs:
            sub = model.submodels[name]
            if mode == "non-driving":
                self.ignored.append(name)
                continue
            if sub.kind != "fall_back":
                raise ValueError(f"发送子模型 {name} ({sub.kind}) 尚未支持。")
            self.branches.append(FallBackBranch(model, sub, corner, step_s, self.fallbacks, progress))
        if self.branches and fixture_mode not in ("parent_only", "includes_fall_back"):
            raise ValueError("请按模型说明选择发送 V-T 夹具是否已包含 Fall_back 电流。")
        if "add submodel" in model.unsupported and not model.submodel_refs:
            raise ValueError("发送 IBIS 的 [Add Submodel] 缺少引用。")
        # Only this PCB path handles the active additions. Keep isolated
        # driver replay and static estimates' original validation contracts.
        self.parent = replace(model, unsupported=[k for k in model.unsupported if k != "add submodel"],
                              submodel_refs=(), submodels={}) if model.submodel_refs else model

    def fixture_current(self, edge, time, wave, voltage):
        if wave.time_s[0] != 0.:
            raise ValueError("含 Fall_back 的夹具 V-T 必须从 t=0 记录，才能重建辅助电流。")
        source_voltage = wave.values(self.corner)
        current = np.zeros_like(time)
        direction = int(edge == "rising")
        for branch in self.branches:
            current += branch.fixture_current(direction, time, wave.time_s, source_voltage, voltage)
        return current

    def controls_at(self, time):
        return [branch.weights_at(time) for branch in self.branches]

    def evaluate(self, voltage, controls):
        current, slope = np.zeros(2), np.zeros(2)
        for branch, weights in zip(self.branches, controls):
            i, g = branch.evaluate(voltage, weights)
            current += i
            slope += g
        return current, slope

    def accept(self, time, voltage, command=None):
        for branch in self.branches:
            branch.accept(time, voltage, self.events)
            if command is not None:
                for leg, direction in enumerate(command):
                    branch.command(leg, time, direction, voltage[leg], self.events)

    def metadata(self, step_ps):
        return dict(enabled=bool(self.branches), branches=[b.metadata() for b in self.branches],
                    events=self.events, event_grid_ps=step_ps, fixture_mode=self.fixture_mode or None,
                    ignored_non_driving=self.ignored, spec_na_fallbacks=self.fallbacks,
                    timing="extracted V-T or Ramp; sampled command and TX die threshold; DC starts off",
                    current="additive signed terminal current; parent C_comp used once")
