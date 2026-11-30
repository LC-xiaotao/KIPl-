"""Independent RC reference for TX boost and fixture-current subtraction."""

from dataclasses import replace

import numpy as np
import pytest
from scipy.integrate import solve_ivp

from examples.validation.si_devices.make_fall_back import make
from examples.validation.si_devices.make_switching import known_weight
from kipi.core.progress import NULL
from kipi.si.ibis import read_ibis
from kipi.si.ibis_fallback import TransmitterSubmodels
from kipi.si.ibis_switching import recover_switching
from kipi.si.nonlinear_pcb import NonlinearSettings, _integrate, simulate_nonlinear
from tests.accuracy.test_si_nonlinear_pcb import pair


def reference(time, edge, resistance, bias, capacitance):
    """Independent physical resistor/capacitor model with continuous-time event."""
    rising = edge == "rising"
    transition, release = (80e-12, 100e-12) if rising else (100e-12, 80e-12)
    threshold, supply, ohm = (.95, 1.8, 250.) if rising else (.85, 0., 200.)

    def rate(t, voltage, boost):
        k = known_weight(t, edge)
        current = k*(voltage-1.8)/20+(1-k)*voltage/30+(voltage-bias)/resistance
        return -(current+boost*(voltage-supply)/ohm)/capacitance

    k = known_weight(0., edge)
    initial = (k*1.8/20+bias/resistance)/(k/20+(1-k)/30+1/resistance)
    on = initial <= threshold if rising else initial >= threshold

    def activation(t):
        return min(1., t/transition) if on else 0.

    def crossing(t, voltage):
        return voltage[0]-threshold

    crossing.terminal, crossing.direction = True, 1 if rising else -1
    opts = dict(method="DOP853", rtol=2e-11, atol=1e-13, max_step=2e-12, dense_output=True)
    before = solve_ivp(lambda t, v: [rate(t, v[0], activation(t))], (0., time[-1]), [initial],
                       events=crossing if on else None, **opts)
    if not on or not len(before.t_events[0]):
        voltage = before.sol(time)[0]
        return voltage, np.array([activation(t) for t in time])*(voltage-supply)/ohm, None
    fired = before.t_events[0][0]
    started_weight = activation(fired)

    def remaining(t):
        return max(0., started_weight-(t-fired)/release)

    after = solve_ivp(lambda t, v: [rate(t, v[0], remaining(t))], (fired, time[-1]), before.y[:, -1], **opts)
    left = time <= fired
    voltage = np.empty_like(time)
    voltage[left], voltage[~left] = before.sol(time[left])[0], after.sol(time[~left])[0]
    currents = np.array([activation(t) if t <= fired else remaining(t) for t in time])*(voltage-supply)/ohm
    return voltage, currents, fired


def test_transmitter_boost_matches_independent_continuous_rc_events(tmp_path):
    path = make(tmp_path/"fallback.ibs")
    model = read_ibis(path).models["SYN_TX"]
    cfg = NonlinearSettings(str(path), model.name, stop_ns=2., step_ps=.5,
                            load_ohm=55., bias_v=.9, differential_ohm=0., rho_uohm_cm=0.,
                            fall_back_fixture_mode="parent_only")
    channel = replace(pair(), lc=[(np.eye(2)*1e-15, np.eye(2)*1e-18)])
    parent = TransmitterSubmodels(model, "typ", 1e-12, "parent_only").parent
    edges = [recover_switching(parent, "typ", name) for name in ("rising", "falling")]
    actual = _integrate(channel, model, cfg, *edges, NULL)
    time = actual["time_ns"]*1e-9
    assert actual["diagnostics"]["dc_kcl_max_a"] < 1e-10
    np.testing.assert_array_equal(actual["tx_submodel_a"][[0, -1]], 0.)
    events = actual["transmitter_submodels"]["events"]
    assert len(events) == 4
    for leg, edge in enumerate(("rising", "falling")):
        voltage, current, fired = reference(time, edge, 55., .9, 4e-12)
        np.testing.assert_allclose(actual["traces"][:, leg], voltage, atol=5e-4)
        np.testing.assert_allclose(actual["tx_submodel_a"][:, leg], current, atol=2e-5)
        release, = [e for e in events if e["leg"] == leg and e["action"] == "threshold"]
        assert abs(release["time_ns"]*1e-9-fired) < .65e-12


def test_fixture_current_subtraction_recovers_independent_parent_weights(tmp_path):
    model = read_ibis(make(tmp_path/"fallback.ibs")).models["SYN_TX"]
    tx = TransmitterSubmodels(model, "typ", 1e-12, "includes_fall_back")
    for edge in ("rising", "falling"):
        waves = []
        for wave in model.waveforms[edge]:
            r, bias = wave.load("typ")
            v, _, _ = reference(wave.time_s, edge, r, bias, 1e-12)
            waves.append(replace(wave, voltages=(tuple(v), *wave.voltages[1:])))
        parent = replace(tx.parent, waveforms={edge: waves})
        result = recover_switching(parent, "typ", edge, fixture_current=tx.fixture_current)
        raw = recover_switching(parent, "typ", edge)
        ideal = known_weight(result.time_s, edge)
        expected = np.column_stack((ideal, 1-ideal))
        assert result.diagnostics["auxiliary_current_subtracted"]
        np.testing.assert_allclose(result.weights, expected, atol=.001)
        assert np.max(abs(raw.weights-expected)) > .02


def test_drive_commands_release_repeat_and_mode_validation(tmp_path):
    path = make(tmp_path/"fallback.ibs")
    cfg = NonlinearSettings(str(path), "SYN_TX", stop_ns=2., step_ps=1., cell_ps=3.,
                            pattern="bits", bits="0101", rate_gbps=.8, warmup_bits=2)
    with pytest.raises(ValueError, match="V-T 夹具"):
        simulate_nonlinear(pair(), cfg)
    result = simulate_nonlinear(pair(), replace(cfg, fall_back_fixture_mode="parent_only", reverse=True))
    info = result["metadata"]["transmitter_submodels"]
    assert result["metadata"]["tx_submodel_refinement"]["passed"]
    assert {e["action"] for e in info["events"]} == {"threshold", "command"}
    assert {e["leg"] for e in info["events"]} == {0, 1}
    assert len([e for e in info["events"] if e["action"] == "threshold"]) > 2
    model = read_ibis(path).models["SYN_TX"]
    sub = model.submodels["KIPI_TEST_AUX_UP"]
    invalid = replace(sub, tables={**sub.tables, "pulldown": model.tables["pulldown"]})
    with pytest.raises(ValueError, match="恰有一组"):
        TransmitterSubmodels(replace(model, submodels={**model.submodels, sub.name: invalid}),
                             "typ", 1e-12, "parent_only")


def test_fall_back_skips_satisfied_threshold_and_latches_unreached_threshold(tmp_path):
    model = read_ibis(make(tmp_path/"fallback.ibs")).models["SYN_TX"]
    tx = TransmitterSubmodels(model, "typ", 1e-12, "parent_only")
    # Rising P starts beyond its threshold. Falling N starts above its
    # threshold, but this load never lets it cross during the record.
    tx.accept(0., np.array([1.0, 1.8]), (1, 0))
    tx.accept(1e-9, np.array([1.1, .9]))
    currents, _ = tx.evaluate(np.array([1.1, .9]), tx.controls_at(1e-9))
    np.testing.assert_allclose(currents, [0., .9/200.], atol=1e-12)
    assert [(e["leg"], e["action"]) for e in tx.events] == [(1, "command")]
    assert tx.metadata(1.)["branches"][1]["final_auxiliary_on_p_n"] == [False, True]
