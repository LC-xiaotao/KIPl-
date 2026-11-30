"""Current weights for the internal buffer in IBIS Bus_hold and Fall_back."""

import numpy as np

from kipi.core.progress import NULL
from kipi.si.ibis import CORNER
from kipi.si.ibis_switching import solve_fixture_weights

LEVEL_WEIGHTS = np.eye(2)  # columns: pulldown, pullup
EDGES = ("falling", "rising")
TABLES = ("pulldown", "pullup")


class SubmodelTiming:
    def __init__(self, parent, sub, curves, corner, step_s, progress=NULL):
        self.duration, self.profiles, self.diagnostics = [], {}, {}
        self.ramp_load = sub.ramps.get("r_load", 50.)
        if self.ramp_load is None or self.ramp_load <= 0:
            raise ValueError(f"{sub.kind} {sub.name} 的 Ramp R_load 必须为正。")
        levels = list(curves)
        for target, edge in enumerate(EDGES):
            key = ("dv/dt_f", "dv/dt_r")[target]
            ramp = sub.ramps.get(key, [None]*3)
            if ramp[0] is None:
                raise ValueError(f"{sub.kind} {sub.name} 需要 [Ramp] {key} 的 typ 数据。")
            waves = sub.waveforms.get(edge, [])
            if not waves:
                if ramp[CORNER[corner]] is None:
                    raise ValueError(f"{sub.kind} {sub.name} 需要所选 corner 的 [Ramp] {key}。")
                duration = ramp[CORNER[corner]][1]/.6
                self._check_step(duration, step_s, sub, edge)
                self.duration.append(duration)
                self.diagnostics[edge] = dict(source="Ramp", duration_s=duration,
                                              method="linear current weights; 20–80% dt / 0.6")
                continue
            columns = [(TABLES[i], curves[i]) for i in levels]
            try:
                time, weights, diagnostic, loads = solve_fixture_weights(
                    waves, corner, edge, parent.capacitance_pf(corner), columns, progress)
            except ValueError as error:
                raise ValueError(f"{sub.kind} {sub.name} {edge} 子模型 V-T：{error}") from error
            expected = LEVEL_WEIGHTS[[1-target, target]][:, levels]
            endpoint_error = float(abs(weights[[0, -1]]-expected).max())
            if endpoint_error > .005:
                raise ValueError(f"{sub.name} {edge} 子模型 V-T 的起止系数误差超过 0.005，无法连续切换。")
            # Affine closure is applied per current column. It preserves
            # relative overshoot/dips and does not enforce ku+kd=1.
            change = (weights-weights[0])/(weights[-1]-weights[0])
            normalized = expected[0]+change*(expected[1]-expected[0])
            if normalized.min() < -.25 or normalized.max() > 2.:
                raise ValueError(f"{sub.name} {edge} 子模型 V-T 端点修正后越出系数范围 [-0.25, 2]。")
            steepest = float(np.max(abs(np.diff(change, axis=0))/np.diff(time)[:, None]))
            self._check_step(1/steepest, step_s, sub, edge)
            progress_columns = np.zeros((len(time), 2))
            progress_columns[:, levels] = change
            if len(levels) == 1:
                progress_columns[:, 1-levels[0]] = change[:, 0]
            self.profiles[target] = time, progress_columns
            self.duration.append(float(time[-1]))
            self.diagnostics[edge] = dict(diagnostic, source="V-T", duration_s=float(time[-1]),
                first_sample_s=float(time[0]), fixtures=[dict(r_ohm=r, bias_v=v) for r, v in loads],
                endpoint_coefficient_error=endpoint_error,
                closure_adjustment_max=float(abs(normalized-weights).max()),
                capacitance_basis="parent C_comp; isolated submodel fixture with fixed references")

    @staticmethod
    def _check_step(duration, step_s, sub, edge):
        if duration < 4*step_s*(1-1e-12):
            raise ValueError(f"{sub.kind} {sub.name} {edge} 切换过快，请减小基础时间步。")

    def at(self, time, origin, target, started):
        """Move from the accepted current weights to the new logic endpoint."""
        delta = LEVEL_WEIGHTS[target]-origin
        age = np.maximum(np.asarray(time)-started, 0.)
        if target not in self.profiles:
            progress = np.minimum(age[..., None]/self.duration[target], abs(delta))
            return origin+np.sign(delta)*progress
        times, fractions = self.profiles[target]
        progress = np.stack([np.interp(age, times, fractions[:, i], left=0., right=1.)
                             for i in range(2)], axis=-1)
        return origin+delta*progress

    def metadata(self):
        return dict(edge_timing=self.diagnostics, ramp_load_ohm=self.ramp_load,
                    transition_policy="independent weights; interruption resumes from accepted weights")
