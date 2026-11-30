"""Receiver submodels: parsing, polarity, event state and independent RC reference."""

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from scipy.integrate import solve_ivp
from scipy.special import expit

from kipi.core.progress import NULL
from kipi.si.ibis import read_ibis
from kipi.si.ibis_submodels import ReceiverSubmodels, compare_events
from kipi.si.ibis_switching import DieCurrents
from kipi.si.nonlinear_pcb import NonlinearSettings, _integrate, simulate_nonlinear
from tests.accuracy.test_si_nonlinear_pcb import FIXTURE, linear_driver, pair

RX = Path(__file__).parents[2]/"examples/validation/si_devices/synthetic-dynamic-clamp.ibs"


def test_submodel_scope_modes_references_and_na(tmp_path):
    file = read_ibis(RX)
    assert len(file.models) == 3 and len(file.submodels) == 1
    model = file.models["SYN_DYN_1V1"]
    assert model.submodel_refs == (("RX_PULSE", "non-driving"),)
    assert "gnd pulse table" not in model.keywords
    assert model.capacitance_pf("typ") == 3.
    runtime = ReceiverSubmodels(model, "min", 1e-12)
    assert len(runtime.fallbacks) == 2
    assert runtime.branches[0]["trigger"] == .45
    assert runtime.branches[0]["offsets"].max() == .3
    with pytest.raises(ValueError):
        DieCurrents(model, "typ")  # TX/standalone cannot silently discard added submodels
    for old, new, message in (("RX_PULSE Non-Driving", "MISSING All", "不存在"),
                              ("RX_PULSE Non-Driving", "RX_PULSE Driving", "冲突"),
                              ("Submodel_type Dynamic_clamp", "Submodel_type unknown", "未知")):
        path = tmp_path/"bad.ibs"
        path.write_text(RX.read_text().replace(old, new))
        with pytest.raises(ValueError, match=message):
            read_ibis(path)
    unsupported = replace(model.submodels["RX_PULSE"], kind="bus_hold")
    held = replace(model, submodels={"RX_PULSE": unsupported})
    with pytest.raises(ValueError, match="Bus_hold"):
        ReceiverSubmodels(held, "typ", 1e-12)
    ignored = replace(held, model_type="I/O", submodel_refs=(("RX_PULSE", "driving"),))
    assert ReceiverSubmodels(ignored, "typ", 1e-12).ignored == ["RX_PULSE"]


def test_trigger_direction_offsets_static_dc_and_retrigger():
    model = read_ibis(RX).models["SYN_DYN_1V1"]
    runtime = ReceiverSubmodels(model, "typ", 1e-12)
    # Calling the I-V evaluator, including failed Newton-like trials, has no side effects.
    runtime.evaluate(np.array([.9, .1]), runtime.controls_at(0.))
    assert runtime.events == []
    runtime.accept(1e-9, np.array([.6, .5]), np.array([.7, .4]))
    assert len(runtime.events) == 2
    i, slope = runtime.evaluate(np.array([.9, .1]), runtime.controls_at(1.15e-9))
    np.testing.assert_allclose(i, [.0025, -.0075], atol=1e-12)
    np.testing.assert_allclose(slope, [.05, .05], atol=1e-12)
    with pytest.raises(ValueError, match="再次触发"):
        runtime.accept(1.2e-9, np.array([.6, .5]), np.array([.7, .4]))
    runtime.accept(1.4e-9, np.array([.6, .5]), np.array([.7, .4]))
    assert len(runtime.events) == 4
    with pytest.raises(ValueError, match="4 个"):
        ReceiverSubmodels(model, "typ", 20e-12)
    static = replace(model.submodels["RX_PULSE"], pulses={})
    runtime = ReceiverSubmodels(replace(model, submodels={"RX_PULSE": static}), "typ", 1e-12)
    assert not runtime.dynamic
    np.testing.assert_allclose(runtime.evaluate(np.array([1.3, -.2]), runtime.controls_at(0.))[0],
                               [.005, -.005], atol=1e-12)


