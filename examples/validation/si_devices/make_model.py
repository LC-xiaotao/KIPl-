"""Generate an analytical four-port test fixture, NOT a measured via/connector.

Run from the repository: python -m examples.validation.si_devices.make_model
Ports: P near, N near, P far, N far; 50 ohm; DC to 20 GHz. Each mode contains
series R/L then shunt C. Even: 0.4 ohm, 0.9 nH, 0.15 pF; odd: 0.4 ohm,
0.7 nH, 0.25 pF. There is no PCB trace length in the fixture: use insertion
(identical start/end), not interval replacement. It is intended to exercise
frequency-domain loading, coupling and multiple reflections only.
"""

from pathlib import Path

import numpy as np

from kipi.core.model.touchstone import write


def make_model(destination=None):
    f = np.linspace(0., 20e9, 401)
    modes = []
    for inductance, capacitance in ((.9e-9, .15e-12), (.7e-9, .25e-12)):
        z, y = .4 + 2j*np.pi*f*inductance, 2j*np.pi*f*capacitance
        a, b, c, d = 1 + z*y, z, y, 1.
        denominator = a + b/50 + c*50 + d
        modes.append(((a + b/50 - c*50 - d) / denominator, 2/denominator,
                      (-a + b/50 - c*50 + d) / denominator))
    transform = np.array([[1, 1], [1, -1]]) / np.sqrt(2)
    s = np.zeros((len(f), 4, 4), complex)
    for index, (rows, cols) in enumerate(((slice(0, 2), slice(0, 2)),
                                         (slice(2, 4), slice(0, 2)),
                                         (slice(2, 4), slice(2, 4)))):
        modal = np.zeros((len(f), 2, 2), complex)
        modal[:, 0, 0], modal[:, 1, 1] = modes[0][index], modes[1][index]
        s[:, rows, cols] = transform @ modal @ transform.T
    s[:, :2, 2:] = s[:, 2:, :2].transpose(0, 2, 1)
    destination = Path(destination) if destination else Path(__file__).with_name("synthetic-rlc.s4p")
    write(destination, f, s, 50., ("P near", "N near", "P far", "N far"))
    data = destination.read_text(encoding="ascii")
    destination.write_text("! SYNTHETIC analytical RLC fixture, NOT measured or vendor device data.\n"
                           "! Series R/L then shunt C, even: 0.4 ohm / 0.9 nH / 0.15 pF; "
                           "odd: 0.4 ohm / 0.7 nH / 0.25 pF.\n"
                           "! No PCB trace length; use insertion, equal start/end positions.\n"
                           + data, encoding="ascii")
    return destination


if __name__ == "__main__":
    print(make_model())
