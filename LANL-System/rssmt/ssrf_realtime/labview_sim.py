"""Session API for the same lineshape, ssRF playback, and polarizations as data generation.

``lineshape`` builds the equilibrium spectrum with ``MaterialConfig.make_model``,
the call ``generate_state`` uses. ``apply_profile`` plays a supplied optimal
ssRF profile (per-bin power and one duration). It does not design a program.
``evolve`` advances that state with the model's diffusion, relaxation, and
optional DNP. ``polarizations`` and ``trace`` are the true population vector
``P`` and tensor ``Q`` from ``IdealBinModel.polarizations``.

Imports come from an ``ssrf_realtime`` package sitting next to this file.
If that copy is absent, the package in the checkout is used instead.

LabVIEW: call ``InitSim`` once, ``apply_profile`` to play a profile, and
``main(cmd, ...)`` to read the spectrum or advance time.
"""
from __future__ import annotations

import sys
from pathlib import Path
import time
import numpy as np

_DIR = Path(__file__).resolve().parent
_LOCAL_PKG = _DIR / 'ssrf_realtime'
# A copy pasted next to this file wins. Otherwise use the checkout that contains labview/.
_PKG_ROOT = _DIR if (_LOCAL_PKG / '__init__.py').is_file() else _DIR.parent
if str(_PKG_ROOT) in sys.path:
    sys.path.remove(str(_PKG_ROOT))
sys.path.insert(0, str(_PKG_ROOT))
if (_LOCAL_PKG / '__init__.py').is_file():
    _loaded = sys.modules.get('ssrf_realtime')
    _origin = getattr(_loaded, '__file__', None)
    if _origin is not None and Path(_origin).resolve().parent != _LOCAL_PKG.resolve():
        for _name in list(sys.modules):
            if _name == 'ssrf_realtime' or _name.startswith('ssrf_realtime.'):
                del sys.modules[_name]

from ssrf_realtime.material_config import MaterialConfig
from ssrf_realtime.presets import DEFAULT, material_path
import ssrf_realtime.presets as _presets
from ssrf_realtime.tensor_optimizer import synchronized_program
from ssrf_realtime.lineshape import boltzmann_Q
from ssrf_realtime.datagen import apply_program
from ssrf_realtime.material_config import PopulationSnapshot

if (_LOCAL_PKG / '__init__.py').is_file():
    loaded = Path(sys.modules['ssrf_realtime'].__file__).resolve().parent
    assert loaded == _LOCAL_PKG.resolve()


# presets.py looks for materials beside the package's parent. A pasted package
# has no materials there; use a materials directory next to this file, then the checkout.
if not Path(_presets.MATERIALS).is_dir():
    for _candidate in (_DIR / 'materials', _DIR.parent / 'materials'):
        if _candidate.is_dir():
            _presets.MATERIALS = _candidate
            break

# LabVIEW command codes. Profile playback is apply_profile(), not a command:
# the powers array does not fit this scalar signature.
CMD_SPECTRUM = 0
CMD_EVOLVE = 1
CMD_RESET = 6

model = None
_init_kwargs = None
_trace_t = []
_trace_P = []
_trace_Q = []


def _require():
    global model
    if model is None:
        raise RuntimeError('call lineshape() first')


def _record():
    """Append the current true P and Q, replacing a sample already stored at this time."""
    pol = model.polarizations()
    t = float(model.t)
    p = float(pol['P'])
    q = float(pol['Q'])
    if _trace_t and _trace_t[-1] == t:
        _trace_P[-1] = p
        _trace_Q[-1] = q
    else:
        _trace_t.append(t)
        _trace_P.append(p)
        _trace_Q.append(q)
    return p, q


def _advance(duration, rf_on, dnp_on):
    """Same time chunks as data generation's ``_run_for``, recording P and Q after each step."""
    model.params.rf_enabled = bool(rf_on)
    model.params.dnp_enabled = bool(dnp_on)
    duration = float(duration)
    if duration <= 0.0:
        _record()
        return
    end = model.t + duration
    dt = float(model.params.dt)
    n = int((end - model.t) / dt)
    for _ in range(n):
        model.step(1, rf_on=rf_on, dnp_on=dnp_on)
        _record()
    if model.t < end - 1e-12:
        model.params.dt = end - model.t
        model.step(1, rf_on=rf_on, dnp_on=dnp_on)
        _record()
        model.params.dt = dt


def lineshape(material='', P0=0.45, Q0=-1.0, **kwargs):
    """Build the equilibrium lineshape used by data generation.

    ``material`` is a preset name or JSON path. Empty uses ``d_butanol_matched``.
    ``Q0 < 0`` keeps the Boltzmann tensor polarization for ``P0``.
    Returns ``(freq, intensity, P, Q, t)``. Intensity is ``I+ + I-``.
    """
    global model, _init_kwargs
    name = str(material).strip() or DEFAULT
    q0 = None if float(Q0) < 0.0 else float(Q0)
    mat = MaterialConfig.from_dict(MaterialConfig.load(material_path(name)).to_dict())
    mat.parameters.update(p0=float(P0), q0=q0, rf_enabled=False, dnp_enabled=False, **kwargs)
    model = mat.make_model(preserve_state=False)
    _init_kwargs = {**kwargs, 'material': name, 'P0': float(P0), 'Q0': -1.0 if q0 is None else q0}
    _trace_t.clear()
    _trace_P.clear()
    _trace_Q.clear()
    _record()
    return spectrum()