def test_grid_triggered_rc_response_against_independent_event_ode():
    # Negligible LC approximates a wire while still using the actual production
    # ladder. The independent reference uses only two physical capacitors.
    channel = replace(pair(), lc=[(np.eye(2)*1e-15, np.eye(2)*1e-18)])
    model, up, down = linear_driver()
    rx = read_ibis(RX).models["SYN_DYN_1V1"]
    # Reference has no parent clamps and a 1.8 V rail; the submodel inherits it.
    rx = replace(rx, voltage=(1.8, 1.8, 1.8), tables={})
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=2.5, step_ps=.5,
                             rho_uohm_cm=0., differential_ohm=0.)
    actual = _integrate(channel, model, cfg, up, down, NULL, receiver=rx)
    events, expected = [], []
    times = actual["time_ns"]*1e-9
    for leg, direction, trigger in ((0, 1, .65), (1, -1, .45)):
        source = lambda t, leg=leg: 1.8*(expit((t-1e-9)/50e-12) if leg == 0 else
                                        1-expit((t-1e-9)/50e-12))

        def event(t, y, trigger=trigger):
            return y[0]-trigger
        event.direction, event.terminal = direction, True

        def current(v, offset, leg=leg):
            return min(0., (v+.1)/20)+max(0., (v-1.9)/20) + (
                max(0., (v-1.9-offset)/20)-max(0., (v-1.9)/20) if leg == 0 else
                min(0., (v+.1-offset)/20)-min(0., (v+.1)/20))

        before = solve_ivp(lambda t, y, source=source: [(source(t)-y[0])/80e-12], (0., times[-1]),
                           [source(0.)], events=event, dense_output=True,
                           rtol=1e-10, atol=1e-12, max_step=2e-12)
        fired = before.t_events[0][0]
        events.append(fired*1e9)

        def ode(t, y, fired=fired, leg=leg, source=source, current=current):
            offset = np.interp(t-fired, np.array([0., 40., 100., 200., 280.])*1e-12,
                               [0., 0., -.35 if leg == 0 else .35, -.35 if leg == 0 else .35, 0.])
            return [((source(t)-y[0])/20-current(y[0], offset))/4e-12]

        after = solve_ivp(ode, (fired, times[-1]), before.y[:, -1], dense_output=True,
                          rtol=1e-10, atol=1e-12, max_step=2e-12)
        expected.append(np.where(times <= fired, before.sol(times)[0], after.sol(times)[0]))
    # The event is deliberately grid-quantized, at most one step after the crossing.
    for event in actual["receiver_submodels"]["events"]:
        assert abs(event["time_ns"]-events[event["leg"]]) <= .00051
    np.testing.assert_allclose(actual["rx_die_v"], np.asarray(expected).T, atol=.0015)
    assert abs(actual["rx_submodel_a"]).max() > .001
    assert actual["diagnostics"]["dc_kcl_max_a"] < 1e-10


def test_receiver_submodel_refinement_and_event_count_guard():
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=2.5, step_ps=1., cell_ps=2.,
        rx_path=str(RX), rx_model="SYN_DYN_1V1", differential_ohm=100.)
    result = simulate_nonlinear(pair(), cfg)
    meta = result["metadata"]
    assert meta["receiver_submodels"]["enabled"]
    assert meta["submodel_refinement"]["passed"]
    assert len(meta["receiver_submodels"]["events"]) >= 2
    a = dict(events=[dict(submodel="x", clamp="gnd clamp", leg=0, time_ns=1.)], event_grid_ps=1.)
    with pytest.raises(ValueError, match="次数"):
        compare_events(a, dict(events=[]))
    with pytest.raises(ValueError, match="时刻"):
        compare_events(a, dict(events=[dict(a["events"][0], time_ns=1.003)]))
