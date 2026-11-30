"""Passive relaxation companions for PCB skin effect and Debye dielectric loss.

Each term is B*g*s/(s+p), p>0, g>=0, B positive semidefinite. Its low-pass
state is eliminated from the sparse MNA factorization and updated after Newton.
The rational approximation is checked over DC through the fine-grid Nyquist band.
"""

from functools import lru_cache

import numpy as np
from numpy.polynomial.legendre import leggauss
from scipy.optimize import nnls
from scipy.sparse import csc_matrix, diags

from kipi.ac.solver.physics import MU0_H_PER_MM
from kipi.si.losses import dielectric_factor


def dielectric_infinite(settings):
    if not settings or not settings.active or not settings.tan_delta:
        return 1.
    ref = 1j*settings.reference_ghz*1e9
    anchor = np.log((settings.high_hz+ref)/(settings.low_hz+ref))
    return float(1+settings.tan_delta*anchor.real/anchor.imag)


@lru_cache(maxsize=32)
def skin_terms(thickness_mm, rho_uohm_cm, band_hz):
    tau = MU0_H_PER_MM*thickness_mm**2/(rho_uohm_cm*1e-5)
    p0 = np.pi**2/tau
    fmin = min(p0/(2*np.pi)*1e-4, band_hz*1e-7)

    def target(f):
        x = np.sqrt(2j*np.pi*f*tau)
        z = x.copy()
        normal = x.real <= 30
        z[normal] = x[normal]/np.tanh(x[normal])
        return z

    f = np.geomspace(fmin, band_hz, 360)
    z, s = target(f), 2j*np.pi*f
    check = np.geomspace(fmin, band_hz, 2001)
    exact = target(check)
    error = np.inf
    for count in (24, 40, 64, 96):
        poles = np.geomspace(p0*.3, max(p0*10, 2*np.pi*band_hz*50), count)
        basis = s[:, None]/(s[:, None]+poles)
        normalized = basis/abs(z)[:, None]
        rhs = (z-1)/abs(z)
        try:
            gains, _ = nnls(np.r_[normalized.real, normalized.imag], np.r_[rhs.real, rhs.imag],
                            maxiter=10*count)
        except RuntimeError:
            continue
        keep = gains > 1e-12
        poles, gains = poles[keep], gains[keep]
        approx = 1+(2j*np.pi*check[:, None]/(2j*np.pi*check[:, None]+poles))@gains
        error = float(np.max(abs(approx-exact)/abs(exact)))
        if error <= .001:
            return poles, gains, error
    raise ValueError(f"趋肤正实模型拟合未通过：相对误差 {error:.3g} > 0.001。")


@lru_cache(maxsize=16)
def dielectric_terms(settings, band_hz):
    lo, hi = 2*np.pi*settings.low_hz, 2*np.pi*settings.high_hz
    ref = 2j*np.pi*settings.reference_ghz*1e9
    strength = -settings.tan_delta/np.log((hi+ref)/(lo+ref)).imag
    f = np.r_[0., np.geomspace(min(settings.low_hz*.01, band_hz*1e-7), band_hz, 2001)]
    s, target = 2j*np.pi*f, dielectric_factor(2j*np.pi*f, settings)
    for count in (32, 64, 96, 128):
        points, weights = leggauss(count)
        poles = np.exp(.5*(np.log(lo)+np.log(hi))+.5*np.log(hi/lo)*points)
        gains = strength*.5*np.log(hi/lo)*weights*poles
        approximation = dielectric_infinite(settings)+np.sum(gains/(s[:, None]+poles), axis=1)
        error = float(np.max(abs(approximation-target)/abs(target)))
        if error <= 1e-4:
            return poles, gains, error
    raise ValueError("Debye 正实模型拟合未达到相对误差 0.0001。")


class Relaxation:
    def __init__(self, indices, basis, poles, gains, h):
        self.indices, self.basis = np.asarray(indices), csc_matrix(basis)
        self.gains = gains
        self.a = (2-h*poles)/(2+h*poles)
        self.b = h*poles/(2+h*poles)
        self.feed = float(np.sum(gains*(1-self.b)))
        self.old = self.state = None

    def stamp(self, size):
        local = (self.basis*self.feed).tocoo()
        return csc_matrix((local.data, (self.indices[local.row], self.indices[local.col])),
                          shape=(size, size))

    def initialize(self, solution):
        self.old = solution[self.indices].copy()
        self.state = np.tile(self.old[:, None], (1, len(self.gains)))

    def history(self, rhs):
        # -I_old plus the affine part moved from I_new to the RHS.
        memory = self.state@((self.a+1)*self.gains)+self.old*float(np.sum((self.b-1)*self.gains))
        rhs[self.indices] += self.basis@memory

    def advance(self, solution):
        current = solution[self.indices]
        self.state *= self.a
        self.state += (current+self.old)[:, None]*self.b
        self.old = current.copy()


def build_relaxations(circuit, cfg, h, band_hz):
    settings = cfg.wideband
    if settings is None or not settings.active:
        return [], dict(enabled=False)
    result, errors, sizes = [], {}, {}
    if settings.rho_uohm_cm:
        thickness = circuit.skin_thickness
        resistance = circuit.skin_resistance
        for value in np.unique(thickness):
            indices = np.flatnonzero(thickness == value)
            poles, gains, error = skin_terms(float(value), settings.rho_uohm_cm, band_hz)
            result.append(Relaxation(circuit.nodes+indices, diags(resistance[indices]), poles, gains, h))
            errors[f"skin_{value:g}mm"] = error
            sizes[f"skin_{value:g}mm"] = len(poles)
    if settings.tan_delta:
        poles, gains, error = dielectric_terms(settings, band_hz)
        result.append(Relaxation(np.arange(circuit.pcb_c.shape[0]), circuit.pcb_c, poles, gains, h))
        errors["dielectric"], sizes["dielectric"] = error, len(poles)
    return result, dict(enabled=True, settings=settings.metadata(), bandwidth_hz=band_hz,
        relative_error_by_term=errors, relaxation_counts=sizes,
        construction="positive-residue real negative poles; PSD circuit bases; passive by construction",
        approximation="skin NNLS Foster terms <=0.1%; Debye positive quadrature <=0.01%",
        limits="finite fitting band; same slab/effective-dielectric assumptions as frequency engine")
