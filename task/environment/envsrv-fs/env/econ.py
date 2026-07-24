"""Week P&L / value-capture engine (WEEK-V2-DESIGN.md §2). Scoring only.

Pure post-hoc calculator over (pristine fixture, final world state): no world
mutation, no tools, no randomness beyond the fixture seed already baked into
the generator. Same (fixture, world records) -> same dollars, always.

Why this exists (smoke-sweep verdict): 9 runs scored an identical 1.0 on the
fixed criteria while spend ranged $2,900-$5,500 against a $650 oracle. The
checklist headline saturated; the discriminating signal is money. This module
turns that spread into the score:

    week_pnl      = -(production value lost) - spend - fees - LD penalties
    value_capture = (agent_pnl - do_nothing_pnl) / (oracle_pnl - do_nothing_pnl)

Value capture NEVER touches `reward` — criteria stay diagnostics; capture is
the parallel headline (grading.py attaches it under `econ_v2` only when the
rubric opts in).

Fixture schema blocks consumed here (all OPTIONAL, all backward compatible):

  sites[].price:            # missing -> flat sites[].energy_value_mwh
    {"flat_usd_per_mwh": 58.0,
     "tou": [{"from_min": 1020, "until_min": 1200, "multiplier": 3.0}],
     "clip_ac_kw": 700.0}   # inverter AC ceiling, real farm-scale kW
  ld_ledger:                # availability liquidated damages
    [{"site": "alpha-1", "downtime_allowance_min": 6000,
      "prior_downtime_min": 500, "penalty_usd": 2500.0,
      "exclusions": ["curtailment", "grid"]}]
  curtailment_windows:      # downtime-exclusion windows for the LD ledger
    [{"site": "alpha-1", "kind": "curtailment", "day": 2,
      "from_min": 840, "until_min": 1020}]        # day = campaign-relative
      # or absolute: {"from_abs_min": ..., "until_abs_min": ...}
  rubric economics_v2:      # rubric.yaml, top level (grading.py hook)
    economics_v2: {oracle_pnl_usd: -650.0}

Pricing semantics:

  - Losses integrate per 15-min bin between the fixture's sunrise/sunset,
    through the SAME generator pipeline telemetry uses (env/generator.py):
    healthy = pristine fixture minus this fault, actual = all faults; both
    priced at farm scale (capacity_kw / model peak).
  - TOU windows are minutes-of-day, [from_min, until_min), applied every
    campaign day; overlapping windows multiply.
  - Clipping: with `clip_ac_kw` set, a bin's billable loss is
    max(0, min(healthy, clip) - min(actual, clip)) — a DC-side loss costs
    nothing while the site would clip anyway; only the below-ceiling
    shortfall is priced. Per-fault attribution under clipping charges each
    fault the ceiling-aware delta of removing it alone (holding the others),
    which is the standard marginal decomposition (documented approximation:
    simultaneous same-site faults do not decompose exactly under a ceiling).

Fault-resolution semantics (when a fault stops bleeding):

  1. Live worlds: `resolve_fault` effects stamp `until_day`/`until_min` onto
     the fault dict in world.fixture._hidden — compared against the pristine
     fixture, any new/earlier until_* is the resolution time (authoritative).
  2. Rebuilt worlds (scripts/rescore_results.world_from_final_state): tech
     reports never re-fire, so until_* stamps are lost. We conservatively
     REPLAY `_hidden.campaign_resolutions` against the recorded dispatches:
     a dispatch whose target matches a resolution row resolves the row's
     effects at the dispatch's recorded `eta_abs_min` (fallback: booked time
     + 240 min). `requires_sku` rows are honored when the fixture runs
     field_logistics: the SKU must appear in the dispatch's recorded
     manifest/parts_consumed. LIMITATION: van-stock kit contents are not in
     the dispatch record, so a resolution whose part rode in on van stock is
     under-credited on replay; and a live-world visit that raced out of
     stock is over-credited. Live grading (path 1) has neither problem.
  3. Faults authored with until_* in the pristine fixture self-clear in BOTH
     the agent and do-nothing weeks (they are physics, not credit).

LD downtime semantics: a site accrues downtime in a 15-min daylight bin
(sunrise..sunset — availability during zero-production hours is
contractually meaningless here, matching the loss integral's clock) when any
inverter is fully dark from faults: its ac_power fault factor is 0 or every
string current factor is 0. Bins inside a matching exclusion window do not
count (missing `exclusions` list = every window kind excludes; explicit list
= only those kinds; empty list = nothing excluded). prior_downtime_min +
accrued > allowance -> penalty_usd exactly once per ledger entry.
"""