def InitSim(material='', P0=0.45, Q0=-1.0, **kwargs):
    """LabVIEW name for ``lineshape``."""
    return lineshape(material, P0, Q0, **kwargs)


def spectrum():
    """Current total lineshape and the true ``P``, ``Q``."""
    global model
    _require()
    freq, _iplus, _iminus, total = model.spectrum_from_state(model.n)
    p, q = polarizations()
    return (
        np.asarray(freq, dtype=float),
        np.asarray(total, dtype=float),
        float(p),
        float(q),
        float(model.t),
    )


def polarizations():
    """True vector ``P`` and tensor ``Q`` from the level populations."""
    _require()
    pol = model.polarizations()
    return float(pol['P']), float(pol['Q'])


def trace():
    """``(t, P, Q)`` recorded since the last ``lineshape`` call."""
    return (
        np.asarray(_trace_t, dtype=float),
        np.asarray(_trace_P, dtype=float),
        np.asarray(_trace_Q, dtype=float),
    )


def apply_profile(powers, duration, dnp=False, dt=None):
    """Play an already-designed optimal ssRF profile on the live lineshape.

    ``powers`` is one nonnegative rate per frequency bin. ``duration`` is the
    common pulse length. ``dt``, when set, is an integration ceiling, as in
    data generation's ``apply_program``. Returns the spectrum after the pulse.
    """
    global model
    _require()
    powers = np.asarray(powers, dtype=float).reshape(-1)
    n_bins = len(model.Rplus)
    if powers.shape != (n_bins,):
        raise ValueError(f'powers length {powers.size} != n_bins {n_bins}')
    duration = float(duration)
    program = synchronized_program(model.Rplus, powers, duration)
    old_dt = float(model.params.dt)
    step_dt = old_dt
    if dt is not None and np.isfinite(dt) and float(dt) > 0.0:
        step_dt = min(old_dt, float(dt))
    try:
        model.params.dt = step_dt
        model.set_program(program)
        if duration > 0.0 and model._compiled.end_time > 0.0:
            model.start_program(True)
            _record()
            _advance(duration, rf_on=True, dnp_on=bool(dnp))
        else:
            model.stop_program()
            _record()
    finally:
        model.params.dt = old_dt
        model.stop_program()
        model.params.rf_enabled = False
    return spectrum()


def evolve(duration, dnp=False):
    """Advance with RF off. Diffusion, relaxation, and DNP follow ``dnp``."""
    _require()
    model.stop_program()
    model.params.rf_enabled = False
    _advance(float(duration), rf_on=False, dnp_on=bool(dnp))
    return spectrum()


def _empty(status):
    empty = np.asarray([], dtype=float)
    return empty, empty, float('nan'), float('nan'), 0.0, str(status)


def _with_status(snap, status):
    return (*snap, str(status))


def main(cmd, dt=0.0, burn_R=0.0, gamma_rf=2.0, n_steps=1, afp_mode=0, efficiency=1.0, rf_mode=0, dnp=0):
    """Read the spectrum (0), evolve (1), or rebuild the lineshape (6).

    Evolve for ``n_steps`` of ``dt`` (or the material step if ``dt`` is 0).
    ``dnp`` nonzero turns DNP on for that interval. Play a profile with
    ``apply_profile``, not with a command code.
    Returns ``(freq, intensity, P, Q, t, status)``.
    """
    del burn_R, gamma_rf, afp_mode, efficiency, rf_mode
    try:
        c = int(cmd)
        if c == CMD_RESET:
            if _init_kwargs is None:
                return _empty('error: call lineshape first')
            lineshape(**_init_kwargs)
            return _with_status(spectrum(), 'ok')
        if model is None:
            return _empty('error: call lineshape first')
        if c == CMD_SPECTRUM:
            return _with_status(spectrum(), 'ok')
        if c == CMD_EVOLVE:
            step_dt = float(dt) if float(dt) > 0.0 else float(model.params.dt)
            evolve(step_dt * max(1, int(n_steps)), dnp=bool(dnp))
            return _with_status(spectrum(), 'ok')
        return _with_status(spectrum(), f'error: unknown cmd {c}')
    except Exception as exc:
        if model is None:
            return _empty(f'error: {exc}')
        return _with_status(spectrum(), f'error: {exc}')

