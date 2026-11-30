"""Generate independent synthetic V-T fixtures for the auxiliary buffer tests."""

from pathlib import Path
import re
import sys

import numpy as np
from scipy.integrate import solve_ivp

from examples.validation.si_devices.make_fall_back import make


TX_BRANCHES = {"KIPI_TEST_AUX_UP": (None, 250.), "KIPI_TEST_AUX_DN": (200., None)}
RX_BRANCHES = {"Keeper": (1/.003, 250.), "Timed_PD": (1000., None)}


def known_weights(time, direction):
    """Analytic, intentionally non-complementary [pulldown, pullup] weights."""
    time_ps = np.asarray(time)*1e12
    delay = (56., 93.) if direction == "rising" else (96., 63.)
    width = (181., 147.) if direction == "rising" else (156., 201.)
    u = np.clip((time_ps[..., None]-delay)/width, 0., 1.)
    smooth = u*u*u*(10+u*(-15+6*u))
    rising = np.stack((1-smooth[..., 0], smooth[..., 1]), axis=-1)
    return rising if direction == "rising" else 1-rising


def fixture(time, direction, gpd, gpu, vdd, capacitance_f, resistance, bias):
    weights = known_weights(0., direction)
    v0 = (weights[1]*gpu*vdd+bias/resistance)/(weights[0]*gpd+weights[1]*gpu+1/resistance)

    def ode(t, y):
        kd, ku = known_weights(t, direction)
        v = y[0]
        return [-(kd*gpd*v+ku*gpu*(v-vdd)+(v-bias)/resistance)/capacitance_f]

    return solve_ivp(ode, (0., time[-1]), [v0], t_eval=time, method="DOP853",
                     max_step=2e-12, rtol=2e-11, atol=1e-13).y[0]


def append_waveforms(text, branches, vdd, capacitance_pf):
    time, resistance = np.linspace(0., 1.8e-9, 901), 150.
    for name, (pd, pu) in branches.items():
        model = re.search(rf"(?m)^\[Submodel\][ \t]+{re.escape(name)}[ \t]*$", text)
        if model is None:
            raise ValueError(f"Missing synthetic submodel {name}")
        end = re.search(r"(?m)^\[(?:Submodel|End)\]", text[model.end():])
        if end is None:
            raise ValueError(f"Missing boundary for {name}")
        insert = model.end()+end.start()
        rows = []
        biases = (.15*vdd, .85*vdd) if pu and pd else ((.25 if pu else .75)*vdd,)
        for direction in ("rising", "falling"):
            for bias in biases:
                voltage = fixture(time, direction, 1/pd if pd else 0., 1/pu if pu else 0.,
                                  vdd, capacitance_pf*1e-12, resistance, bias)
                rows.append(f"[{direction.title()} Waveform]\nR_fixture={resistance:g}\n"
                            f"V_fixture={bias:.12g}\n")
                rows.extend(f"{t:.12g} {v:.12g} NA NA\n" for t, v in zip(time, voltage))
        text = text[:insert]+"".join(rows)+text[insert:]
    return text


def make_tx(path):
    path = make(path)
    text = append_waveforms(path.read_text(encoding="utf8"), TX_BRANCHES, 1.8, 1.)
    path.write_text(text, encoding="utf8")
    return path


def make_rx(path):
    source = Path(__file__).with_name("synthetic-bus-hold.ibs")
    path = Path(path)
    text = source.read_text(encoding="utf8").replace("[File Name] synthetic-bus-hold.ibs",
                                                     "[File Name] "+path.name)
    path.write_text(append_waveforms(text, RX_BRANCHES, 1.1, 3.), encoding="utf8")
    return path


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("tx", "rx"):
        raise SystemExit("Usage: python -m examples.validation.si_devices.make_submodel_vt "
                         "{tx|rx} OUTPUT.ibs")
    print((make_tx if sys.argv[1] == "tx" else make_rx)(sys.argv[2]))
