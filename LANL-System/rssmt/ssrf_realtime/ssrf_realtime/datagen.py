"""Training-data generation: (manipulated/evolved spectrum) -> (Q-optimizing RF program).

Each sample:
  1. Draws a material from the configured list and a Boltzmann start at a random P.
  2. Applies a random history with the live simulator: RF burns (random window,
     power, duration), optional AFP windows, and free evolution (spin diffusion,
     DNP on or off) between them.
  3. Records the resulting spectrum: the total signal I+ + I- (what the
     instrument measures), and optionally I+ and I- separately and the full
     level populations.
  4. Runs the tensor optimizer from that exact state and records the optimal
     synchronized program: per-bin RF power U_j and common duration T. Also
     records the Q and P it reaches, the no-RF control and the optimizer status.

Everything is deterministic given (global seed, sample id). Samples are written
in shards (one .npz per block of ids), so a run can be resumed and parallelized.
"""
from __future__ import annotations

import json
import math
import time
import traceback
from dataclasses import asdict
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

from .afp import mirror_safe_indices, qneg_sweep_indices
from .material_config import MaterialConfig, PopulationSnapshot
from .presets import material_path
from .pulse_program import BinPulse, PulseProgram, RFProfile
from .tensor_optimizer import OptimizerSettings, optimize_tensor, synchronized_program


def pulse_spectrum_frames(snapshot, program, T, dt=None):
    """Spectrum, P, and Q at step 0 and after every integrator step of the program."""
    m = snapshot.make_model()
    m.set_program(program)
    if dt is not None:
        m.params.dt = dt
    initial_dt = m.params.dt
    if m._compiled.end_time > 0:
        m.start_program(True)
    else:
        m.stop_program()
    t0 = m.t
    T = float(T)
    steps, spectra, Ps, Qs = [], [], [], []

    def _record(step):
        _, _, _, total = m.spectrum_from_state(m.n)
        pol = m.polarizations()
        steps.append(step)
        spectra.append(total.astype(np.float32))
        Ps.append(float(pol['P']))
        Qs.append(float(pol['Q']))

    _record(0)
    count = 0
    while m.t - t0 < T:
        remaining = T - (m.t - t0)
        if remaining < 1e-14 * max(1, T) or m.t + remaining <= m.t or remaining <= 8 * np.spacing(m.t):
            break
        m.params.dt = min(initial_dt, remaining)
        m.step(1)
        count += 1
        _record(count)
    m.params.dt = initial_dt
    return (np.asarray(steps, dtype=np.int64), np.stack(spectra),
            np.asarray(Ps, dtype=np.float64), np.asarray(Qs, dtype=np.float64))

SCHEMA = 'ssrf.training_data.v1'

# --------------------------------------------------------------------------- configuration
DEFAULT_CONFIG: Dict = {
    'materials': ['d_butanol_matched'],
    'p0_range': [0.30, 0.60],                 # Boltzmann start, P drawn uniformly
    'history': {
        'n_burns': [0, 3],                    # inclusive integer range
        'burn_center_abs_R': [0.0, 2.2],      # |R| of the window centre (sign random)
        'burn_width_R': [0.02, 0.6],          # log-uniform
        'burn_total_power_U': [0.01, 5.0],    # log-uniform, spread evenly over the window bins
        'burn_duration': [0.01, 20.0],        # log-uniform (simulation time units)
        'afp_probability': 0.2,               # chance of one AFP window in the history
        'afp_width_R': [0.05, 0.6],
        'afp_efficiency': [0.7, 1.0],
        'wait': [0.0, 600.0],                 # free evolution after each event, log-uniform above 0.1
        'wait_zero_probability': 0.2,         # chance an event is followed by no wait
        'dnp_on_probability': 0.3,            # DNP state during each wait
        'dnp_during_burns': False,            # DNP state during history RF burns
    },
    'design': {
        'preset': 'fast',                     # fast | standard | full (see OPTIMIZER_PRESETS)
        'dnp_during_pulse': False,            # DNP state assumed by the optimizer
        'max_total_power': None,              # None = uncapped; 1 = 0.1 W
        'max_total_exposure': None,           # None = uncapped; 34 = 3.4 J
        'playback_dt': None,                  # None = use optimizer recommended_playback_dt; else force this dt
        'overrides': {},                      # any OptimizerSettings field
        'skip': False,                        # True: states only (spectra + P, Q labels), no optimizer
        'ssrf': True,                         # write an optimized RF row per input event
        'afp_profile': False,                 # write a Q<0 AFP row per input event (separate from ssRF)
    },
    'sweep': None,                            # e.g. {'p0_values': [...], 'histories_per_p0': 8, 'times': [...], 'dnp': True}
    'chain': None,                            # closed-loop mode, see CHAIN_DEFAULTS
    'post': {
        'time': 0.0,                          # free evolution after the optimized pulse (0 = none)
        'steps': 0,                           # number of evenly spaced snapshots recorded over 'time'
        'dnp': False,                         # DNP on during the post-pulse evolution
    },
    'store': {'branches': True, 'populations': True, 'pulse_frames': False},
}

