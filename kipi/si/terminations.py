"""Linear Thevenin sources and passive R/C loads on a four-port channel.

Voltage waves are used internally (a+b=V, (a-b)/Zref=I into the channel).
Solving their boundary equations avoids inverting I+S, which is singular for
ideal through connections at DC. Output is voltage transfer, not S parameters.
"""

from dataclasses import asdict, dataclass

import numpy as np

from kipi.core.progress import NULL


@dataclass(frozen=True)
class Terminations:
    source_ohm: float = 25.
    source_pf: float = 0.
    load_ohm: float = 0.       # zero = open, capacitance/differential resistor remain
    load_pf: float = 3.
    differential_ohm: float = 100.  # zero = no resistor between the two RX ports
    series_ohm: float = 0.  # external series resistor AFTER the source's shunt C_comp

    def validate(self):
        if (not all(np.isfinite(v) and v >= 0 for v in asdict(self).values())
                or self.source_ohm <= 0):
            raise ValueError("源阻抗必须为有限正数；端接电阻、电容须为有限非负值，0 Ω 负载表示开路。")


def loaded_transfer(frequencies, s, reference, terminals, progress=NULL):
    """Map open-circuit source voltages at the P/N TX ports to all four pin voltages.

The far-end two columns are zero: there are no independent far-end generators.
Symmetric P/N settings are intentional; mutual propagation still uses all S terms.
"""
    terminals.validate()
    f, s = np.asarray(frequencies, float), np.asarray(s, complex)
    if (f.ndim != 1 or not len(f) or np.any(~np.isfinite(f)) or np.any(f < 0)
            or s.shape != (len(f), 4, 4) or np.any(~np.isfinite(s))
            or not np.isfinite(reference) or reference <= 0):
        raise ValueError("端接求解需要有限的四端口数据、频率与正参考阻抗。")
    if np.linalg.svd(s, compute_uv=False).max() > 1+2e-6:
        raise ValueError("端接前的通道未通过无源检查。")
    out = np.zeros_like(s)
    eye = np.eye(4)
    for start in range(0, len(f), 256):
        progress.check_cancel()
        sample = s[start:start+256]
        jw = 2j*np.pi*f[start:start+256]
        y = np.zeros_like(sample)
        source_y = 1/terminals.source_ohm+jw*terminals.source_pf*1e-12
        divider = 1+terminals.series_ohm*source_y
        rhs = np.zeros_like(sample)
        for port in (0, 1):
            y[:, port, port] = source_y/divider
            rhs[:, port, port] = reference/terminals.source_ohm/divider
        for port in (2, 3):
            y[:, port, port] = (1/terminals.load_ohm if terminals.load_ohm else 0.)
            y[:, port, port] += jw*terminals.load_pf*1e-12
        if terminals.differential_ohm:
            g = 1/terminals.differential_ohm
            y[:, 2, 2] += g
            y[:, 3, 3] += g
            y[:, 2, 3] -= g
            y[:, 3, 2] -= g
        matrix = eye-sample+reference*y@(eye+sample)
        try:
            a = np.linalg.solve(matrix, rhs)
        except np.linalg.LinAlgError as error:
            raise ValueError("端接网络奇异，请检查源阻抗、通道和接收负载。") from error
        out[start:start+256] = (eye+sample)@a
    if np.any(~np.isfinite(out)):
        raise ValueError("端接网络产生非有限电压响应。")
    return out