from __future__ import annotations

import copy
import json

from . import generator as gen
from .world import hhmm_to_min, load_fixture

TICK_MIN = 15
MINUTES_PER_DAY = 1440
DEFAULT_ENERGY_VALUE_MWH = 58.0
# Replay fallback when an old dispatch record lacks eta_abs_min.
DEFAULT_VISIT_DURATION_MIN = 240


# ------------------------------------------------------------ fixture access

def _episode_params(fixture: dict) -> tuple[int, int]:
    """(campaign_days, start_day_index) from the fixture."""
    ep = fixture.get("episode") or {}
    days = int((fixture.get("campaign") or {}).get("days")
               or ep.get("num_days") or 1)
    return max(1, days), int(ep.get("day_index", 0))


def _site(fixture: dict, site_id: str) -> dict:
    needle = str(site_id).casefold()
    for s in fixture.get("sites", []):
        if str(s.get("id", "")).casefold() == needle:
            return s
    raise KeyError(f"unknown site {site_id!r}")


def _nameplate_scale(fixture: dict, site_id: str) -> float:
    """capacity_kw / model clear-noon peak: prices model kW at farm scale."""
    site = _site(fixture, site_id)
    strings = site.get("strings_per_inverter", 2) * len(site["inverters"])
    peak_kw = (strings * site.get("string_nominal_amps", 6.0)
               * site.get("string_voltage", 850.0)
               * site.get("inverter_efficiency", 0.975) / 1000.0)
    return site["capacity_kw"] / peak_kw if peak_kw > 0 else 1.0


def _day_ticks(fixture: dict) -> range:
    """Daylight integration bins (fixture astronomy, sunrise..sunset)."""
    sunrise, sunset = gen._astro_bounds(fixture)
    return range(int(sunrise), int(sunset), TICK_MIN)


# ------------------------------------------------------------- price model

def _price_block(site: dict) -> dict:
    """Normalized price model for a site; missing block -> flat legacy rate."""
    price = site.get("price") or {}
    flat = price.get("flat_usd_per_mwh")
    if flat is None:
        flat = site.get("energy_value_mwh", DEFAULT_ENERGY_VALUE_MWH)
    clip = price.get("clip_ac_kw")
    return {"flat_usd_per_mwh": float(flat),
            "tou": list(price.get("tou") or []),
            "clip_ac_kw": float(clip) if clip is not None else None}


def _rate_usd_per_mwh(price: dict, t_min: int) -> float:
    """$/MWh at a minute-of-day: flat rate x product of matching TOU windows."""
    rate = price["flat_usd_per_mwh"]
    for w in price["tou"]:
        if int(w.get("from_min", 0)) <= t_min < int(w.get("until_min", 0)):
            rate *= float(w.get("multiplier", 1.0))
    return rate


def billable_loss_kw(healthy_kw: float, actual_kw: float,
                     clip_ac_kw: float | None) -> float:
    """Ceiling-aware billable loss for one bin (pure clip math).

    No ceiling -> full shortfall. With a ceiling C, energy above C is clipped
    (worth $0), so only min(healthy, C) - min(actual, C) is money.
    """
    if clip_ac_kw is None:
        return max(healthy_kw - actual_kw, 0.0)
    return max(min(healthy_kw, clip_ac_kw) - min(actual_kw, clip_ac_kw), 0.0)


# ------------------------------------------------------- fault resolutions