# Closed-loop ("chain") mode: optimize -> apply an imperfect version of the program ->
# evolve -> record -> optimize again. Every optimization is a training sample, and the
# input states are what an operator sees after earlier (imperfect) optimized pulses.
CHAIN_DEFAULTS: Dict = {
    'n_chains': 0,
    'rounds': 4,                      # optimizations per chain (= samples per chain)
    'p0_values': None,                # None: P0 uniform in p0_range; else cycled over chains
    'wait': [2.0, 40.0],              # evolution between the applied pulse and the next input (NMR + control loop latency)
    'wait_zero_probability': 0.0,
    'power_scale': [0.3, 1.0],        # applied total power / optimal (uniform)
    'duration_scale': [0.2, 1.0],     # applied duration / optimal (uniform)
    'profile_noise': 0.5,             # log-normal sigma of per-bin multiplicative noise (power renormalized)
    'exact_probability': 0.15,        # chance the optimal program is applied exactly
    'dnp': True,                      # DNP during the waits (the pulse uses design.dnp_during_pulse)
}

# Overrides applied on top of the material's own optimizer settings.
OPTIMIZER_PRESETS = {
    # Quick targets for large datasets: coarser duration scan, one start, no smoothing pass.
    'fast': dict(duration_samples=5, duration_refinements=1, max_iterations=8, starts=1,
                 profile_smoothing_fwhm_R=0.0, search_dt=0.02, max_wall_seconds=60.0,
                 max_validation_halvings=12),
    # The material's settings with a bounded wall time.
    'standard': dict(max_wall_seconds=600.0, max_validation_halvings=12),
    # As in the GUI, with a generous wall time.
    'full': dict(max_wall_seconds=1800.0, max_validation_halvings=12),
    # For tests only.
    'test': dict(duration_samples=2, duration_refinements=0, max_iterations=3, starts=1,
                 profile_smoothing_fwhm_R=0.0, max_wall_seconds=60.0, max_validation_halvings=12),
}


def merged_config(user: Optional[Dict] = None) -> Dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    for key, value in (user or {}).items():
        if isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key].update(value)
        else:
            cfg[key] = value
    lo, hi = cfg['p0_range']
    if not (-0.999 < lo <= hi < 0.999):
        raise ValueError('p0_range must satisfy -0.999 < min <= max < 0.999 (fractions)')
    if cfg['post']['steps'] < 0 or cfg['post']['time'] < 0 or (cfg['post']['steps'] > 0) != (cfg['post']['time'] > 0):
        raise ValueError('post: give both time > 0 and steps > 0, or neither')
    sw = cfg.get('sweep')
    if sw:
        if not sw.get('p0_values') or int(sw.get('histories_per_p0', 0)) < 1 or not sw.get('times'):
            raise ValueError('sweep needs p0_values, histories_per_p0 >= 1 and times')
        if min(sw['times']) < 0 or any(not -0.999 < p < 0.999 for p in sw['p0_values']):
            raise ValueError('sweep times must be >= 0 and p0_values fractions in (-1, 1)')
    ch = cfg.get('chain')
    if ch:
        ch = cfg['chain'] = {**CHAIN_DEFAULTS, **ch}
        if int(ch['n_chains']) < 1 or int(ch['rounds']) < 1:
            raise ValueError('chain needs n_chains >= 1 and rounds >= 1')
        if sw:
            raise ValueError('choose either sweep or chain mode, not both')
        for k in ('power_scale', 'duration_scale'):
            lo, hi = ch[k]
            if not 0 < lo <= hi <= 1:
                raise ValueError(f'chain {k} must satisfy 0 < min <= max <= 1 (undershoot only)')
        if ch['p0_values'] and any(not -0.999 < p < 0.999 for p in ch['p0_values']):
            raise ValueError('chain p0_values must be fractions in (-1, 1)')
    if cfg['design']['preset'] not in OPTIMIZER_PRESETS:
        raise ValueError(f"Unknown preset {cfg['design']['preset']!r}; choose {sorted(OPTIMIZER_PRESETS)}")
    if cfg['design'].get('afp_profile') and (sw or ch):
        raise ValueError('afp_profile cannot be combined with sweep or chain')
    return cfg


# --------------------------------------------------------------------------- random helpers
def _loguniform(rng, lo, hi):
    return float(math.exp(rng.uniform(math.log(lo), math.log(hi))))


def _window_bins(R, center, width):
    return np.flatnonzero(np.abs(R-center) <= width/2)


