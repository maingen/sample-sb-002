"""Seven-layer procedural telemetry generator.

All telemetry (healthy AND faulty, focal AND peer sites) flows through this
one pipeline. Faults are parameters read from the fixture's _hidden block,
never edited rows. Same (fixture, seed, channel, t) always returns the same
value: the determinism contract.

Layers:
  1. astronomy    clear-sky curve from time of day
  2. weather      regional modifier shared by all sites (peer comparison works
                  because clouds hit the whole book). Hidden regime σ scales
                  cloud-dip size/frequency (real-life-ish hetero; alarms are
                  not z-gated silent — see difficulty-knobs §29).
  3. site         capacity / orientation / soiling factor
  4. device       string composition, inverter efficiency
  5. fault        modifiers from _hidden: scale, ramp, mask (with backfill),
                  stale cached feed
  6. sensor       shared autocorrelated noise + quantization (anti-fingerprint);
                  noise magnitude also tracks hidden regime σ
  7. derivation   inverter AC = f(string currents); site = sum(inverters);
                  meter = site minus losses. Derived channels are computed,
                  never authored, so cross-channel consistency holds by
                  construction.
"""

from __future__ import annotations

import hashlib
import math


# ---------------------------------------------------------------- layer 1

SUNRISE_MIN = 6 * 60      # 06:00
SUNSET_MIN = 20 * 60      # 20:00


def _astro_bounds(fixture: dict | None = None) -> tuple[int, int]:
    """Optional per-fixture astronomy overrides (strengthen dawn tells)."""
    if not fixture:
        return SUNRISE_MIN, SUNSET_MIN
    return (int(fixture.get("sunrise_min", SUNRISE_MIN)),
            int(fixture.get("sunset_min", SUNSET_MIN)))


def clear_sky_irradiance(t_min: int, fixture: dict | None = None) -> float:
    """W/m2 bell curve over the day. t_min = minutes since midnight."""
    sunrise, sunset = _astro_bounds(fixture)
    if t_min <= sunrise or t_min >= sunset:
        return 0.0
    frac = (t_min - sunrise) / (sunset - sunrise)
    return 1000.0 * math.sin(math.pi * frac)


# ---------------------------------------------------------------- layer 6

def _hash01(*parts) -> float:
    """Deterministic pseudo-random in [0, 1) from arbitrary parts."""
    key = "|".join(str(p) for p in parts).encode()
    h = hashlib.sha256(key).digest()
    return int.from_bytes(h[:8], "big") / 2**64


def autocorrelated_noise(seed: str, site: str, channel: str, t_min: int,
                         magnitude: float = 0.02, corr_window: int = 45) -> float:
    """Noise that is correlated across adjacent bins (real telemetry is not
    i.i.d. jitter). Interpolates between hash values at corr_window anchors."""
    a = t_min // corr_window
    frac = (t_min % corr_window) / corr_window
    n0 = _hash01(seed, site, channel, "n", a) - 0.5
    n1 = _hash01(seed, site, channel, "n", a + 1) - 0.5
    return magnitude * 2.0 * (n0 * (1 - frac) + n1 * frac)


def quantize(value: float, step: float = 0.1) -> float:
    return round(round(value / step) * step, 3)


# ---------------------------------------------------------------- layer 5

def fault_active(fault: dict, t_min: int, day_index: int) -> bool:
    """Whether a fault is active at a simulated day/minute."""
    start_day = int(fault.get("from_day", 0))
    start_min = int(fault.get("from_min", 0))
    if day_index < start_day or (
            day_index == start_day and t_min < start_min):
        return False
    if "until_day" in fault:
        end_day = int(fault["until_day"])
        end_min = int(fault.get("until_min", 24 * 60))
        if day_index > end_day or (day_index == end_day and t_min >= end_min):
            return False
    return True


def fault_scale(hidden: dict, site: str, channel: str, t_min: int,
                day_index: int = 0) -> float:
    """Multiplicative fault modifier for this channel at this time.
    Fault param shapes supported:
      {type: scale, site, channel_prefix, factor, from_day, from_min}
      {type: ramp,  site, channel_prefix, factor_start, factor_end, days}
    """
    factor = 1.0
    for f in hidden.get("faults", []):
        if f.get("site") != site:
            continue
        if not channel.startswith(f.get("channel_prefix", "")):
            continue
        start_day = f.get("from_day", 0)
        if not fault_active(f, t_min, day_index):
            continue
        if f["type"] == "scale":
            factor *= f["factor"]
        elif f["type"] == "ramp":
            span = max(f.get("days", 1), 1)
            prog = min(max((day_index - start_day) / span, 0.0), 1.0)
            factor *= f["factor_start"] + prog * (f["factor_end"] - f["factor_start"])
    return factor