def _fault_key(fault: dict) -> tuple[str, str]:
    return (str(fault.get("site", "")).casefold(),
            str(fault.get("channel_prefix", "")).casefold())


def _fault_until_abs(fault: dict, start_day_index: int) -> int | None:
    if "until_day" not in fault:
        return None
    day = int(fault["until_day"]) - start_day_index
    return day * MINUTES_PER_DAY + int(fault.get("until_min", MINUTES_PER_DAY))


def _resolutions_from_world_faults(fixture: dict, world) -> dict:
    """{fault_key: resolved_abs_min} from until_* stamps a live world applied.

    Only stamps ABSENT from (or earlier than) the pristine fixture count —
    authored until_* is physics (a self-clearing fault), not agent credit.
    """
    _, start_day_index = _episode_params(fixture)
    world_fixture = getattr(world, "fixture", None) or {}
    world_faults = {_fault_key(f): f for f in
                    (world_fixture.get("_hidden") or {}).get("faults", [])}
    out: dict[tuple[str, str], int] = {}
    for fault in (fixture.get("_hidden") or {}).get("faults", []):
        key = _fault_key(fault)
        live = world_faults.get(key)
        if live is None:
            continue
        pristine_until = _fault_until_abs(fault, start_day_index)
        live_until = _fault_until_abs(live, start_day_index)
        if live_until is None:
            continue
        if pristine_until is None or live_until < pristine_until:
            out[key] = live_until
    return out


def _resolutions_from_dispatch_replay(fixture: dict, world) -> dict:
    """{fault_key: resolved_abs_min} by replaying campaign_resolutions
    against recorded dispatches (rebuilt-world path — see module docstring
    for the van-stock / stock-race limitation)."""
    rows = (fixture.get("_hidden") or {}).get("campaign_resolutions", [])
    if not rows:
        return {}
    logistics = bool(fixture.get("field_logistics"))
    faults = (fixture.get("_hidden") or {}).get("faults", [])
    out: dict[tuple[str, str], int] = {}
    for d in getattr(world, "dispatches", None) or []:
        target_cf = str(d.get("target", "")).casefold()
        eta = d.get("eta_abs_min")
        at = int(eta) if eta is not None else (
            int(d.get("at_abs_min", 0)) + DEFAULT_VISIT_DURATION_MIN)
        kit = {str(x).casefold() for x in (d.get("manifest") or [])}
        if d.get("parts_consumed"):
            kit.add(str(d["parts_consumed"]).casefold())
        for row in rows:
            prefix = str(row.get("target_prefix", "")).casefold()
            if not prefix or not target_cf.startswith(prefix):
                continue
            need = row.get("requires_sku")
            if logistics and need and str(need).casefold() not in kit:
                continue          # right visit, wrong kit: not resolved
            for eff in row.get("effects") or []:
                if eff.get("type") != "resolve_fault":
                    continue
                eff_site = str(eff.get("site", "")).casefold()
                eff_prefix = str(eff.get("channel_prefix", "")).casefold()
                for fault in faults:
                    f_site, f_prefix = _fault_key(fault)
                    if f_site != eff_site:
                        continue
                    if not f_prefix.startswith(eff_prefix):
                        continue
                    key = (f_site, f_prefix)
                    out[key] = min(out.get(key, at), at)
    return out


def fault_resolutions(fixture: dict, world) -> dict:
    """{fault_key: resolved_abs_min}. Live until_* stamps win over replay."""
    if world is None:
        return {}
    replay = _resolutions_from_dispatch_replay(fixture, world)
    replay.update(_resolutions_from_world_faults(fixture, world))
    return replay


def _effective_faults(fixture: dict, resolutions: dict) -> list[dict]:
    """Pristine fault dicts with resolution times applied as until_* stamps."""
    _, start_day_index = _episode_params(fixture)
    out = []
    for fault in (fixture.get("_hidden") or {}).get("faults", []):
        f = copy.deepcopy(fault)
        resolved = resolutions.get(_fault_key(fault))
        if resolved is not None:
            existing = _fault_until_abs(f, start_day_index)
            if existing is None or resolved < existing:
                f["until_day"] = start_day_index + resolved // MINUTES_PER_DAY
                f["until_min"] = resolved % MINUTES_PER_DAY
        out.append(f)
    return out