# --------------------------------------------------------------------------- state generation
def _run_for(model, duration, rf_on, dnp_on):
    """Advance the live model by `duration` with the given switches (exact pulse edges)."""
    model.params.rf_enabled = bool(rf_on)
    model.params.dnp_enabled = bool(dnp_on)
    duration = float(duration)
    if duration <= 0:
        return
    end = model.t+duration
    dt = float(model.params.dt)
    n = int((end-model.t)/dt)
    if n:
        model.step(n)
    if model.t < end-1e-12:
        model.params.dt = end-model.t
        model.step(1)
        model.params.dt = dt


def generate_state(cfg_material: MaterialConfig, history: Dict, rng) -> (object, List[Dict]):
    """Return (model at the manipulated/evolved state, list of applied events)."""
    model = cfg_material.make_model(preserve_state=False)
    R = model.Rplus; N = len(R); events = []
    h = history
    n_burns = 0  # no history burns; the recorded target is the optimal profile
    # n_burns = int(rng.integers(h['n_burns'][0], h['n_burns'][1]+1))
    afp_slot = int(rng.integers(0, n_burns+1)) if rng.random() < h['afp_probability'] else -1
    for k in range(n_burns+1):
        if k == afp_slot:
            width = _loguniform(rng, *h['afp_width_R'])
            side = rng.choice([-1.0, 1.0])
            center = side*rng.uniform(width/2, h['burn_center_abs_R'][1])
            bins = mirror_safe_indices(_window_bins(R, center, width), N)
            eff = float(rng.uniform(*h['afp_efficiency']))
            if bins:
                model.params.afp_efficiency = eff
                model.afp_sweep(bins)
                events.append(dict(kind='afp', center_R=float(center), width_R=float(width), efficiency=eff, bins=len(bins)))
        if k == n_burns:
            break
        # History burns are off. A random center, width, power, and duration
        # would leave the input off the Boltzmann line; the saved target is the
        # optimal profile from that line.
        # center = rng.choice([-1.0, 1.0])*rng.uniform(*h['burn_center_abs_R'])  # horn flipping
        # center = float(h['burn_center_abs_R'][0])
        # width = _loguniform(rng, *h['burn_width_R'])
        # bins = _window_bins(R, center, width)
        # if len(bins) == 0:
        #     bins = np.array([int(np.argmin(abs(R-center)))])
        # power = _loguniform(rng, *h['burn_total_power_U'])
        # duration = _loguniform(rng, *h['burn_duration'])
        # program = PulseProgram(N, float(R[0]), float(R[-1]), profiles=[RFProfile(
        #     'history burn', pulses=[BinPulse(int(j), power/len(bins), 0.0, duration) for j in bins])])
        # model.set_program(program); model.start_program(True)
        # _run_for(model, duration, rf_on=True, dnp_on=bool(h.get('dnp_during_burns', False)))
        # model.stop_program()
        # events.append(dict(kind='burn', center_R=float(center), width_R=float(width), total_power_U=power,
        #                    duration=duration, bins=int(len(bins))))
        if rng.random() >= h['wait_zero_probability']:
            lo, hi = float(h['wait'][0]), float(h['wait'][1])
            if hi <= 0:
                wait = 0.0
            elif lo > 0:
                wait = _loguniform(rng, lo, hi) if hi > lo else lo
            else:                      # range starting at 0: log-uniform from min(0.1, hi)
                wait = _loguniform(rng, min(0.1, hi), hi)
            dnp = bool(rng.random() < h['dnp_on_probability'])
            _run_for(model, wait, rf_on=False, dnp_on=dnp)
            events.append(dict(kind='wait', duration=wait, dnp=dnp))
    model.params.rf_enabled = False
    return model, events


# --------------------------------------------------------------------------- one sample
def target_modes(cfg: Dict) -> List[str]:
    """Manipulation kinds written for each input event, in shard order."""
    modes = []
    if cfg['design'].get('ssrf', True):
        modes.append('ssrf')
    if cfg['design'].get('afp_profile'):
        modes.append('afp_profile')
    return modes or ['ssrf']


def manipulation_keyword(cfg: Dict, mode: Optional[str] = None) -> str:
    """ssrf | afp_profile | states_only — the applied target, not the random history."""
    mode = mode or target_modes(cfg)[0]
    if mode == 'afp_profile':
        return 'afp_profile'
    if cfg['design'].get('skip'):
        return 'states_only'
    return 'ssrf'


def state_fields(model) -> Dict:
    """Input fields and P, Q labels of the model's current state, with empty design fields."""
    _, Ip, Im, total = model.spectrum_from_state(model.n)
    pol = model.polarizations(); N = len(model.mu); nan = float('nan')
    return dict(state_P=pol['P'], state_Q=pol['Q'],
        spectrum=total.astype(np.float32), spectrum_plus=Ip.astype(np.float32), spectrum_minus=Im.astype(np.float32),
        populations=model.n.astype(np.float32),
        powers=np.zeros(N, np.float32), duration=nan, final_P=nan, final_Q=nan, delta_Q=nan, no_rf_Q=nan,
        final_spectrum=np.full(N, np.nan, np.float32), status='state_only', playback_dt=nan, design_seconds=0.0)


