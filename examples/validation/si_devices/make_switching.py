"""Synthetic, independently integrated driver V-T fixtures for solver validation.

Run: python -m examples.validation.si_devices.make_switching
Known ku is a smooth logistic edge, kd=1-ku, Rpu=20/Rpd=30 ohms,
C_comp=1 pF and VDD=1.8 V. These are NOT K230 data.
"""

from pathlib import Path

import numpy as np
from scipy.integrate import solve_ivp
from scipy.special import expit


def known_weight(time, edge):
    rising = expit((np.asarray(time)-.6e-9)/.055e-9)
    return rising if edge == "rising" else 1-rising


def analytical_wave(time, edge, resistance, bias, extra_pf=0.):
    def equation(t, voltage):
        k = known_weight(t, edge)
        # Independent explicit conductances; no production I-V/interpolation code.
        v = voltage[0]
        return [-(k*(v-1.8)/20+(1-k)*v/30+(v-bias)/resistance)/((1+extra_pf)*1e-12)]
    k0 = known_weight(time[0], edge)
    v0 = (k0*1.8/20+bias/resistance)/(k0/20+(1-k0)/30+1/resistance)
    return solve_ivp(equation, (time[0], time[-1]), [v0], method="DOP853", t_eval=time,
                     rtol=2e-11, atol=1e-13, max_step=2e-12).y[0]


def make(path=None):
    folder = Path(__file__).parent
    text = (folder/"synthetic-cmos.ibs").read_text(encoding="utf8")
    blocks = []
    time = np.linspace(0., 2e-9, 1001)
    for edge in ("rising", "falling"):
        for bias in (0., 1.8):
            voltage = analytical_wave(time, edge, 50., bias)
            blocks.append(f"[{edge.title()} Waveform]\nR_fixture=50\nV_fixture={bias}\n")
            # Only typ has characterized V-T data. Other corners must not silently use it.
            blocks.extend(f"{t:.12g} {v:.12g} NA NA\n" for t, v in zip(time, voltage))
    text = text.replace("[Model] SYN_RX", "".join(blocks)+"[Model] SYN_RX")
    text = text.replace("synthetic-cmos.ibs", "synthetic-switching.ibs")
    text = text.replace("[Model] SYN_TX",
                        "[Model Selector] SYNTHETIC_TX\nSYN_TX Known logistic switch\n[Model] SYN_TX")
    destination = Path(path) if path else folder/"synthetic-switching.ibs"
    destination.write_text(text, encoding="utf8")
    return destination


if __name__ == "__main__":
    print(make())
