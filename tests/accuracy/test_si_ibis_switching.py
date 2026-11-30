"""Independent driver ODE, switching recovery, corner precedence and failure handling."""

from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from kipi.core.progress import Canceled, ProgressReporter
from kipi.si.ibis import read_ibis, ibis_terminals
from kipi.si.ibis_switching import DieCurrents, recover_switching, replay_load, validate_driver
from examples.validation.si_devices.make_switching import analytical_wave, known_weight

FIXTURE = Path(__file__).parents[2]/"examples/validation/si_devices/synthetic-switching.ibs"


def test_capacitance_corner_override_split_caps_selectors_and_pins(tmp_path):
    text = FIXTURE.read_text()
    corner = "[C Comp Corner]\nC_comp 2p 3p 1p\nC_comp_pullup 50p 60p 70p\n"
    p = tmp_path/"corner.ibs"
    p.write_text(text.replace("[Pullup]", corner+"[Pullup]", 1))
    file = read_ibis(p)
    model = file.models["SYN_TX"]
    assert [model.capacitance_pf(c) for c in ("typ", "min", "max")] == pytest.approx([2., 3., 1.])
    assert "Corner" in model.capacitance_origin
    assert file.components["SYNTHETIC_ONLY"]["pins"]["1"]["model"] == "SYN_TX"
    assert file.selectors["SYNTHETIC_TX"] == {"SYN_TX": "Known logistic switch"}
    p.write_text(p.read_text().replace("C_comp 2p 3p 1p\n", ""))
    assert read_ibis(p).models["SYN_TX"].capacitance_pf("typ") == pytest.approx(50.)
    terms, _, metadata = ibis_terminals(p, "SYN_TX", "missing.ibs", "", "typ", receiver_pf=2.5)
    assert terms.load_pf == 2.5 and "manual" in metadata["rx"]["kind"]


@pytest.mark.parametrize("edge", ["rising", "falling"])
def test_switching_and_new_load_against_independent_ode(edge):
    model = read_ibis(FIXTURE).models["SYN_TX"]
    switching = recover_switching(model, "typ", edge)
    expected = known_weight(switching.time_s, edge)
    np.testing.assert_allclose(switching.weights[:, 0], expected, atol=5e-5)
    np.testing.assert_allclose(switching.weights[:, 1], 1-expected, atol=5e-5)
    voltage = replay_load(model, "typ", switching, 83., .65, 2.2)
    independent = analytical_wave(switching.time_s, edge, 83., .65, 2.2)
    np.testing.assert_allclose(voltage, independent, atol=3e-5)
    assert switching.diagnostics["clipped"] is False
    # Numerical tolerance tightening must not change the reported waveform materially.
    refined = replay_load(model, "typ", switching, 83., .65, 2.2, rtol=2e-9)
    np.testing.assert_allclose(voltage, refined, atol=2e-6)


def test_replay_clamps_are_nonlinear_and_do_not_extrapolate():
    model = read_ibis(FIXTURE).models["SYN_TX"]
    switching = recover_switching(model, "typ", "rising")
    # A negative external bias forward-biases the ground clamp at the start.
    clamped = replay_load(model, "typ", switching, 20., -1.)
    no_clamps = replace(model, tables={k: v for k, v in model.tables.items() if "clamp" not in k})
    unclamped = replay_load(no_clamps, "typ", switching, 20., -1.)
    assert clamped[0] > unclamped[0]+.2
    with pytest.raises(ValueError, match="范围"):
        DieCurrents(model, "typ").total(-100., (0., 1.))


def test_unsupported_fixtures_missing_corners_and_cancellation():
    model = read_ibis(FIXTURE).models["SYN_TX"]
    missing = replace(model, waveforms={"rising": model.waveforms["rising"][:1]})
    with pytest.raises(ValueError, match="两组"):
        recover_switching(missing, "typ", "rising")
    with pytest.raises(ValueError, match="NA"):
        recover_switching(model, "min", "rising")
    identical = replace(model, waveforms={"rising": [model.waveforms["rising"][0]]*2})
    with pytest.raises(ValueError, match="病态"):
        recover_switching(identical, "typ", "rising")
    altered = deepcopy(model)
    altered.waveforms["rising"][0].fixture["l fixture"] = 1e-9
    with pytest.raises(ValueError, match="纯电阻"):
        recover_switching(altered, "typ", "rising")
    progress = ProgressReporter()
    progress.cancel()
    with pytest.raises(Canceled):
        validate_driver(model, "typ", 50., 0., progress=progress)