def design_from_model(model, mat: MaterialConfig, cfg: Dict, rng) -> Dict:
    """Optimize the RF program from the model's current state; return input and target fields."""
    if cfg['design'].get('skip'):
        return state_fields(model)
    model.params.dnp_enabled = bool(cfg['design']['dnp_during_pulse'])
    model.params.rf_enabled = False
    snapshot = PopulationSnapshot.capture(model)
    _, Ip, Im, total = model.spectrum_from_state(model.n)
    pol = model.polarizations()
    settings = OptimizerSettings.from_dict(mat.optimizer)
    for k, v in OPTIMIZER_PRESETS[cfg['design']['preset']].items(): setattr(settings, k, v)
    settings.max_total_power = cfg['design']['max_total_power']
    settings.max_total_exposure = cfg['design']['max_total_exposure']
    for k, v in cfg['design']['overrides'].items(): setattr(settings, k, v)
    settings.seed = int(rng.integers(2**31-1))
    t1 = time.time()
    result = optimize_tensor(snapshot, settings)
    rep = result.report
    _, fIp, fIm, ftotal = model.spectrum_from_state(result.final_n)
    post = cfg['post']; post_out = {}
    if post['steps'] > 0:
        pm = snapshot.make_model(); pm.n = np.array(result.final_n, copy=True)
        times = np.linspace(post['time']/post['steps'], post['time'], post['steps'])
        spectra, Ps, Qs = [], [], []; t_prev = 0.0
        for t in times:
            _run_for(pm, t-t_prev, rf_on=False, dnp_on=post['dnp']); t_prev = t
            spectra.append(pm.spectrum_from_state(pm.n)[3]); pol_t = pm.polarizations()
            Ps.append(pol_t['P']); Qs.append(pol_t['Q'])
        post_out = dict(post_times=times.astype(np.float32), post_spectra=np.array(spectra, dtype=np.float32),
                        post_P=np.array(Ps), post_Q=np.array(Qs))
    forced = cfg['design'].get('playback_dt')
    playback = float(forced) if forced is not None else float(rep['recommended_playback_dt'])
    if cfg['store'].get('pulse_frames') and float(result.duration) > 0 and np.isfinite(result.duration):
        step, frames, P, Q = pulse_spectrum_frames(
            snapshot, result.program, result.duration, dt=playback)
        post_out.update(pulse_step=step, pulse_spectra=frames, P=P, Q=Q)
    no_rf = rep.get('no_RF_at_same_endpoint')
    return dict(**post_out,
        state_P=pol['P'], state_Q=pol['Q'],
        spectrum=total.astype(np.float32), spectrum_plus=Ip.astype(np.float32), spectrum_minus=Im.astype(np.float32),
        populations=model.n.astype(np.float32),
        powers=np.asarray(result.powers, dtype=np.float32), duration=float(result.duration),
        final_P=rep['final']['P'], final_Q=rep['final']['Q'], delta_Q=rep['delta_Q'],
        no_rf_Q=no_rf.get('Q', float('nan')) if isinstance(no_rf, dict) else float('nan'),
        final_spectrum=ftotal.astype(np.float32),
        status=rep['status'], playback_dt=playback,
        design_seconds=time.time()-t1)


def afp_from_model(model, events: List[Dict]) -> Dict:
    """Q<0 AFP on the current state; spectrum immediately after the flip."""
    _, Ip, Im, total = model.spectrum_from_state(model.n)
    pol = model.polarizations()
    subset = qneg_sweep_indices(np.asarray(Ip) - np.asarray(Im))
    mask = np.zeros(len(model.mu), np.float32)
    applied = model.afp_sweep(subset) if subset else []
    if applied:
        mask[np.asarray(applied, dtype=int)] = 1.0
    _, _fIp, _fIm, ftotal = model.spectrum_from_state(model.n)
    fpol = model.polarizations()
    ev = list(events)+[dict(kind='afp_profile', efficiency=float(model.params.afp_efficiency), bins=int(len(applied)))]
    return dict(
        state_P=pol['P'], state_Q=pol['Q'],
        spectrum=total.astype(np.float32), spectrum_plus=Ip.astype(np.float32), spectrum_minus=Im.astype(np.float32),
        populations=model.n.astype(np.float32),
        powers=mask, duration=0.0,
        final_P=fpol['P'], final_Q=fpol['Q'], delta_Q=float(fpol['Q']-pol['Q']), no_rf_Q=pol['Q'],
        final_spectrum=ftotal.astype(np.float32),
        status='afp_profile', playback_dt=float('nan'), design_seconds=0.0,
        events=ev, manipulation='afp_profile')