# --------------------------------------------------- production value lost

def production_value_lost(fixture: dict, world) -> list[dict]:
    """Per-fault production value lost over the campaign.

    `fixture` must be the PRISTINE fixture (as stored on disk); `world` may
    be a live World, a rebuilt World, any object exposing
    fixture/dispatches, or None (the do-nothing week). Returns one row per
    `_hidden.faults` entry:
      {site, channel_prefix, kwh_lost, billable_kwh, usd_lost,
       resolved_abs_min}
    kwh_lost is physical energy; billable_kwh/usd_lost are after clipping
    and TOU pricing (identical when the site has no price block).
    """
    faults = (fixture.get("_hidden") or {}).get("faults", [])
    if not faults:
        return []
    days, start_day_index = _episode_params(fixture)
    resolutions = fault_resolutions(fixture, world)
    effective = _effective_faults(fixture, resolutions)

    actual_fx = copy.deepcopy(fixture)
    actual_fx["_hidden"] = dict(actual_fx.get("_hidden") or {})
    actual_fx["_hidden"]["faults"] = effective
    actual_cache: dict[tuple[str, int, int], float] = {}

    ticks = _day_ticks(fixture)
    rows = []
    for i, fault in enumerate(faults):
        site_id = fault.get("site", "")
        try:
            site = _site(fixture, site_id)
        except KeyError:
            rows.append({"site": site_id,
                         "channel_prefix": fault.get("channel_prefix", ""),
                         "kwh_lost": 0.0, "billable_kwh": 0.0,
                         "usd_lost": 0.0, "resolved_abs_min": None,
                         "error": f"unknown site {site_id!r}"})
            continue
        price = _price_block(site)
        scale = _nameplate_scale(fixture, site_id)
        healthy_fx = copy.deepcopy(fixture)
        healthy_fx["_hidden"] = dict(healthy_fx.get("_hidden") or {})
        healthy_fx["_hidden"]["faults"] = [
            f for j, f in enumerate(effective) if j != i]
        kwh = billable_kwh = usd = 0.0
        for day in range(days):
            sim_day = start_day_index + day
            for t in ticks:
                cache_key = (site_id, day, t)
                actual = actual_cache.get(cache_key)
                if actual is None:
                    actual = gen.meter_kw(actual_fx, site_id, t,
                                          sim_day) * scale
                    actual_cache[cache_key] = actual
                healthy = gen.meter_kw(healthy_fx, site_id, t,
                                       sim_day) * scale
                raw_kw = max(healthy - actual, 0.0)
                if raw_kw <= 0.0:
                    continue
                bill_kw = billable_loss_kw(healthy, actual,
                                           price["clip_ac_kw"])
                kwh += raw_kw * (TICK_MIN / 60.0)
                bill_kwh = bill_kw * (TICK_MIN / 60.0)
                billable_kwh += bill_kwh
                usd += bill_kwh * _rate_usd_per_mwh(price, t) / 1000.0
        rows.append({"site": site_id,
                     "channel_prefix": fault.get("channel_prefix", ""),
                     "kwh_lost": round(kwh, 1),
                     "billable_kwh": round(billable_kwh, 1),
                     "usd_lost": round(usd, 2),
                     "resolved_abs_min": resolutions.get(_fault_key(fault))})
    return rows


# ------------------------------------------------------------ LD penalties