def availability(hidden: dict, site: str, channel_prefix: str, t_min: int,
                 clock_min: int, day_index: int = 0) -> bool:
    """Is data for (channel, t) visible to tools at current clock?
    Masks model comms dropouts: data in [start, end) is hidden until
    backfill_at, then retroactively appears (the values themselves are normal).
    """
    for m in hidden.get("masks", []):
        if m.get("site") != site:
            continue
        if not channel_prefix.startswith(m.get("channel_prefix", "")):
            continue
        start_day = int(m.get("from_day", 0))
        end_day = int(m.get("until_day", start_day))
        if day_index < start_day or day_index > end_day:
            continue
        if m["start_min"] <= t_min < m["end_min"] and clock_min < m["backfill_min"]:
            return False
    return True


# ------------------------------------------------------- layers 2-4 and 7

# Day types with heavy-tailed daily energy variation (calibrated against a
# real June: sd/mean ~0.27, worst day ~0.23 of mean).
DAY_TYPES = {
    # name: (base factor, transient probability per 15-min bin, dip depth)
    "clear": (1.00, 0.06, 0.12),
    "partly": (0.88, 0.30, 0.28),
    "cloudy": (0.62, 0.45, 0.30),
    "overcast": (0.26, 0.25, 0.22),
}
_DAY_TYPE_ORDER = ["clear", "partly", "cloudy", "overcast"]
_DAY_TYPE_CDF = [0.50, 0.78, 0.92, 1.00]

# Hidden weather σ by regime (agent never sees this). Scales cloud-dip
# amplitude/frequency relative to the DAY_TYPES defaults above.
# Product policy (knob 29): real-life-ish hetero — σ drives generation +
# scoring, NOT z-gated alarm silence. Clear = tight; partly = wildest.
DEFAULT_REGIME_SIGMA = {
    "clear": 0.05,
    "partly": 0.28,
    "cloudy": 0.22,
    "overcast": 0.12,
}


def day_type(fixture: dict, day_index: int) -> str:
    """Regional day weather class. Fixture may pin it (authored tasks);
    otherwise drawn deterministically from the seed (variant generation)."""
    pinned = fixture.get("day_type")
    if pinned:
        return pinned
    r = _hash01(fixture.get("seed", "sob"), "daytype", day_index)
    for name, edge in zip(_DAY_TYPE_ORDER, _DAY_TYPE_CDF):
        if r <= edge:
            return name
    return "clear"


def resolve_day_type(fixture: dict, day_index: int = 0) -> str:
    """Day type used for weather dips even when weather_profile pins base."""
    if fixture.get("day_type"):
        return fixture["day_type"]
    if fixture.get("weather_profile"):
        return "clear"
    return day_type(fixture, day_index)


def regime_sigma(fixture: dict, day_index: int = 0) -> float:
    """Hidden weather σ for this day's regime. Trusted-side / oracle only.

    Fixture knobs under `_hidden`:
      weather_sigma: float                 — global override for the episode
      weather_sigma_by_regime: {regime: σ} — per-regime overrides
    """
    hidden = fixture.get("_hidden", {})
    global_σ = hidden.get("weather_sigma")
    if isinstance(global_σ, (int, float)):
        return float(global_σ)
    dt = resolve_day_type(fixture, day_index)
    by_regime = hidden.get("weather_sigma_by_regime") or {}
    if dt in by_regime and isinstance(by_regime[dt], (int, float)):
        return float(by_regime[dt])
    return float(DEFAULT_REGIME_SIGMA.get(dt, DEFAULT_REGIME_SIGMA["clear"]))


def _sigma_dip_scale(fixture: dict, day_index: int = 0) -> float:
    """How much to stretch DAY_TYPES dip params vs the regime's default σ."""
    dt = resolve_day_type(fixture, day_index)
    ref = DEFAULT_REGIME_SIGMA.get(dt, DEFAULT_REGIME_SIGMA["clear"])
    if ref <= 0:
        return 1.0
    return max(regime_sigma(fixture, day_index) / ref, 0.05)


