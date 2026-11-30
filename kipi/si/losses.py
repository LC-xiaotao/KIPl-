"""Causal effective dielectric dispersion and smooth signal-foil impedance.

Laplace frequency s is in 1/s, lengths in mm. The dielectric uses a continuous
Debye spectrum (Djordjevic/Svensson), normalized to the extracted C at f_reference.
tan_delta is the *effective channel* loss tangent, not a measured laminate value.
Foil impedance solves 1D magnetic diffusion with one driven face and zero field
at the other face, consistently with ac.solver.physics.slab_impedance's Z11.
Reference-copper resistance, proximity redistribution and roughness are omitted.
"""

from dataclasses import asdict, dataclass

import numpy as np

from kipi.ac.solver.physics import MU0_H_PER_MM


@dataclass(frozen=True)
class LossSettings:
    enabled: bool = False
    rho_uohm_cm: float = 1.724
    tan_delta: float = .02
    reference_ghz: float = 1.
    low_hz: float = 1e3
    high_hz: float = 1e12

    @property
    def active(self):
        return self.enabled and (self.rho_uohm_cm > 0 or self.tan_delta > 0)

    def validate(self):
        if not self.enabled:
            return
        values = (self.rho_uohm_cm, self.tan_delta, self.reference_ghz, self.low_hz, self.high_hz)
        if (not all(np.isfinite(values)) or self.rho_uohm_cm < 0 or self.tan_delta < 0
                or not 0 < self.low_hz < self.reference_ghz * 1e9 < self.high_hz):
            raise ValueError("损耗参数需有限且非负，介质参考频率应位于低、高截止频率之间。")
        k = np.log((self.high_hz + 1j * self.reference_ghz * 1e9)
                   / (self.low_hz + 1j * self.reference_ghz * 1e9))
        if 1 + self.tan_delta * k.real / k.imag <= 0:
            raise ValueError("该损耗角与频段组合会产生非正的高频电容，请减小损耗角或调整频段。")

    def metadata(self):
        return dict(**asdict(self), dielectric_model="continuous Debye, effective channel tan(delta)",
                    conductor_model="smooth signal foil, one-sided slab diffusion",
                    omissions=["reference conductor resistance", "roughness", "proximity redistribution"])

    def description(self):
        if not self.active:
            return "无损基线：R/G 为零。"
        return (f"有损模型：ρ={self.rho_uohm_cm:g} μΩ·cm，有效 tanδ={self.tan_delta:g}"
                f" @ {self.reference_ghz:g} GHz；介质截止 {self.low_hz:g}–{self.high_hz:g} Hz。"
                "仅计信号铜箔损耗，参考铜电阻、粗糙度及邻近效应未计入。")


LOSSLESS = LossSettings()


@dataclass(frozen=True)
class Foil:
    length_mm: float
    width_mm: float
    thickness_mm: float


def dielectric_factor(s, settings):
    """C(s)/C(reference), with positive-real s*C(s) for Re(s) >= 0."""
    s = np.asarray(s, complex)
    if not settings.enabled or not settings.tan_delta:
        return np.ones_like(s)
    lo, hi = 2 * np.pi * np.array([settings.low_hz, settings.high_hz])
    ref = 2j * np.pi * settings.reference_ghz * 1e9
    anchor = np.log1p((hi - lo) / (ref + lo))
    strength = -settings.tan_delta / anchor.imag
    return 1 + strength * (np.log1p((hi - lo) / (s + lo)) - anchor.real)


def foil_impedance(s, foil, settings):
    """Total internal impedance, including DC resistance and skin-effect reactance."""
    s = np.asarray(s, complex)
    if not settings.enabled or not settings.rho_uohm_cm:
        return np.zeros_like(s)
    dimensions = (foil.length_mm, foil.width_mm, foil.thickness_mm)
    if not all(np.isfinite(v) and v > 0 for v in dimensions):
        raise ValueError("计算导体损耗需要走线的有效长度、线宽和铜厚，请重新从 PCB 提取通道。")
    rho = settings.rho_uohm_cm * 1e-5  # μΩ·cm -> Ω·mm
    x = foil.thickness_mm * np.sqrt(MU0_H_PER_MM * s / rho)
    factor = np.empty_like(x)
    small = abs(x) < 1e-3
    large = x.real > 30
    factor[small] = 1 + x[small] ** 2 / 3 - x[small] ** 4 / 45
    factor[large] = x[large]
    middle = ~(small | large)
    factor[middle] = x[middle] / np.tanh(x[middle])
    return rho * foil.length_mm / (foil.width_mm * foil.thickness_mm) * factor


def group_delay_ps(frequencies, transmission):
    """Phase-slope delay; samples beside a transmission null remain undefined."""
    f, wave = np.asarray(frequencies), np.asarray(transmission)
    if (f.ndim != 1 or wave.shape != f.shape or len(f) < 3
            or not np.all(np.isfinite(f)) or np.any(np.diff(f) <= 0)):
        raise ValueError("群延迟需要至少三个严格递增的有限频点及对应传输系数。")
    phase = np.unwrap(np.angle(wave))
    delay = -np.gradient(phase, 2 * np.pi * f, edge_order=2) * 1e12
    valid = abs(wave) > 1e-8
    valid[1:] &= abs(wave[:-1]) > 1e-8
    valid[:-1] &= abs(wave[1:]) > 1e-8
    return np.where(valid, delay, np.nan)