def make_event(event_id: int, seed: int, cfg: Dict, materials: Dict[str, MaterialConfig]) -> List[Dict]:
    """One input history; one row per requested manipulation (ssRF and/or AFP)."""
    rng = np.random.default_rng([seed, event_id])
    name = cfg['materials'][int(rng.integers(len(cfg['materials'])))]
    mat = MaterialConfig.from_dict(materials[name].to_dict())
    p0 = float(rng.uniform(*cfg['p0_range']))
    mat.parameters.update(p0=p0, q0=None, rf_enabled=False, dnp_enabled=False)
    t0 = time.time()
    model, events = generate_state(mat, cfg['history'], rng)
    state_seconds = time.time()-t0
    modes = target_modes(cfg)
    rows = []
    for k, mode in enumerate(modes):
        work = snapshot_model(model)
        if mode == 'afp_profile':
            out = afp_from_model(work, events)
            post = cfg['post']
            if post['steps'] > 0:
                N = len(out['spectrum']); K = post['steps']
                out.update(post_times=np.full(K, np.nan, np.float32),
                           post_spectra=np.full((K, N), np.nan, np.float32),
                           post_P=np.full(K, np.nan), post_Q=np.full(K, np.nan))
        else:
            out = design_from_model(work, mat, cfg, np.random.default_rng([seed, event_id, k]))
            out['manipulation'] = manipulation_keyword(cfg, 'ssrf')
            out['events'] = events
        rows.append(dict(out, sample_id=event_id*len(modes)+k, material=name, p0=p0, group=event_id,
                         time_since_burn=float('nan'), state_seconds=state_seconds))
    return rows


def make_sample(sample_id: int, seed: int, cfg: Dict, materials: Dict[str, MaterialConfig]) -> Dict:
    """Random mode: one output row. Dual ssRF+AFP uses `make_event` (same input, two rows)."""
    modes = target_modes(cfg)
    event_id = sample_id // len(modes)
    for row in make_event(event_id, seed, cfg, materials):
        if row['sample_id'] == sample_id:
            return row
    raise KeyError(f'sample {sample_id} not in event {event_id}')