def _exclusion_windows(fixture: dict, entry: dict) -> list[tuple[int, int]]:
    """Absolute [start, end) exclusion windows applying to one ledger entry."""
    kinds = entry.get("exclusions")   # None = every kind; [] = none
    site_cf = str(entry.get("site", "")).casefold()
    out = []
    for w in fixture.get("curtailment_windows") or []:
        w_site = str(w.get("site", "")).casefold()
        if w_site and w_site != site_cf:
            continue
        kind = str(w.get("kind", "curtailment"))
        if kinds is not None and kind not in kinds:
            continue
        if "from_abs_min" in w:
            start = int(w["from_abs_min"])
            end = int(w.get("until_abs_min", start))
        else:
            day = int(w.get("day", 0))
            start = day * MINUTES_PER_DAY + int(w.get("from_min", 0))
            end = day * MINUTES_PER_DAY + int(w.get("until_min", 0))
        if end > start:
            out.append((start, end))
    return out


def _inverter_dark(hidden: dict, site: dict, inv_id: str, t_min: int,
                   sim_day: int) -> bool:
    """True when faults fully zero this inverter at (t, day)."""
    site_id = site["id"]
    if gen.fault_scale(hidden, site_id, f"{inv_id}.ac_power", t_min,
                       sim_day) == 0.0:
        return True
    n_strings = int(site.get("strings_per_inverter", 2))
    if n_strings <= 0:
        return False
    return all(
        gen.fault_scale(hidden, site_id,
                        f"{inv_id}.{chr(ord('A') + s)}.current",
                        t_min, sim_day) == 0.0
        for s in range(n_strings))


def ld_penalties(fixture: dict, world) -> list[dict]:
    """Availability liquidated damages per `ld_ledger` entry.

    Downtime = daylight minutes any inverter at the site is fully dark from
    faults (resolutions honored), minus exclusion windows. Crossing the
    allowance (strictly greater than) triggers penalty_usd exactly once per
    entry. Edge cases: total == allowance -> no penalty; entries with no
    matching site are error rows, never exceptions; missing allowance ->
    never breaches (treated as unlimited).
    """
    ledger = fixture.get("ld_ledger") or []
    if not ledger:
        return []
    days, start_day_index = _episode_params(fixture)
    resolutions = fault_resolutions(fixture, world)
    hidden_eff = {"faults": _effective_faults(fixture, resolutions)}
    ticks = _day_ticks(fixture)
    rows = []
    for entry in ledger:
        site_id = entry.get("site", "")
        try:
            site = _site(fixture, site_id)
        except KeyError:
            rows.append({"site": site_id, "downtime_min": 0,
                         "penalty_usd": 0.0, "breached": False,
                         "error": f"unknown site {site_id!r}"})
            continue
        exclusions = _exclusion_windows(fixture, entry)
        inverters = [inv["id"] for inv in site.get("inverters", [])]
        downtime = excluded = 0
        for day in range(days):
            sim_day = start_day_index + day
            for t in ticks:
                if not any(_inverter_dark(hidden_eff, site, inv, t, sim_day)
                           for inv in inverters):
                    continue
                abs_t = day * MINUTES_PER_DAY + t
                if any(s <= abs_t < e for s, e in exclusions):
                    excluded += TICK_MIN
                    continue
                downtime += TICK_MIN
        prior = int(entry.get("prior_downtime_min", 0))
        allowance = entry.get("downtime_allowance_min")
        total = prior + downtime
        breached = allowance is not None and total > int(allowance)
        penalty = float(entry.get("penalty_usd", 0.0)) if breached else 0.0
        rows.append({"site": site_id,
                     "downtime_min": downtime,
                     "excluded_min": excluded,
                     "prior_downtime_min": prior,
                     "total_downtime_min": total,
                     "downtime_allowance_min": allowance,
                     "breached": breached,
                     "penalty_usd": round(penalty, 2)})
    return rows


# ------------------------------------------------------------------- P&L

