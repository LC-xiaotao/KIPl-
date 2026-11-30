"""Submodel V-T extraction and event integration against independent RC fixtures."""

from dataclasses import replace

import numpy as np
import pytest
from scipy.integrate import solve_ivp

from examples.validation.si_devices.make_submodel_vt import known_weights, make_rx, make_tx
from examples.validation.si_devices.make_switching import known_weight
from kipi.si.ibis import read_ibis
from kipi.si.ibis_fallback import TransmitterSubmodels
from kipi.si.ibis_submodels import ReceiverSubmodels
from kipi.si.ibis_switching import recover_switching
from kipi.si.nonlinear_pcb import NonlinearSettings, simulate_nonlinear
from tests.accuracy.test_si_nonlinear_pcb import pair


@pytest.fixture(scope="module")
def fixtures(tmp_path_factory):
    path = tmp_path_factory.mktemp("submodel-vt")
    return make_tx(path/"fixture-tx.ibs"), make_rx(path/"fixture-rx.ibs")


def test_single_and_double_branch_extraction_preserves_delays_and_independent_weights(fixtures):
    tx = TransmitterSubmodels(read_ibis(fixtures[0]).models["SYN_TX"], "typ", 1e-12, "parent_only")
    rx = ReceiverSubmodels(read_ibis(fixtures[1]).models["SYN_KEEPER"], "typ", 1e-12)
    keeper = rx.holds[0]
    for branch, columns, capacitance in ((tx.branches[0], [1], 1.), (tx.branches[1], [0], 1.),
                                          (keeper, [0, 1], 3.)):
        for target, edge in enumerate(("falling", "rising")):
            time, _ = branch.timing.profiles[target]
            expected = known_weights(time, edge)
            recovered = branch.timing.at(time, expected[0], target, 0.)
            np.testing.assert_allclose(recovered[:, columns], expected[:, columns], atol=1.2e-3)
            assert branch.timing.diagnostics[edge]["source"] == "V-T"
            assert branch.timing.diagnostics[edge]["capacitance_pf"] == capacitance
    assert abs(keeper.timing.at(140e-12, np.array([1., 0.]), 1, 0.).sum()-1.) > .2


def test_missing_direction_uses_ramp_but_present_bad_fixtures_are_reported(fixtures):
    parent = read_ibis(fixtures[1]).models["SYN_KEEPER_ONLY"]
    keeper = parent.submodels["Keeper"]
    one_edge = replace(keeper, waveforms={"rising": keeper.waveforms["rising"]})
    runtime = ReceiverSubmodels(replace(parent, submodels={"Keeper": one_edge}), "typ", 1e-12)
    headings = runtime.holds[0].timing.diagnostics
    assert headings["rising"]["source"] == "V-T" and headings["falling"]["source"] == "Ramp"
    with pytest.raises(ValueError, match="子模型 V-T.*NA"):
        ReceiverSubmodels(parent, "min", 1e-12)
    repeated = replace(keeper, waveforms={"rising": [keeper.waveforms["rising"][0]]*2})
    with pytest.raises(ValueError, match="子模型 V-T.*欠定"):
        ReceiverSubmodels(replace(parent, submodels={"Keeper": repeated}), "typ", 1e-12)


def test_timed_release_is_continuous_after_interrupted_vt(fixtures):
    rx = ReceiverSubmodels(read_ibis(fixtures[1]).models["SYN_LATCH_ONLY"], "typ", 1e-12)
    rx.accept(1e-9, np.array([.5, .5]), np.array([.35, .5]))
    latch = rx.holds[0]
    start = 1.19e-9
    before = latch.weights_at(start)
    assert .1 < before[0, 0] < .9
    rx.accept(start, np.array([.35, .5]), np.array([.9, .5]))
    np.testing.assert_array_equal(latch.weights_at(start), before)
    np.testing.assert_allclose(latch.weights_at(start+130e-12)[0, 0],
                               before[0, 0]*known_weights(130e-12, "rising")[0], atol=.001)
    assert all(e["action"] == "threshold" for e in rx.events)


def composite_reference(time, edge, resistance, bias):
    """Parent plus independent V-T shaped branch, in the original fixture load."""
    rising = edge == "rising"
    column, rail, conductance, threshold = (1, 1.8, .004, .95) if rising else (0, 0., .005, .85)

    def rate(t, voltage, boost):
        k = known_weight(t, edge)
        current = k*(voltage-1.8)/20+(1-k)*voltage/30+(voltage-bias)/resistance
        return -(current+boost*(voltage-rail)*conductance)/1e-12

    def crossing(t, y):
        return y[0]-threshold

    crossing.terminal, crossing.direction = True, 1 if rising else -1
    k0 = known_weight(0., edge)
    v0 = (k0*1.8/20+bias/resistance)/(k0/20+(1-k0)/30+1/resistance)
    opts = dict(method="DOP853", rtol=2e-11, atol=1e-13, max_step=2e-12, dense_output=True)
    before = solve_ivp(lambda t, v: [rate(t, v[0], known_weights(t, edge)[column])],
                       (0., time[-1]), [v0], events=crossing, **opts)
    fired = before.t_events[0][0]
    opposite = "falling" if rising else "rising"
    weight_at_event = known_weights(fired, edge)[column]
    after = solve_ivp(lambda t, v: [rate(t, v[0], weight_at_event*known_weights(t-fired, opposite)[column])],
                      (fired, time[-1]), before.y[:, -1], **opts)
    values = np.empty_like(time)
    left = time <= fired
    values[left], values[~left] = before.sol(time[left])[0], after.sol(time[~left])[0]
    return values


def test_composite_fixture_removes_submodel_vt_current(fixtures):
    parent = read_ibis(fixtures[0]).models["SYN_TX"]
    tx = TransmitterSubmodels(parent, "typ", 1e-12, "includes_fall_back")
    for edge in ("rising", "falling"):
        waves = []
        for wave in parent.waveforms[edge]:
            v = composite_reference(wave.time_s, edge, *wave.load("typ"))
            waves.append(replace(wave, voltages=(tuple(v), *wave.voltages[1:])))
        replaced = replace(tx.parent, waveforms={edge: waves})
        result = recover_switching(replaced, "typ", edge, fixture_current=tx.fixture_current)
        ideal = known_weight(result.time_s, edge)
        np.testing.assert_allclose(result.weights, np.column_stack((ideal, 1-ideal)), atol=.002)


def test_board_transient_uses_tx_and_rx_vt_and_checks_event_grid(fixtures):
    cfg = NonlinearSettings(str(fixtures[0]), "SYN_TX", stop_ns=2.6, step_ps=1., cell_ps=3.,
                            rx_path=str(fixtures[1]), rx_model="SYN_KEEPER",
                            differential_ohm=0., fall_back_fixture_mode="parent_only")
    result = simulate_nonlinear(pair(), cfg)
    meta = result["metadata"]
    assert meta["tx_submodel_refinement"]["passed"] and meta["submodel_refinement"]["passed"]
    assert set(e["action"] for e in meta["transmitter_submodels"]["events"]) == {"threshold", "command"}
    assert set(e["action"] for e in meta["receiver_submodels"]["events"]) == {"threshold", "off_delay"}
    assert np.max(np.abs(result["tx_submodel_a"][result["time_ns"] < .045])) < 2e-6
    assert np.max(np.abs(result["tx_submodel_a"])) > .004
    assert np.max(np.abs(result["rx_submodel_a"])) > .001