def make_sweep_group(group: int, seed: int, cfg: Dict, materials: Dict[str, MaterialConfig]) -> (List[Dict], List[Dict]):
    """Sweep mode: one (P0, history) pair evolved after the burn and designed at every time point.

    group = p0_index * histories_per_p0 + history_index. All time points of a group
    share one burn history, so they form a true evolution sequence. Samples get
    sample_id = group * n_times + time_index.
    """
    sw = cfg['sweep']; times = sorted(float(t) for t in sw['times'])
    M = int(sw['histories_per_p0'])
    p0 = float(sw['p0_values'][group//M])
    rng = np.random.default_rng([seed, 7919, group])
    name = cfg['materials'][int(rng.integers(len(cfg['materials'])))]
    mat = MaterialConfig.from_dict(materials[name].to_dict())
    mat.parameters.update(p0=p0, q0=None, rf_enabled=False, dnp_enabled=False)
    t0 = time.time()
    model, events = generate_state(mat, cfg['history'], rng)
    state_seconds = time.time()-t0
    samples, failures = [], []
    t_prev = 0.0
    for k, t in enumerate(times):
        _run_for(model, t-t_prev, rf_on=False, dnp_on=bool(sw['dnp'])); t_prev = t
        sid = group*len(times)+k
        try:
            work = snapshot_model(model)              # design on a copy; keep evolving the original
            out = design_from_model(work, mat, cfg, np.random.default_rng([seed, 7919, group, k]))
            samples.append(dict(out, sample_id=sid, material=name, p0=p0, events=events, group=group,
                                time_since_burn=t, state_seconds=state_seconds,
                                manipulation=manipulation_keyword(cfg)))
        except Exception as exc:
            failures.append(dict(sample_id=sid, group=group, time_since_burn=t,
                                 error=f'{type(exc).__name__}: {exc}', trace=traceback.format_exc()[-2000:]))
    return samples, failures


def _draw_wait(rng, spec, zero_probability):
    if rng.random() < zero_probability:
        return 0.0
    lo, hi = float(spec[0]), float(spec[1])
    if hi <= 0:
        return 0.0
    if lo > 0:
        return _loguniform(rng, lo, hi) if hi > lo else lo
    return _loguniform(rng, min(0.1, hi), hi)


def undershoot(powers, duration, ch: Dict, rng):
    """An imperfect version of an optimal program: scaled power, shortened, noisy profile.

    Only ever reduces total power and duration, so the result stays within the RF caps.
    """
    U = np.asarray(powers, float)
    if rng.random() < ch['exact_probability'] or U.sum() <= 0:
        return U.copy(), float(duration), dict(exact=True, power_scale=1.0, duration_scale=1.0, profile_noise=0.0)
    a = float(rng.uniform(*ch['power_scale'])); b = float(rng.uniform(*ch['duration_scale']))
    sigma = float(ch['profile_noise'])
    V = U*np.exp(sigma*rng.standard_normal(len(U))) if sigma > 0 else U.copy()
    if V.sum() > 0:
        V *= U.sum()/V.sum()
    V = np.minimum(V, U.max())              # never above the program's own per-bin maximum
    V *= a
    return V, float(duration)*b, dict(exact=False, power_scale=a, duration_scale=b, profile_noise=sigma)


def apply_program(model, R, powers, duration, dnp_on, dt=None):
    """Run a synchronized program on the live model (optionally with a finer step)."""
    model.set_program(synchronized_program(R, powers, duration)); model.start_program(True)
    old = model.params.dt
    if dt and np.isfinite(dt):
        model.params.dt = min(old, float(dt))
    _run_for(model, duration, rf_on=True, dnp_on=dnp_on)
    model.params.dt = old
    model.stop_program(); model.params.rf_enabled = False


def make_chain(chain: int, seed: int, cfg: Dict, materials: Dict[str, MaterialConfig]) -> (List[Dict], List[Dict]):
    """Closed-loop mode: repeated (optimize -> apply imperfectly -> evolve) from one start.

    Round 0 starts from a Boltzmann state at P0 after the configured random history,
    followed by one wait. Round k > 0 starts from the state left by the imperfectly
    applied round k-1 program plus a wait. `time_since_burn` is the wait since the
    last RF. Samples get sample_id = chain * rounds + round, group = chain.
    """
    ch = cfg['chain']; K = int(ch['rounds'])
    rng = np.random.default_rng([seed, 104729, chain])
    name = cfg['materials'][int(rng.integers(len(cfg['materials'])))]
    mat = MaterialConfig.from_dict(materials[name].to_dict())
    p0 = float(ch['p0_values'][chain % len(ch['p0_values'])]) if ch['p0_values'] else float(rng.uniform(*cfg['p0_range']))
    mat.parameters.update(p0=p0, q0=None, rf_enabled=False, dnp_enabled=False)
    t0 = time.time()
    hist = dict(cfg['history'], wait_zero_probability=1.0)          # the chain wait follows instead
    model, events = generate_state(mat, hist, rng)
    R = model.Rplus
    state_seconds = time.time()-t0
    samples, failures = [], []
    for k in range(K):
        wait = _draw_wait(rng, ch['wait'], ch['wait_zero_probability'])
        _run_for(model, wait, rf_on=False, dnp_on=bool(ch['dnp']))
        events = events+[dict(kind='wait', duration=wait, dnp=bool(ch['dnp']))]
        sid = chain*K+k
        try:
            work = snapshot_model(model)
            out = design_from_model(work, mat, cfg, np.random.default_rng([seed, 104729, chain, k]))
        except Exception as exc:     # without a program the chain cannot continue
            failures.append(dict(sample_id=sid, group=chain, round=k,
                                 error=f'{type(exc).__name__}: {exc}', trace=traceback.format_exc()[-2000:]))
            break
        samples.append(dict(out, sample_id=sid, material=name, p0=p0, events=events, group=chain,
                            time_since_burn=wait, chain_round=k, state_seconds=state_seconds,
                            manipulation=manipulation_keyword(cfg)))
        if k == K-1:
            break
        U, T, info = undershoot(out['powers'], out['duration'], ch, rng)
        if not np.isfinite(T) or T <= 0 or U.sum() <= 0:
            T, info = 0.0, dict(info, skipped=True)
        else:
            apply_program(model, R, U, T, dnp_on=bool(cfg['design']['dnp_during_pulse']), dt=out['playback_dt'])
        events = events+[dict(kind='applied_design', round=k, total_power_U=float(U.sum()), duration=T,
                              optimal_total_power_U=float(np.sum(out['powers'])),
                              optimal_duration=float(out['duration']), **info)]
    return samples, failures


def snapshot_model(model):
    return PopulationSnapshot.capture(model).make_model()


# --------------------------------------------------------------------------- shards
def shard_path(out: Path, start: int) -> Path:
    return out/f'shard_{start:08d}.npz'


def write_shard(path: Path, samples: List[Dict], store: Dict):
    arrays = dict(
        sample_id=np.array([s['sample_id'] for s in samples], dtype=np.int64),
        material=np.array([s['material'] for s in samples]),
        p0=np.array([s['p0'] for s in samples]),
        state_P=np.array([s['state_P'] for s in samples]), state_Q=np.array([s['state_Q'] for s in samples]),
        spectrum=np.stack([s['spectrum'] for s in samples]),
        powers=np.stack([s['powers'] for s in samples]),
        duration=np.array([s['duration'] for s in samples]),
        final_P=np.array([s['final_P'] for s in samples]), final_Q=np.array([s['final_Q'] for s in samples]),
        delta_Q=np.array([s['delta_Q'] for s in samples]), no_rf_Q=np.array([s['no_rf_Q'] for s in samples]),
        final_spectrum=np.stack([s['final_spectrum'] for s in samples]),
        status=np.array([s['status'] for s in samples]),
        manipulation=np.array([s.get('manipulation', 'ssrf') for s in samples]),
        playback_dt=np.array([s['playback_dt'] for s in samples]),
        state_seconds=np.array([s['state_seconds'] for s in samples]),
        design_seconds=np.array([s['design_seconds'] for s in samples]),
        events_json=np.array([json.dumps(s['events']) for s in samples]),
        group=np.array([s.get('group', s['sample_id']) for s in samples], dtype=np.int64),
        time_since_burn=np.array([s.get('time_since_burn', float('nan')) for s in samples]),
        chain_round=np.array([s.get('chain_round', -1) for s in samples], dtype=np.int64))
    if 'post_spectra' in samples[0]:
        for k in ('post_times', 'post_spectra', 'post_P', 'post_Q'):
            arrays[k] = np.stack([s[k] for s in samples])
    if store.get('branches', True):
        arrays['spectrum_plus'] = np.stack([s['spectrum_plus'] for s in samples])
        arrays['spectrum_minus'] = np.stack([s['spectrum_minus'] for s in samples])
    if store.get('populations', True):
        arrays['populations'] = np.stack([s['populations'] for s in samples])
    framed = [s for s in samples if 'pulse_spectra' in s] if store.get('pulse_frames') else []
    if framed:
        arrays['pulse_spectra'] = np.concatenate([s['pulse_spectra'] for s in framed])
        arrays['pulse_step'] = np.concatenate([s['pulse_step'] for s in framed])
        arrays['P'] = np.concatenate([s['P'] for s in framed])
        arrays['Q'] = np.concatenate([s['Q'] for s in framed])
        arrays['pulse_frame_sample_id'] = np.concatenate(
            [np.full(len(s['pulse_step']), s['sample_id'], dtype=np.int64) for s in framed])
        frames_dir = path.parent/'frames'
        frames_dir.mkdir(parents=True, exist_ok=True)
        for s in framed:
            np.savez_compressed(frames_dir/f'sample_{int(s["sample_id"]):08d}.npz',
                                step=s['pulse_step'], spectrum=s['pulse_spectra'],
                                P=s['P'], Q=s['Q'])
    tmp = path.with_name(path.name+'.tmp.npz')
    np.savez_compressed(tmp, **arrays)
    tmp.replace(path)   # atomic: a shard either exists completely or not at all


_WORKER_MATERIALS: Optional[Dict[str, MaterialConfig]] = None


def init_worker(cfg: Dict):
    """Load materials once per process (Pool initializer)."""
    global _WORKER_MATERIALS
    _WORKER_MATERIALS = {n: MaterialConfig.load(material_path(n)) for n in set(cfg['materials'])}


def run_block(args):
    """Worker entry point: generate samples [start, stop) and write one shard."""
    out, start, stop, seed, cfg = args
    out = Path(out); path = shard_path(out, start)
    if path.exists():
        return dict(start=start, written=0, skipped=True, failures=[])
    materials = _WORKER_MATERIALS or {n: MaterialConfig.load(material_path(n)) for n in set(cfg['materials'])}
    samples, failures = [], []
    t_gen = time.perf_counter()
    if cfg.get('sweep') or cfg.get('chain'):   # a block is a range of groups / chains
        make = make_chain if cfg.get('chain') else make_sweep_group
        for g in range(start, stop):
            s_, f_ = make(g, seed, cfg, materials)
            samples += s_; failures += f_
    else:
        modes = target_modes(cfg)
        n_modes = len(modes)
        for event_id in range(start//n_modes, (stop+n_modes-1)//n_modes):
            try:
                for row in make_event(event_id, seed, cfg, materials):
                    if start <= row['sample_id'] < stop:
                        samples.append(row)
            except Exception as exc:   # record and continue; deterministic seeds allow re-running one id
                failures.append(dict(sample_id=event_id*n_modes, error=f'{type(exc).__name__}: {exc}',
                                     trace=traceback.format_exc()[-2000:]))
    generate_seconds = time.perf_counter() - t_gen
    if samples:
        write_shard(path, samples, cfg['store'])
    return dict(start=start, written=len(samples), skipped=False, failures=failures,
                generate_seconds=generate_seconds,
                mean_design_seconds=float(np.mean([s['design_seconds'] for s in samples])) if samples else None)


def write_manifest(out: Path, cfg: Dict, seed: int, n_samples: int, shard_size: int):
    materials = {n: MaterialConfig.load(material_path(n)) for n in set(cfg['materials'])}
    grids = {n: (m.parameters['n_bins'], m.parameters['r_min'], m.parameters['r_max']) for n, m in materials.items()}
    if len(set(grids.values())) != 1:
        raise ValueError(f'All materials in one dataset must share a frequency grid; got {grids}')
    n, lo, hi = next(iter(grids.values()))
    manifest = dict(
        schema=SCHEMA, created=time.strftime('%Y-%m-%dT%H:%M:%S'), seed=seed, n_samples=n_samples,
        shard_size=shard_size, config=cfg, optimizer_preset=OPTIMIZER_PRESETS[cfg['design']['preset']],
        grid=dict(n_bins=n, r_min=lo, r_max=hi, R=np.linspace(lo, hi, n).tolist()),
        materials={k: v.to_dict() for k, v in materials.items()},
        fields={
            'spectrum': 'input: total signal I+ + I- at the manipulated/evolved state (n_bins)',
            'spectrum_plus/minus': 'input (optional): the two branch signals separately',
            'populations': 'input (optional): level populations (n_bins, 3), order +1, 0, -1',
            'state_P, state_Q': 'polarizations of the input state',
            'powers': 'target: per-bin RF command U_j of the optimal synchronized program (n_bins)',
            'duration': 'target: common pulse duration T (simulation time units)',
            'final_P, final_Q, delta_Q': 'outcome of the target program (predicted by the model)',
            'no_rf_Q': 'Q at the same endpoint with no RF (control)',
            'final_spectrum': 'total signal after the target program',
            'status': 'optimizer status (completed / needs_finer_time_step / ...), or state_only when --states-only',
            'manipulation': 'target kind: ssrf (optimized RF), afp_profile (Q<0 AFP), or states_only',
            'playback_dt': 'validated integration step for replaying the target',
            'events_json': 'the random history that produced the input state',
            'post_times, post_spectra, post_P, post_Q': 'optional: free evolution after the target pulse '
                                                       '(steps x n_bins spectra and their P, Q)',
            'pulse_spectra, pulse_step, P, Q, pulse_frame_sample_id':
                'optional (--pulse-frames): total spectrum and polarizations P, Q at every integrator '
                'dt during the optimal pulse (flattened over samples; step is 0,1,2,…). Sidecar '
                'frames/sample_XXXXXXXX.npz uses the same names: step, spectrum, P, Q. '
                'Frame P/Q at step 0 match state_P/state_Q; at the last step they match final_P/final_Q.',
            'material, p0': 'material name and starting Boltzmann P',
            'group': 'shared input-event id (dual ssRF+AFP); sweep: (P0, history); chain: chain index',
            'time_since_burn': 'sweep mode: evolution time since the burn history; chain mode: time since the last '
                               'applied RF (NaN in random mode)',
            'chain_round': 'chain mode: optimization round within the chain (-1 otherwise); group = chain index',
        })
    (out/'manifest.json').write_text(json.dumps(manifest, indent=1))
    return manifest


# Flattened over samples (Σ steps); must not be reindexed by per-sample argsort.
_PULSE_FRAME_KEYS = frozenset({'pulse_spectra', 'pulse_step', 'P', 'Q', 'pulse_frame_sample_id'})


def load_dataset(out: Path, fields: Optional[List[str]] = None) -> Dict[str, np.ndarray]:
    """Concatenate all shards (sorted by sample id)."""
    shards = sorted(Path(out).glob('shard_*.npz'))
    if not shards:
        raise FileNotFoundError(f'No shards in {out}')
    parts: Dict[str, list] = {}
    for p in shards:
        with np.load(p, allow_pickle=False) as z:
            for k in (fields or z.files):
                parts.setdefault(k, []).append(z[k])
    data = {k: np.concatenate(v) for k, v in parts.items()}
    order = np.argsort(data['sample_id']) if 'sample_id' in data else None
    if order is None:
        return data
    return {k: (v if k in _PULSE_FRAME_KEYS else v[order]) for k, v in data.items()}


def export_sample(out: Path, sample_id: int, program_path: Path, state_path: Optional[Path] = None):
    """Write a sample's target as a GUI-loadable program (and optionally its input state)."""
    manifest = json.loads((Path(out)/'manifest.json').read_text())
    data = load_dataset(out)
    idx = np.flatnonzero(data['sample_id'] == sample_id)
    if len(idx) == 0:
        raise KeyError(f'sample {sample_id} not found')
    i = int(idx[0]); R = np.array(manifest['grid']['R'])
    synchronized_program(R, data['powers'][i].astype(float), float(data['duration'][i])).save(program_path)
    if state_path is not None:
        if 'populations' not in data:
            raise ValueError('Dataset was generated without populations; cannot export the state')
        mat = MaterialConfig.from_dict(manifest['materials'][str(data['material'][i])])
        mat.parameters.update(p0=float(data['p0'][i]), q0=None)
        m = mat.make_model(preserve_state=False)
        m.n = data['populations'][i].astype(float)
        m.n *= m.mu[:, None]/m.n.sum(axis=1, keepdims=True)    # undo float32 rounding of packet mass
        PopulationSnapshot.capture(m).save(state_path)
    return i
