"""Latch initialization, timer precedence and a physical RC reference."""

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from scipy.integrate import solve_ivp
from scipy.special import expit

from kipi.core.progress import NULL
from kipi.si.ibis import read_ibis
from kipi.si.ibis_submodels import ReceiverSubmodels
from kipi.si.nonlinear_pcb import NonlinearSettings, _integrate, simulate_nonlinear
from tests.accuracy.test_si_nonlinear_pcb import FIXTURE, linear_driver, pair

KEEPER = Path(__file__).parents[2]/"examples/validation/si_devices/synthetic-bus-hold.ibs"


def test_bus_hold_initialization_and_timed_threshold_override():
    file = read_ibis(KEEPER)
    rx = ReceiverSubmodels(file.models["SYN_KEEPER"], "min", 1e-12)
    keeper, latch = rx.holds
    assert rx.inactive_fall_back == ["Drive_boost"]
    assert len(rx.fallbacks) == 3 and latch.delay == pytest.approx(.4e-9)

    def dc_voltage():
        # P has two viable DC states; its low trial is below midpoint.
        # N has only the high solution above its threshold.
        return np.where(keeper.target, [.9, .92], [.30, .62])

    rx.initialize(dc_voltage)
    assert rx.initial_hold_states == {"Keeper": [0, 1], "Timed_PD": [1, 1]}
    np.testing.assert_array_equal(latch.weights_at(0.)[:, 1], [1., 1.])
    events = []
    latch.accept(1e-9, [.5, .5], [.3, .3], events)
    before = latch.weights_at(1.05e-9)
    latch.accept(1.05e-9, [.3, .3], [.9, .35], events)
    np.testing.assert_allclose(latch.weights_at(1.05e-9), before, atol=1e-12)
    latch.accept(1.401e-9, [.9, .35], [.9, .35], events)
    assert [(e["leg"], e["action"], e["state"]) for e in events] == [
        (0, "threshold", 0), (1, "threshold", 0), (0, "threshold", 1), (1, "off_delay", 1)]
    np.testing.assert_array_equal(latch.weights_at(2e-9)[:, 1], [1., 1.])


def test_fall_back_is_inactive_in_receiver_and_timed_two_sided_is_rejected():
    file = read_ibis(KEEPER)
    runtime = ReceiverSubmodels(file.models["SYN_FALLBACK_RX"], "typ", 1e-12)
    assert not runtime.enabled and not runtime.dynamic
    np.testing.assert_array_equal(runtime.evaluate(np.array([.2, .9]), runtime.controls_at(0.))[0], [0., 0.])
    model = file.models["SYN_KEEPER_ONLY"]
    keeper = file.submodels["Keeper"]
    invalid = replace(keeper, spec={**keeper.spec, "off delay": (1e-9, None, None)})
    with pytest.raises(ValueError, match="单侧"):
        ReceiverSubmodels(replace(model, submodels={"Keeper": invalid}), "typ", 1e-12)


def test_bus_hold_against_independent_rc_integration():
    channel = replace(pair(), lc=[(np.eye(2)*1e-15, np.eye(2)*1e-18)])
    model, up, down = linear_driver()
    rx = replace(read_ibis(KEEPER).models["SYN_KEEPER_ONLY"], voltage=(1.8, 1.8, 1.8))
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=2., step_ps=.5,
                             rho_uohm_cm=0., differential_ohm=0., load_ohm=300., bias_v=.9)
    actual = _integrate(channel, model, cfg, up, down, NULL, receiver=rx)
    time = actual["time_ns"]*1e-9
    events = actual["receiver_submodels"]["events"]
    assert len(events) == 2
    assert actual["receiver_submodels"]["initial_bus_hold_state_p_n"] == {"Keeper": [0, 1]}
    initial_v, reference_v, reference_i = [], [], []
    for leg, event in enumerate(events):
        # Independent circuit: 20 Ω source, 300 Ω bias, 4 pF, and keeper
        # branches of 250 Ω to 1.8 V and 1/0.003 Ω to ground.
        assert event["leg"] == leg
        initially_high = float(leg)

        def source(t, leg=leg):
            transition = expit((t-1e-9)/50e-12)
            return 1.8*(1-transition if leg else transition)

        def keeper_i(v, alpha):
            return alpha*(v-1.8)*.004+(1-alpha)*v*.003

        def dv(t, v, alpha, source=source):
            return ((source(t)-v)/20+(.9-v)/300-keeper_i(v, alpha))/4e-12

        initial = (source(0.)/20+.9/300+initially_high*1.8*.004) / (
            1/20+1/300+initially_high*.004+(1-initially_high)*.003)
        initial_v.append(initial)

        def crossing(t, y, threshold=.36 if leg else .74):
            return y[0]-threshold

        crossing.terminal, crossing.direction = True, -1 if leg else 1
        before = solve_ivp(lambda t, y, dv=dv, level=initially_high: [dv(t, y[0], level)],
                           (0., time[-1]), [initial], events=crossing, dense_output=True,
                           rtol=1e-10, atol=1e-12, max_step=3e-12)
        start = before.t_events[0][0]
        assert abs(event["time_ns"]*1e-9-start) <= .52e-12

        def fraction(t, start=start, old=initially_high, width=(150e-12 if leg else 100e-12)):
            return old+(1-2*old)*np.clip((t-start)/width, 0., 1.)

        after = solve_ivp(lambda t, y, dv=dv, fraction=fraction: [dv(t, y[0], fraction(t))],
                          (start, time[-1]), before.y[:, -1], dense_output=True,
                          rtol=1e-10, atol=1e-12, max_step=3e-12)
        values = np.where(time <= start, before.sol(time)[0], after.sol(time)[0])
        reference_v.append(values)
        reference_i.append(keeper_i(values, fraction(time)))
    np.testing.assert_allclose(actual["rx_die_v"][0], initial_v, atol=1e-8)
    np.testing.assert_allclose(actual["rx_die_v"], np.array(reference_v).T, atol=.001)
    np.testing.assert_allclose(actual["rx_submodel_a"], np.array(reference_i).T, atol=5e-5)
    assert actual["diagnostics"]["dc_kcl_max_a"] < 1e-10


def test_full_simulation_records_both_keepers_and_timer():
    cfg = NonlinearSettings(str(FIXTURE), "SYN_TX", stop_ns=2.4, step_ps=1., cell_ps=3.,
                            rx_path=str(KEEPER), rx_model="SYN_KEEPER", differential_ohm=100.)
    result = simulate_nonlinear(pair(), cfg)
    info = result["metadata"]["receiver_submodels"]
    assert info["kinds"] == ["Bus_hold"]
    assert info["inactive_fall_back"] == ["Drive_boost"]
    assert {e["action"] for e in info["events"]} == {"threshold", "off_delay"}
    assert result["metadata"]["submodel_refinement"]["passed"]
    assert result["metadata"]["fine_grid"]["dc_kcl_max_a"] < 1e-10