def LVInit(n_bins=400, r_min=-4.0, r_max=+4.0, P0=0.4):
    freq, intensity, p0, q0, t0 = lineshape(P0=P0, n_bins=n_bins, r_min=r_min, r_max=r_max)
    return (freq, intensity, p0, q0)
    #ref = MaterialConfig.from_dict(MaterialConfig.load(material_path(DEFAULT)).to_dict())
    #ref.parameters.update(p0=P0, q0=None, rf_enabled=False, dnp_enabled=False)
    #ref_model = ref.make_model(preserve_state=False)
    #_freq, _ip, _im, total = ref_model.spectrum_from_state(ref_model.n)
    #assert freq.shape == total.shape and np.allclose(intensity, total)
    #assert t0 == 0.0 and abs(p0 - ref_model.polarizations()['P']) < 1e-12
    #assert abs(q0 - boltzmann_Q(p0)) < 1e-12
    #assert polarizations() == (p0, q0)
    #return (_freq, intensity, p0, q0)

def LVExecNoRF(freq_in=[], power_in=[]):
    global model
    _freq, _intensity, p_main, q_main, t_main, status = main(CMD_SPECTRUM)
    return (_freq, _intensity, p_main, q_main)
    
def LVExec(freq_in=[], power_in=[], duration=0.09):
    global model
    #powers = np.zeros(len(model.Rplus))
    #powers[200:220] = 0.05
    if len(freq_in) > 0:
        #twin = PopulationSnapshot.capture(model).make_model()
        #apply_program(twin, twin.Rplus, power_in, 0.09, dnp_on=False)
        _f, _i, p1, q1, t1 = apply_profile(power_in, duration, dnp=False)
        #assert np.allclose(model.n, twin.n, rtol=1e-8, atol=1e-10)
        #assert abs(p1 - twin.polarizations()['P']) < 1e-8
        #assert abs(q1 - twin.polarizations()['Q']) < 1e-8
        #assert t1 == twin.t

    evolve(0.06, dnp=True)
    times, ps, qs = trace()
    assert times[0] == 0.0 and times[-1] == model.t and len(times) >= 3
    assert np.all(np.isfinite(ps)) and np.all(np.isfinite(qs))
    p2, q2 = polarizations()
    assert ps[-1] == p2 and qs[-1] == q2

    _freq, _intensity, p_main, q_main, t_main, status = main(CMD_SPECTRUM)
    assert status == 'ok' and p_main == p2 and t_main == model.t
    return (_freq, _intensity, p2, q2)

def LVEnd():
    return 0

def _demo():
    """Check lineshape, profile playback, evolution, and true P, Q against data generation."""
    from ssrf_realtime.datagen import apply_program
    from ssrf_realtime.lineshape import boltzmann_Q
    from ssrf_realtime.material_config import PopulationSnapshot

    if (_LOCAL_PKG / '__init__.py').is_file():
        loaded = Path(sys.modules['ssrf_realtime'].__file__).resolve().parent
        assert loaded == _LOCAL_PKG.resolve()

    freq, intensity, p0, q0, t0 = lineshape(P0=0.4)
    ref = MaterialConfig.from_dict(MaterialConfig.load(material_path(DEFAULT)).to_dict())
    ref.parameters.update(p0=0.4, q0=None, rf_enabled=False, dnp_enabled=False)
    ref_model = ref.make_model(preserve_state=False)
    _freq, _ip, _im, total = ref_model.spectrum_from_state(ref_model.n)
    assert freq.shape == total.shape and np.allclose(intensity, total)
    assert t0 == 0.0 and abs(p0 - ref_model.polarizations()['P']) < 1e-12
    assert abs(q0 - boltzmann_Q(p0)) < 1e-12
    assert polarizations() == (p0, q0)

    powers = np.zeros(len(model.Rplus))
    powers[200:220] = 0.05
    twin = PopulationSnapshot.capture(model).make_model()
    apply_program(twin, twin.Rplus, powers, 0.09, dnp_on=False)
    _f, _i, p1, q1, t1 = apply_profile(powers, 0.09, dnp=False)
    assert np.allclose(model.n, twin.n, rtol=1e-8, atol=1e-10)
    assert abs(p1 - twin.polarizations()['P']) < 1e-8
    assert abs(q1 - twin.polarizations()['Q']) < 1e-8
    assert t1 == twin.t

    evolve(0.06, dnp=True)
    times, ps, qs = trace()
    assert times[0] == 0.0 and times[-1] == model.t and len(times) >= 3
    assert np.all(np.isfinite(ps)) and np.all(np.isfinite(qs))
    p2, q2 = polarizations()
    assert ps[-1] == p2 and qs[-1] == q2
    _freq, _intensity, p_main, q_main, t_main, status = main(CMD_SPECTRUM)
    assert status == 'ok' and p_main == p2 and t_main == model.t


if __name__ == '__main__':
    #_demo()
    (freq, inte, p, q) = LVInit()
    print(f"p0 = {p}, q0 = {q}")
    
    powers = np.zeros(len(model.Rplus))
    powers[200:220] = 0.5 # 0.05
    
    for ii in range(10):
        print(f"ii = {ii} ----------")
        (freq, inte, p, q) = LVExec([], powers)
        print(f"  freq = {freq[:4]}")
        print(f"  inte = {inte[:4]}")
        print(f"  p = {p}, q = {q}")
        time.sleep(1)