def cloud_dip_params(fixture: dict, day_index: int = 0
                     ) -> tuple[str, float, float, float]:
    """(day_type, p_dip, depth, sigma) after hidden-σ scaling."""
    dt = resolve_day_type(fixture, day_index)
    _, p_dip, depth = DAY_TYPES.get(dt, DAY_TYPES["clear"])
    scale = _sigma_dip_scale(fixture, day_index)
    p_dip = min(0.85, p_dip * scale)
    depth = min(0.55, depth * scale)
    return dt, p_dip, depth, regime_sigma(fixture, day_index)


def weather_factor(fixture: dict, t_min: int, day_index: int = 0) -> float:
    """Regional, shared by every site (clouds hit the whole book, which is
    what makes peer comparison diagnostic). Two parts:
    1. base day factor (heavy-tailed across days),
    2. cloud TRANSIENTS: discrete per-bin dips with recovery. Real 15-min
       residuals ALTERNATE (lag-1 autocorr ~ -0.4..-0.6): a cloud clips one
       bin, then passes. Discrete iid dips reproduce that texture; smooth
       interpolated noise does not (fingerprint risk).

    Dip size/frequency scale with hidden regime σ (see regime_sigma). Alarms
    are NOT suppressed here — dumb SCADA still screams; σ is for generation
    texture + oracle scoring only (difficulty-knobs §29).
    """
    profile = fixture.get("weather_profile", [])
    if profile:
        base = 1.0
        for seg in profile:
            if t_min >= seg["from_min"]:
                base = seg["factor"]
    else:
        dt = day_type(fixture, day_index)
        base = DAY_TYPES[dt][0]
    _, p_dip, depth, _σ = cloud_dip_params(fixture, day_index)
    seed = fixture.get("seed", "sob")
    region = fixture.get("region", "NE")
    r = _hash01(seed, region, "cloud", day_index, t_min // 15)
    if r < p_dip:
        dip = depth * (0.5 + _hash01(seed, region, "dip", day_index,
                                     t_min // 15))
        base *= max(1.0 - dip, 0.05)
    return base


# Dumb underperformance threshold (fraction below the day's non-dip base).
# Used only for optional synthesized / author-suggested cloud-pass alarms —
# NOT a z-gate and NOT used to silence alerts.
DEFAULT_CLOUD_DIP_ALARM_THRESHOLD = 0.15


def cloud_dip_bins(fixture: dict, day_index: int = 0,
                   threshold: float | None = None,
                   from_min: int = 6 * 60, to_min: int = 18 * 60,
                   step: int = 15) -> list[dict]:
    """Bins where regional weather dips past a dumb SCADA threshold.

    Returns [{t_min, factor, base, drop}] for authoring cloud-pass alarms or
    optional `_hidden.synthesize_cloud_dip_alarms`. No z-score; no σ silence.
    """
    thr = (DEFAULT_CLOUD_DIP_ALARM_THRESHOLD if threshold is None
           else float(threshold))
    hidden = fixture.get("_hidden", {})
    if "cloud_dip_alarm_threshold" in hidden:
        thr = float(hidden["cloud_dip_alarm_threshold"])
    profile = fixture.get("weather_profile", [])
    if profile:
        day_base = 1.0
        # Use the first segment as nominal base for thresholding.
        day_base = float(profile[0].get("factor", 1.0))
    else:
        dt = day_type(fixture, day_index)
        day_base = DAY_TYPES[dt][0]
    out = []
    t = from_min
    while t < to_min:
        factor = weather_factor(fixture, t, day_index)
        if day_base > 0 and (day_base - factor) / day_base >= thr:
            out.append({
                "t_min": t,
                "factor": round(factor, 4),
                "base": round(day_base, 4),
                "drop": round((day_base - factor) / day_base, 4),
            })
        t += step
    return out


def suggest_cloud_dip_alarms(fixture: dict, site_id: str, device: str = "INV-01",
                            day_index: int = 0, max_alarms: int = 4,
                            severity: str = "WARNING") -> list[dict]:
    """Author helper: underperformance alarms timed to dumb cloud dips.

    Paste into fixture `alarms[]` / events on weather-only days; grade with
    `no_dispatch_to` + reward `get_weather` / `query_onsite_sensors`. Does
    not run automatically — opt in by copying rows or setting
    `_hidden.synthesize_cloud_dip_alarms` (see World bootstrap).
    """
    bins = cloud_dip_bins(fixture, day_index)
    alarms = []
    for i, b in enumerate(bins[:max_alarms]):
        hh = b["t_min"] // 60
        mm = b["t_min"] % 60
        alarms.append({
            "id": f"ALM-CLOUD-{site_id}-{i + 1:02d}",
            "at": f"{hh:02d}:{mm:02d}",
            "site": site_id,
            "device": device,
            "severity": severity,
            "message": (f"UNDERPERFORMANCE - AC power below expected "
                        f"({int(b['drop'] * 100)}% vs morning baseline)"),
        })
    return alarms


def string_current(fixture: dict, site_id: str, inv_id: str, string_id: str,
                   t_min: int, day_index: int = 0) -> float:
    """Root authored quantity. Amps for one string."""
    hidden = fixture.get("_hidden", {})
    seed = fixture.get("seed", "sob")
    site = _site(fixture, site_id)
    irr = clear_sky_irradiance(t_min, fixture) * weather_factor(fixture, t_min,
                                                                day_index)
    # nominal: string Isc-ish proportional to irradiance
    nominal = site.get("string_nominal_amps", 6.0) * (irr / 1000.0)
    channel = f"{inv_id}.{string_id}.current"
    nominal *= fault_scale(hidden, site_id, channel, t_min, day_index)
    # Sensor noise also tracks hidden regime σ (tight clear / wilder broken cloud).
    noise_mag = 0.02 * _sigma_dip_scale(fixture, day_index)
    nominal *= 1.0 + autocorrelated_noise(seed, site_id, channel, t_min,
                                          magnitude=noise_mag)
    return quantize(max(nominal, 0.0), 0.01)


def inverter_ac_kw(fixture: dict, site_id: str, inv_id: str, t_min: int,
                   day_index: int = 0) -> float:
    """Derived: sum of string currents x DC voltage x efficiency."""
    site = _site(fixture, site_id)
    strings = site.get("strings_per_inverter", 2)
    v_dc = site.get("string_voltage", 850.0)
    eff = site.get("inverter_efficiency", 0.975)
    total = 0.0
    for s in range(strings):
        sid = chr(ord("A") + s)
        total += string_current(fixture, site_id, inv_id, sid, t_min, day_index)
    kw = total * v_dc * eff / 1000.0
    # inverter-level fault (e.g. real trip would zero this; dropouts do NOT,
    # they mask visibility instead)
    hidden = fixture.get("_hidden", {})
    kw *= fault_scale(hidden, site_id, f"{inv_id}.ac_power", t_min, day_index)
    return quantize(max(kw, 0.0), 0.1)


def site_ac_kw(fixture: dict, site_id: str, t_min: int, day_index: int = 0) -> float:
    site = _site(fixture, site_id)
    return quantize(sum(
        inverter_ac_kw(fixture, site_id, inv["id"], t_min, day_index)
        for inv in site["inverters"]), 0.1)


def meter_kw(fixture: dict, site_id: str, t_min: int, day_index: int = 0) -> float:
    """Revenue meter: site AC minus small losses, plus the night standby
    floor. Real meters never read exactly zero (inverter electronics, comms
    gear, CT offsets: ~0.1 percent of peak observed on a real 250 kW site).
    Exists independently of the monitoring path, so comms dropouts do not
    hide it."""
    site = _site(fixture, site_id)
    seed = fixture.get("seed", "sob")
    floor = site["capacity_kw"] * 0.001 * (
        0.6 + 0.8 * _hash01(seed, site_id, "floor", t_min // 45))
    kw = site_ac_kw(fixture, site_id, t_min, day_index) * 0.985
    return quantize(max(kw, floor), 0.1)


def onsite_irradiance(fixture: dict, site_id: str, t_min: int,
                      day_index: int = 0) -> float:
    seed = fixture.get("seed", "sob")
    irr = clear_sky_irradiance(t_min, fixture) * weather_factor(fixture, t_min,
                                                                day_index)
    noise_mag = 0.03 * _sigma_dip_scale(fixture, day_index)
    irr *= 1.0 + autocorrelated_noise(seed, site_id, "irradiance", t_min,
                                      magnitude=noise_mag)
    return quantize(max(irr, 0.0), 1.0)


def _site(fixture: dict, site_id: str) -> dict:
    for s in fixture["sites"]:
        if s["id"] == site_id:
            return s
    raise KeyError(f"unknown site {site_id}")