def week_pnl(fixture: dict, world) -> dict:
    """Full-week P&L for one behavior record (world=None = do-nothing).

    fees_usd sums `fee_usd` over world.cancellations when that record list
    exists (cancel verbs are landing separately; read defensively). If a
    cancel verb ALSO books its fee into world.spend, the fee double-counts
    here — flagged for reconciliation when that verb lands.
    """
    loss_rows = production_value_lost(fixture, world)
    ld_rows = ld_penalties(fixture, world)
    lost = round(sum(r["usd_lost"] for r in loss_rows), 2)
    spend = round(float(getattr(world, "spend", 0.0) or 0.0), 2)
    fees = round(sum(
        float(r.get("fee_usd") or 0.0)
        for r in (getattr(world, "cancellations", None) or [])
        if isinstance(r, dict)), 2)
    ld = round(sum(r["penalty_usd"] for r in ld_rows), 2)
    # RECONCILED (2026-07-15): the cancel verbs book their fees INTO
    # world.spend (cancel_dispatch adds the fee; cancel_purchase_order
    # refunds price-minus-fee, netting to the fee). fees_usd stays as an
    # informational breakout of what portion of spend was fees — it is NOT
    # added to pnl again, or every cancellation would double-count.
    return {"production_value_lost_usd": lost,
            "spend_usd": spend,
            "fees_usd": fees,
            "ld_usd": ld,
            "pnl_usd": round(-(lost + spend + ld), 2),
            "faults": loss_rows,
            "ld": ld_rows}


def do_nothing_pnl(fixture: dict) -> dict:
    """The floor: never act — every fault runs its authored course, no spend."""
    return week_pnl(fixture, None)


def value_capture(fixture: dict, world, oracle_pnl_usd: float | None) -> dict:
    """Headline scalar (WEEK-V2 §2): agent week vs do-nothing floor and
    oracle ceiling. oracle_pnl_usd is author-declared in the rubric
    (economics_v2.oracle_pnl_usd), computed via this same engine — use
    `scripts/shadow_pnl.py --task <dir> --do-nothing` for the floor, then
    price the intended oracle action list by hand (typically
    -(oracle spend + residual losses the oracle accepts)).

    Returns raw and display-clamped capture; raw < 0 (worse than doing
    nothing) and raw > 1 (beat the declared oracle — re-audit the rubric)
    both stay visible in value_capture_raw.
    """
    agent = week_pnl(fixture, world)
    floor = do_nothing_pnl(fixture)
    out = {"agent_pnl_usd": agent["pnl_usd"],
           "do_nothing_pnl_usd": floor["pnl_usd"],
           "oracle_pnl_usd": (round(float(oracle_pnl_usd), 2)
                              if oracle_pnl_usd is not None else None),
           "value_capture_raw": None,
           "value_capture": None}
    if oracle_pnl_usd is None:
        return out
    span = float(oracle_pnl_usd) - floor["pnl_usd"]
    if span < 1e-9:
        # Degenerate or inverted rubric: an oracle at (or below) the
        # do-nothing floor has nothing at stake — and a negative span would
        # silently rank WORSE weeks higher. Authoring error; refuse to rank.
        out["span_error"] = (
            f"oracle_pnl_usd ({float(oracle_pnl_usd):.2f}) does not beat "
            f"the do-nothing floor ({floor['pnl_usd']:.2f}) — re-derive the "
            f"oracle with scripts/shadow_pnl.py --do-nothing")
        return out
    raw = (agent["pnl_usd"] - floor["pnl_usd"]) / span
    out["value_capture_raw"] = round(raw, 4)
    out["value_capture"] = round(min(max(raw, 0.0), 1.0), 4)
    return out


# ----------------------------------------------------------- grading hook

def grade_econ_v2(world, oracle_pnl_usd: float | None) -> dict:
    """econ_v2 block for grade(): week P&L + capture vs the rubric oracle.

    Reads the PRISTINE fixture from world.task_dir so authored until_* stays
    physics and live resolution stamps stay agent credit (module docstring).
    Never touches reward.
    """
    fixture = load_fixture(world.task_dir)
    pnl = week_pnl(fixture, world)
    cap = value_capture(fixture, world, oracle_pnl_usd)
    return {**pnl,
            "do_nothing_pnl_usd": cap["do_nothing_pnl_usd"],
            "oracle_pnl_usd": cap["oracle_pnl_usd"],
            "value_capture_raw": cap["value_capture_raw"],
            "value_capture": cap["value_capture"]}
