"""Explicit manual receiver loads; ODT is a scheduled conductance, not a DDR protocol.

Positive terminal currents enter the termination. The P/N cross-resistor Jacobian
is retained in the Newton system, including off-diagonal terms.
"""

from dataclasses import asdict, dataclass

import numpy as np


@dataclass(frozen=True)
class LegLoad:
    series_ohm: float = 0.
    load_pf: float = 3.
    load_ohm: float = 0.
    bias_v: float = .55

    def validate(self):
        if (not all(np.isfinite(list(asdict(self).values())))
                or min(self.series_ohm, self.load_pf, self.load_ohm) < 0):
            raise ValueError("N 路端接必须有限，R/C 必须非负。")


def leg_loads(cfg):
    p = LegLoad(cfg.series_ohm, cfg.load_pf, cfg.load_ohm, cfg.bias_v)
    return p, cfg.n_leg or p


def parse_events(text):
    """Comma-separated absolute ns:state entries; retain order for validation."""
    try:
        events = []
        for entry in text.replace("，", ",").split(","):
            if not entry.strip():
                continue
            when, state = entry.split(":")
            if state.strip() not in ("0", "1"):
                raise ValueError
            events.append((float(when), int(state)))
        return tuple(events)
    except (ValueError, TypeError) as error:
        raise ValueError("ODT 时序格式：1.0:1, 2.0:0；时间单位 ns，状态仅 0/1。") from error


@dataclass(frozen=True)
class DynamicODT:
    p_ohm: float = 60.
    n_ohm: float = 60.
    p_bias_v: float = .55
    n_bias_v: float = .55
    differential_ohm: float = 0.
    initial_on: bool = False
    transition_ps: float = 100.
    events: tuple = ((1., 1), (2., 0))

    def validate(self, step_ps=None, stop_ns=None):
        numbers = [self.p_ohm, self.n_ohm, self.p_bias_v, self.n_bias_v,
                   self.differential_ohm, self.transition_ps]
        if (not np.isfinite(numbers).all() or min(self.p_ohm, self.n_ohm, self.differential_ohm) < 0
                or self.transition_ps <= 0 or self.initial_on not in (False, True)):
            raise ValueError("ODT 参数必须有限；电阻非负，转换时间必须为正。")
        if not any((self.p_ohm, self.n_ohm, self.differential_ohm)):
            raise ValueError("ODT 至少需要一个非零端接电阻；0 表示开路。")
        if len(self.events) > 512:
            raise ValueError("ODT 最多允许 512 个切换事件。")
        end, previous = -np.inf, int(self.initial_on)
        for event in self.events:
            if len(event) != 2:
                raise ValueError("ODT 事件需要时间与 0/1 状态。")
            when, state = event
            if (not np.isfinite(when) or when < 0 or when < end or state not in (0, 1)
                    or state == previous):
                raise ValueError("ODT 事件须按时间递增、状态交替且转换不重叠。")
            end, previous = when+self.transition_ps*.001, state
        if self.events and step_ps is not None and self.transition_ps < 4*step_ps:
            raise ValueError("ODT 转换时间至少覆盖 4 个基础时间步；请减小时间步。")
        if stop_ns is not None and end > stop_ns:
            raise ValueError("ODT 最后一次转换超出仿真记录；请修改时序或延长记录。")

    def fractions(self, time_ns):
        time_ns = np.asarray(time_ns)
        value = np.full(time_ns.shape, float(self.initial_on))
        previous = int(self.initial_on)
        for when, target in self.events:
            u = np.clip((time_ns-when)/(self.transition_ps*.001), 0., 1.)
            value += (target-previous)*u*u*(3-2*u)
            previous = target
        return value

    def admittance(self):
        gp, gn, gd = (1/r if r else 0. for r in (self.p_ohm, self.n_ohm, self.differential_ohm))
        return np.array([[gp+gd, -gd], [-gd, gn+gd]]), np.array([gp*self.p_bias_v, gn*self.n_bias_v])

    def currents(self, voltage, fraction):
        g, source = self.admittance()
        return fraction*(g@voltage-source), fraction*g

    def metadata(self):
        return dict(enabled=True, settings=asdict(self), location="receiver die, inside optional package",
                    kind="manual Thevenin and P/N bridge conductances with cubic smoothstep switching",
                    timing="absolute ns from t=0, including pattern warmup; one-shot schedule",
                    relationship="additional to static PCB loads and IBIS Terminator R/C",
                    caveat="assumed ODT; not firmware-decoded; no IBIS submodel or supply-current model")
