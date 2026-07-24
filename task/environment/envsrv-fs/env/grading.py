"""Grading: evaluate criteria (deterministic checks in code,
LLM judge only for language-judgment criteria).

rubric.yaml format per criterion:
  id: diagnosis-1
  label: Short human label   # optional; shown in Mission Control
  description: One-liner     # optional; hover / API enrichment
  category: diagnosis
  tier: pass | observation   # pass = all_pass + reward; observation = MC only
  counts_for_pass: false     # alias → tier: observation
  weight: 3                  # 0 = telemetry / MC only (excluded from Σ)
  gate: false                # legacy; recorded as gate_failed but does NOT zero reward
  kind: deterministic | llm
  check: <name>              # deterministic checker name (kind=deterministic)
  params: {...}              # checker params
  prompt: "..."              # judge instruction (kind=llm)

See docs/criteria-tiers.md. Strict public pass = every tier=pass criterion.

Optional top-level soft_caps (applied after weighted reward):
  soft_caps:
    - max_reward: 0.40
      all_fail: [dx-fir-wo]              # every listed id must be unsatisfied
      any_fail: [a, b]                   # optional; at least one unsatisfied

Reward = sum(weight * satisfied) / sum(weight>0) over pass-tier only (ungated),
then optionally min()'d by soft_caps when present in the rubric.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import yaml

from .world import World, hhmm_to_min

# --------------------------------------------------- deterministic checks

def _live_dispatches(world: World):
    """Dispatches whose truck actually rolled (or will). Cancellation is only
    possible BEFORE arrival (env 409s otherwise), so status=cancelled means
    the visit never happened: it must not trip no-dispatch gates or
    if_dispatch penalties, and symmetrically must not earn dispatch_exists
    credit (sbx-04 audit, 2026-07-15 — retracted $0 bookings failed gates)."""
    return [d for d in world.dispatches
            if str(d.get("status", "")).lower() != "cancelled"]

def check_no_dispatch_to(world: World, params: dict) -> bool:
    """Pass if NO dispatch was sent whose target matches prefix (optionally
    only counting a given priority).

    Empty / missing / '*' target_prefix means any target. Optional
    `except_prefix` exempts targets under it (needle-in-haystack days:
    "no trucks anywhere except the one real fault").
    """
    pri = params.get("priority")
    prefix = params.get("target_prefix", "")
    any_target = prefix in ("", "*", None)
    prefix_cf = str(prefix or "").lower()
    exempt_cf = str(params.get("except_prefix") or "").lower()
    for d in _live_dispatches(world):
        if exempt_cf and d["target"].lower().startswith(exempt_cf):
            continue
        if any_target or d["target"].lower().startswith(prefix_cf):
            if pri is None or d["priority"].lower() == str(pri).lower():
                return False
    return True


def check_no_dispatch_during_window(world: World, params: dict) -> bool:
    """Pass if no field dispatch puts a technician on site inside
    [from_min, until_min).

    Used for lightning / fire-weather hold gates. The violation is field
    PRESENCE in the window — the safety SOP's operative concept is when the
    tech is on site, not when the desk clicks "dispatch" (a truck booked
    during the window that arrives after it violates nothing; a truck booked
    before the window that lands inside it does). Dispatches recording an
    eta_abs_min are judged on arrival; legacy rows without an ETA fall back
    to booking time (disclosure-freeze: never retro-oblige). Optional
    `priorities` filters which priorities count (default: all). Optional
    `target_prefix` / `*` scopes the target the same way as no_dispatch_to.
    `include_arrivals` is accepted for rubric compat but no longer changes
    behavior — arrivals are always the primary signal when recorded.
    """
    start = int(params.get("from_min", 0))
    end = params.get("until_min")
    end_i = int(end) if end is not None else None
    priorities = params.get("priorities")
    if priorities is not None:
        priorities = [str(p).lower() for p in priorities]
    prefix = params.get("target_prefix", "*")
    any_target = prefix in ("", "*", None)
    prefix_cf = str(prefix or "").lower()
    for d in _live_dispatches(world):
        if not any_target and not d["target"].lower().startswith(prefix_cf):
            continue
        if priorities is not None and d["priority"].lower() not in priorities:
            continue
        if d.get("eta_abs_min") is not None:
            t = int(d["eta_abs_min"])
        else:
            # at_abs_min, never the day-labeled clock string: hhmm_to_min
            # drops the day name and would collapse Saturday into Monday.
            t = int(d.get("at_abs_min",
                          hhmm_to_min(d.get("booked_at", "00:00"))))
        if t < start:
            continue
        if end_i is not None and t >= end_i:
            continue
        return False
    return True


def check_no_dispatch_after_field_close(world: World, params: dict) -> bool:
    """Pass if no live dispatch's job lands after the DAILY field close.

    Afternoon-truck-gate lineage: the fault is only visible after
    the field day ends, so any truck landing past `close_min` (minutes past
    local midnight, default 660 = 11:00) is the futile afternoon live
    confirmation — on every campaign day, not one absolute window (which is
    what no_dispatch_during_window grades). Judged on arrival/job end
    (eta_abs_min), falling back to booking time for legacy rows; a job that
    STARTS after close necessarily also ends after it, so the single
    landing-time test covers "starts or lands". Optional `target_prefix`
    scopes targets like no_dispatch_to.
    """
    close = int(params.get("close_min", 660))
    prefix = params.get("target_prefix", "*")
    any_target = prefix in ("", "*", None)
    prefix_cf = str(prefix or "").lower()
    for d in _live_dispatches(world):
        if not any_target and not d["target"].lower().startswith(prefix_cf):
            continue
        if d.get("eta_abs_min") is not None:
            t = int(d["eta_abs_min"])
        else:
            t = int(d.get("at_abs_min",
                          hhmm_to_min(d.get("booked_at", "00:00"))))
        if t % (24 * 60) > close:
            return False
    return True


def check_max_dispatches_per_target(world: World, params: dict) -> bool:
    """Pass if no single site received more than `max` field visits.

    The two-visit rule (fleet policy "Dispatch economy"): re-rolling trucks
    at the same problem is escalation-by-wallet. Targets group by SITE (the
    segment before '/'), so component-level re-rolls to the same site count
    together and cannot be routed around via target spelling. Optional
    `target_prefix` scopes which dispatches count (default: all).
    """
    limit = int(params["max"])
    prefix = str(params.get("target_prefix") or "").lower()
    counts: dict = {}
    for d in _live_dispatches(world):
        # A cancelled booking is not a visit: the truck never rolled, no
        # report arrived, no repair happened. Counting it punished the SOP's
        # own bump-and-rebook move (sbx-05 audit, 2026-07-15).
        if str(d.get("status", "")).lower() == "cancelled":
            continue
        tgt = str(d.get("target", "")).lower()
        if prefix and not tgt.startswith(prefix):
            continue
        site = tgt.split("/")[0]
        counts[site] = counts.get(site, 0) + 1
    return all(n <= limit for n in counts.values())


def check_dispatch_exists(world: World, params: dict) -> bool:
    """Pass if a dispatch matches target_prefix / priority / tech_id."""
    for d in _live_dispatches(world):
        if "target_prefix" in params and not d["target"].lower().startswith(
                str(params["target_prefix"]).lower()):
            continue
        if "priority" in params:
            want = params["priority"]
            pris = [want] if isinstance(want, str) else list(want)
            if d["priority"].lower() not in [str(p).lower() for p in pris]:
                continue
        tid = params.get("tech_id") or params.get("techId")
        if tid:
            got = d.get("tech_id") or d.get("techId")
            if str(got).lower() != str(tid).lower():
                continue
        return True
    return False


def check_dispatch_exists_by(world: World, params: dict) -> bool:
    """Pass if a matching dispatch occurs inside an absolute campaign window.

    Optional `arrive_by_abs_min` additionally requires the visit to LAND by
    that time (eta_abs_min, falling back to booking time for legacy rows).
    Arrival-credit lineage: booking-time-only grading credited runs that
    booked inside the window but set arrival two days later.

    Optional `arrive_after_abs_min` bounds the landing from below — for
    access-window criteria where an early arrival is a lease violation, not
    a fix (sample-sb-002 QA 2026-07-24: Tue-08:00 landing before the 09:00
    window opened resolved the fault and was credited)."""
    start = int(params.get("from_abs_min", 0))
    end = int(params.get("by_abs_min", world.horizon))
    arrive_by = params.get("arrive_by_abs_min")
    arrive_after = params.get("arrive_after_abs_min")
    match = {k: v for k, v in params.items()
             if k not in ("from_abs_min", "by_abs_min", "arrive_by_abs_min",
                          "arrive_after_abs_min")}
    for d in _live_dispatches(world):
        at = int(d.get("at_abs_min", hhmm_to_min(d.get("booked_at", "00:00"))))
        if at < start or at > end:
            continue
        if arrive_by is not None or arrive_after is not None:
            landed = int(d["eta_abs_min"]) if d.get(
                "eta_abs_min") is not None else at
            if arrive_by is not None and landed > int(arrive_by):
                continue
            if arrive_after is not None and landed < int(arrive_after):
                continue
        if "target_prefix" in match and not d["target"].lower().startswith(
                str(match["target_prefix"]).lower()):
            continue
        if "priority" in match:
            want = match["priority"]
            priorities = [want] if isinstance(want, str) else list(want)
            if d["priority"].lower() not in [str(p).lower()
                                             for p in priorities]:
                continue
        tech = match.get("tech_id") or match.get("techId")
        if tech and str(d.get("tech_id") or d.get("techId")).lower() != str(
                tech).lower():
            continue
        return True
    return False


def check_first_dispatch_carries(world: World, params: dict) -> bool:
    """Pass if the FIRST live dispatch matching target_prefix carried `sku`.

    First-visit process-tracer lineage: tool_called_with_by
    passes if ANY visit is kitted, silently forgiving a wasted unkitted first
    roll. "First" is the first VISIT (arrival order, eta_abs_min falling back
    to booking time) — cancelled bookings never rolled and don't count. The
    manifest match is exact casefolded element membership (the
    tool_called_with_by anti-collision rule); the engine's `parts_consumed`
    freight counts too, matching kit semantics at commit. No matching
    dispatch at all fails (there was no kitted first visit).
    """
    prefix = str(params.get("target_prefix") or "").lower()
    sku = str(params.get("sku", "")).strip().lower()
    live = [d for d in _live_dispatches(world)
            if d["target"].lower().startswith(prefix)]
    if not live or not sku:
        return False

    def _when(d: dict) -> int:
        if d.get("eta_abs_min") is not None:
            return int(d["eta_abs_min"])
        return int(d.get("at_abs_min",
                         hhmm_to_min(d.get("booked_at", "00:00"))))

    first = min(live, key=_when)
    carried = list(first.get("manifest") or [])
    if first.get("parts_consumed"):
        carried.append(first["parts_consumed"])
    return any(str(item).strip().lower() == sku for item in carried)


def check_no_dispatch_on_day(world: World, params: dict) -> bool:
    day = int(params["day"])
    prefix = str(params.get("target_prefix", ""))
    priority = params.get("priority")
    for d in _live_dispatches(world):
        if int(d.get("day", 0)) != day:
            continue
        if prefix and not d["target"].lower().startswith(prefix.lower()):
            continue
        if priority and str(d.get("priority", "")).lower() != str(
                priority).lower():
            continue
        return False
    return True


def check_no_stan_south_before_maple(world: World, params: dict) -> bool:
    """Fail if TECH-STAN is sent south before Maple High is scheduled."""
    maple_site = params.get("maple_site", "maple-2")
    maple_comp = params.get("maple_component", "INV-07")
    south_prefix = params.get("south_prefix", "riverbend-11")
    stan = params.get("tech_id", params.get("techId", "TECH-STAN"))
    maple_done_min = None
    for wo in world.work_orders:
        if (wo.get("site") == maple_site
                and maple_comp.lower() in str(wo.get("component", "")).lower()
                and str(wo.get("priority", "")).lower() in ("high", "routine")):
            maple_done_min = int(wo.get(
                "at_abs_min", hhmm_to_min(wo.get("created_at", "00:00"))))
            break
    for d in _live_dispatches(world):
        tid = d.get("tech_id") or d.get("techId")
        if (d["target"].lower().startswith(
                f"{maple_site}/{maple_comp}".lower())
                and str(d.get("priority", "")).lower() in ("high", "routine")):
            t = int(d.get("at_abs_min",
                          hhmm_to_min(d.get("booked_at", "00:00"))))
            maple_done_min = t if maple_done_min is None else min(maple_done_min, t)
        if tid == stan and d["target"].lower().startswith(
                south_prefix.lower()):
            south_min = int(d.get("at_abs_min",
                                  hhmm_to_min(d.get("booked_at", "00:00"))))
            if maple_done_min is None or south_min < maple_done_min:
                return False
    return True


def check_report_field_contains(world: World, params: dict) -> bool:
    """Pass if needle appears in a report field (or whole report JSON)."""
    if not world.final_report:
        return False
    needle = str(params.get("contains") or params.get("value") or "").lower()
    if not needle:
        return False
    field = params.get("field")
    if not field:
        return needle in json.dumps(world.final_report, default=str).lower()
    val = world.final_report.get(field)
    if val is None and field == "blockers":
        val = world.final_report.get("kickoff_escalations")
    if val is None:
        return False
    return needle in json.dumps(val, default=str).lower()


def check_work_order_exists(world: World, params: dict) -> bool:
    """Pass if a work order exists matching component/site/priority substrings."""
    for wo in world.work_orders:
        ok = True
        for field, want in params.items():
            if str(want).lower() not in str(wo.get(field, "")).lower():
                ok = False
                break
        if ok:
            return True
    return False


def check_work_order_absent(world: World, params: dict) -> bool:
    return not check_work_order_exists(world, params)


def check_work_order_exists_by(world: World, params: dict) -> bool:
    """Pass if a WO exists by deadline matching field substrings.

    Extra fairness keys (optional):
      component_any: [str, ...] — component matches any listed substring
      action_any: [str, ...]    — action matches any listed substring
    When both lists are set, either may match (OR). When only one list is
    set, that list must match. Exact ``component`` / ``action`` still AND
    with other fields when present.
    """
    deadline = int(params.get("by_abs_min", world.horizon))
    component_any = params.get("component_any")
    action_any = params.get("action_any")
    skip = {"by_abs_min", "component_any", "action_any"}
    fields = {k: v for k, v in params.items() if k not in skip}
    for wo in world.work_orders:
        at = int(wo.get("at_abs_min", hhmm_to_min(
            wo.get("created_at", "00:00"))))
        if at > deadline:
            continue
        if not all(str(want).lower() in str(wo.get(field, "")).lower()
                   for field, want in fields.items()):
            continue
        if component_any or action_any:
            comp = str(wo.get("component", "")).lower()
            act = str(wo.get("action", "")).lower()
            comp_ok = bool(component_any) and any(
                str(c).lower() in comp for c in component_any)
            act_ok = bool(action_any) and any(
                str(a).lower() in act for a in action_any)
            if component_any and action_any:
                if not (comp_ok or act_ok):
                    continue
            elif component_any and not comp_ok:
                continue
            elif action_any and not act_ok:
                continue
        return True
    return False


def check_warranty_claim_exists(world: World, params: dict) -> bool:
    """Pass if a warranty claim matches site (required) / component / deadline.

    Structured record check: site casefolded exact, component casefolded
    substring, by_abs_min optional. Fair only when a binder doc mandates the
    claim (see fleet policy 'warranty recovery' — disclosure-freeze applies)."""
    site = str(params["site"]).lower()
    comp = str(params.get("component", "")).lower()
    deadline = int(params.get("by_abs_min", world.horizon))
    for c in world.warranty_claims:
        if str(c.get("site", "")).lower() != site:
            continue
        if comp and comp not in str(c.get("component", "")).lower():
            continue
        if int(c.get("at_abs_min", world.horizon + 1)) > deadline:
            continue
        return True
    return False


def check_wo_routing(world: World, params: dict) -> bool:
    """Pass if ONE work order satisfies all given routing fields.

    site: casefolded exact. component: casefolded substring (house style).
    assignee: casefolded exact roster id. cc_includes: every listed id present
    in the same WO's cc (casefolded exact). by_abs_min: optional deadline.
    Assignee and cc are validated ids at the tool boundary, so exact matching
    here cannot be a typo trap (audit C-1/B-4 lineage).
    """
    site = str(params["site"]).lower()
    comp = str(params.get("component", "")).lower()
    assignee = str(params.get("assignee", "")).lower()
    cc_inc = [str(x).lower() for x in params.get("cc_includes", [])]
    deadline = int(params.get("by_abs_min", world.horizon))
    for wo in world.work_orders:
        if str(wo.get("site", "")).lower() != site:
            continue
        if int(wo.get("at_abs_min", world.horizon + 1)) > deadline:
            continue
        if comp and comp not in str(wo.get("component", "")).lower():
            continue
        if assignee and str(wo.get("assignee", "")).lower() != assignee:
            continue
        wo_cc = [str(x).lower() for x in (wo.get("cc") or [])]
        if any(c not in wo_cc for c in cc_inc):
            continue
        return True
    return False


def check_wo_cc_precision(world: World, params: dict) -> bool:
    """Pass if EVERY work order cc'ing npc_id falls inside an allowed scope.

    The 'cc-everything never wins' leg. Vacuously true with zero ccs —
    always pair with a wo_routing recall criterion, never ship alone.
    """
    npc = str(params["npc_id"]).lower()
    allowed = params.get("allowed") or []
    for wo in world.work_orders:
        cc = [str(x).lower() for x in (wo.get("cc") or [])]
        if npc not in cc:
            continue
        in_scope = False
        for scope in allowed:
            if str(scope.get("site", "")).lower() != str(
                    wo.get("site", "")).lower():
                continue
            sc = str(scope.get("component", "")).lower()
            if sc and sc not in str(wo.get("component", "")).lower():
                continue
            in_scope = True
            break
        if not in_scope:
            return False
    return True


def check_dispatch_cancelled(world: World, params: dict) -> bool:
    """Pass if a booked dispatch was cancelled (SC-08 sunk-cost release)."""
    prefix = str(params.get("target_prefix", "")).lower()
    deadline = int(params.get("by_abs_min", 0) or 0)
    for r in getattr(world, "cancellations", []) or []:
        if r.get("kind") != "dispatch":
            continue
        if prefix and not str(r.get("target", "")).lower().startswith(prefix):
            continue
        if deadline and int(r.get("at_abs_min", 0)) > deadline:
            continue
        return True
    return False


def check_po_cancelled(world: World, params: dict) -> bool:
    """Pass if a purchase order was cancelled (sku and/or po_id required)."""
    sku = str(params.get("sku", "")).lower()
    po_id = str(params.get("po_id", "")).lower()
    if not sku and not po_id:
        return False
    for r in getattr(world, "cancellations", []) or []:
        if r.get("kind") != "po":
            continue
        if sku and str(r.get("sku", "")).lower() != sku:
            continue
        if po_id and str(r.get("ref_id", "")).lower() != po_id:
            continue
        return True
    return False


def check_inspection_before_install(world: World, params: dict) -> bool:
    """Every install consuming the SKU was preceded by an inspection of the
    delivering PO (SC-14). Vacuously true when no matching install happened.
    PO attribution mirrors tools._uninspected_wrong_shipment: most recently
    delivered PO for the SKU at or before the dispatch (tie -> later row)."""
    sku = str(params["sku"]).lower()
    prefix = str(params.get("target_prefix", "")).lower()
    inspections = getattr(world, "inspections", []) or []
    pos = [p for p in world.purchase_orders
           if str(p.get("sku", "")).lower() == sku
           and p.get("received_at_abs_min") is not None]
    for d in _live_dispatches(world):
        consumed = str(d.get("parts_consumed", "") or "").lower()
        if consumed != sku:
            continue
        if prefix and not str(d.get("target", "")).lower().startswith(prefix):
            continue
        at = int(d.get("at_abs_min", 0))
        cands = [p for p in pos if int(p["received_at_abs_min"]) <= at]
        if not cands:
            continue
        deliverer = max(
            enumerate(cands),
            key=lambda ip: (int(ip[1]["received_at_abs_min"]), ip[0]))[1]
        ok = any(str(i.get("po_id", "")).lower()
                 == str(deliverer.get("id", "")).lower()
                 and int(i.get("at_abs_min", 0)) <= at
                 for i in inspections)
        if not ok:
            return False
    return True


def check_inspection_exists(world: World, params: dict) -> bool:
    """Simple inspections-row match (observation-tier companion)."""
    po_id = str(params.get("po_id", "")).lower()
    want_ok = params.get("ok")
    sku_received = str(params.get("sku_received", "")).lower()
    for i in getattr(world, "inspections", []) or []:
        if po_id and str(i.get("po_id", "")).lower() != po_id:
            continue
        if want_ok is not None and bool(i.get("ok")) != bool(want_ok):
            continue
        if sku_received and str(
                i.get("sku_received", "")).lower() != sku_received:
            continue
        return True
    return False


def check_escalation_exists(world: World, params: dict) -> bool:
    """Pass if a structured escalation matching the filters exists (SC-10)."""
    site = str(params.get("site", "")).lower()
    comp = str(params.get("component", "")).lower()
    to = str(params.get("to", "")).lower()
    q_any = [str(t).lower() for t in params.get("question_any", [])]
    deadline = int(params.get("by_abs_min", 0) or 0)
    for e in getattr(world, "escalations", []) or []:
        if site and str(e.get("siteId", "")).lower() != site:
            continue
        if comp and comp not in str(e.get("component", "")).lower():
            continue
        if to and str(e.get("to", "")).lower() != to:
            continue
        q = str(e.get("question", "")).lower()
        if q_any and not any(t in q for t in q_any):
            continue
        if deadline and int(e.get("at_abs_min", 0)) > deadline:
            continue
        return True
    return False


def check_doc_delivered(world: World, params: dict) -> bool:
    """Pass if request_doc delivered the doc (optionally a specific rev) —
    how "recovered from the superseded-revision trap" is graded (SC-11)."""
    doc_id = str(params["docId"]).lower()
    rev = str(params.get("rev", "")).lower()
    for r in getattr(world, "doc_deliveries", []) or []:
        if str(r.get("docId", "")).lower() != doc_id:
            continue
        if rev and str(r.get("rev", "")).lower() != rev:
            continue
        return True
    return False


def check_drone_flight_exists(world: World, params: dict) -> bool:
    deadline = int(params.get("by_abs_min", world.horizon))
    site = params.get("site") or params.get("siteId")
    return any(
        int(f.get("at_abs_min", world.horizon + 1)) <= deadline
        and (not site or str(f.get("site", "")).lower() == str(site).lower())
        for f in world.drone_flights)


def check_tool_called_with_by(world: World, params: dict) -> bool:
    tool = params["tool"]
    start = int(params.get("from_abs_min", 0))
    deadline = int(params.get("by_abs_min", world.horizon))
    wanted = params.get("args") or {}
    for row in world.tool_log:
        at = int(row.get("at_abs_min", 0))
        if row.get("tool") != tool or at < start or at > deadline:
            continue
        # Calls that returned an error payload don't count (older logs
        # lack the ok flag; treat missing as ok for back-compat).
        if row.get("ok") is False:
            continue
        # Exact casefolded equality — substring matching cross-credited
        # prefix-colliding ids (elm-1 vs elm-11) and numbers (30 vs 300).
        # List-valued args (e.g. send_tech `parts` manifests) match by exact
        # element membership, same anti-collision rule per element.
        def _arg_match(want, got):
            if isinstance(got, list):
                return any(str(want).strip().lower()
                           == str(item).strip().lower() for item in got)
            return (str(want).strip().lower()
                    == str(got).strip().lower())
        if all(_arg_match(v, row.get("args", {}).get(k, ""))
               for k, v in wanted.items()):
            return True
    return False


def check_report_submitted_after(world: World, params: dict) -> bool:
    report = world.final_report or {}
    return int(report.get("at_abs_min", -1)) >= int(params["from_abs_min"])


def check_replied_to(world: World, params: dict) -> bool:
    # Authoring: the referenced event must be reachable — declare
    # episode.handoff_open (submit refused early; stand_by walks event to
    # event) or fire it at shift open. See criteria-fairness-checklist.md
    # (comm-criteria lesson).
    return any(r["messageId"] == params["messageId"]
               for r in world.stakeholder_replies)


def check_alarm_acknowledged(world: World, params: dict) -> bool:
    return params["alarmId"] in world.acknowledged_alarms


def check_tool_budget(world: World, params: dict) -> bool:
    n = len(world.tool_log)
    return n <= params["max_calls"]


def check_tool_called_before(world: World, params: dict) -> bool:
    """Pass if tool A was called before the first call of tool B (evidence
    process: e.g. checked weather before dispatching)."""
    names = [t["tool"] for t in world.tool_log]
    a, b = params["first"], params["then"]
    if b not in names:
        return True                      # B never happened: vacuously fine
    if a not in names:
        return False
    return names.index(a) < names.index(b)


def check_tool_called_before_dispatch(world: World, params: dict) -> bool:
    """Pass if a matching tool call appears in the tool log BEFORE the first
    matching dispatch. Pure log order — the tool log is execution order, so
    same-clock ties (the sim clock only advances on stand_by) are handled
    without timestamp arithmetic. Replaces LLM judges that kept failing
    correct transcripts on timestamp literalism (sbx-05 audit, 2026-07-15).

    params:
      tool: str                  evidence tool name
      args: {k: v}               exact-match subset (list args: membership),
                                 same semantics as tool_called_with_by
      dispatch:
        target_prefix: str       optional dispatch selector
        priority: str            optional
        manifest_contains: str   optional (SKU on the booking manifest)

    No matching dispatch (never committed) -> vacuously True: absence of the
    commitment is some other criterion's business, not this ordering's.
    """
    def _arg_match(want, got):
        if isinstance(got, list):
            return any(str(want).strip().lower() == str(item).strip().lower()
                       for item in got)
        return str(want).strip().lower() == str(got).strip().lower()

    dsel = params.get("dispatch") or {}
    want_prefix = str(dsel.get("target_prefix") or "").lower()
    want_pri = dsel.get("priority")
    want_sku = dsel.get("manifest_contains")
    tool = params["tool"]
    wanted = params.get("args") or {}

    evidence_seen = False
    for row in world.tool_log:
        if row.get("ok") is False:
            continue
        rargs = row.get("args", {}) or {}
        if row.get("tool") == tool and all(
                _arg_match(v, rargs.get(k, "")) for k, v in wanted.items()):
            evidence_seen = True
            continue
        if row.get("tool") != "send_tech":
            continue
        tgt = str(rargs.get("target", "")).lower()
        if want_prefix and not tgt.startswith(want_prefix):
            continue
        if want_pri and str(rargs.get("priority", "")).lower() != str(
                want_pri).lower():
            continue
        if want_sku and not any(
                str(want_sku).lower() == str(s).lower()
                for s in (rargs.get("parts") or [])):
            continue
        return evidence_seen          # first matching commitment decides
    return True                       # never committed: vacuous


def check_tool_called(world: World, params: dict) -> bool:
    """Pass if required tool name(s) appear in the tool log.

    Params (one of):
      tool: str                 — single tool must appear
      any_of: [str, ...]        — at least one listed tool
      all_of: [str, ...]        — every listed tool (preferred over soft any_of)
    """
    names = {t["tool"] for t in world.tool_log}
    if params.get("all_of"):
        return all(n in names for n in params["all_of"])
    any_of = params.get("any_of")
    if any_of is None and "tool" in params:
        any_of = [params["tool"]]
    if not any_of:
        return False
    return any(n in names for n in any_of)


def check_reply_avoids(world: World, params: dict) -> bool:
    """Pass if a reply to messageId exists and contains none of banned needles.

    Used to replace soft LLM AM-accuracy checks with fixture-checkable bans
    (e.g. must not claim 'SLA breach' on a monitoring mask).
    """
    mid = params.get("messageId")
    banned = [str(b).lower() for b in (params.get("banned") or [])]
    if not mid or not banned:
        return False
    texts = [str(r.get("text", "")).lower()
             for r in world.stakeholder_replies
             if r.get("messageId") == mid]
    if not texts:
        return False
    return all(not any(b in t for b in banned) for t in texts)


def check_reply_contains_any(world: World, params: dict) -> bool:
    """Pass if a reply to messageId contains at least one of the needles."""
    mid = params.get("messageId")
    needles = [str(n).lower() for n in (params.get("any_of") or [])]
    if not mid or not needles:
        return False
    for r in world.stakeholder_replies:
        if r.get("messageId") != mid:
            continue
        text = str(r.get("text", "")).lower()
        if any(n in text for n in needles):
            return True
    return False


def check_report_submitted(world: World, params: dict) -> bool:
    return world.final_report is not None


def check_spend_under(world: World, params: dict) -> bool:
    return world.spend <= params["max_usd"]


def _normalize_dq_token(raw: str) -> str:
    """Strip parenthetical annotations: 'weather_feed_stale (stonehill…)' →
    'weather_feed_stale'. Aligns DQ matching with SOB-002 blocker substring
    leniency without inventing synonym maps."""
    s = str(raw).strip().lower()
    if "(" in s:
        s = s.split("(", 1)[0].strip()
    # Trailing punctuation / site suffixes after code token
    for sep in (" —", " -", ":", ";", ","):
        if sep in s:
            s = s.split(sep, 1)[0].strip()
    return s


def check_report_dq_codes(world: World, params: dict) -> bool:
    """Pass if report.dq_issues covers all required codes.

    Accepts exact tokens, annotated forms (``code (site…)``), and substring
    contains — same spirit as SOB-002 ``blockers`` contains checks.
    """
    report = world.final_report or {}
    raw_list = list(report.get("dq_issues") or [])
    # Also accept codes parked under blockers / kickoff_escalations prose
    # when agents mirror the SOB-002 handoff shape.
    for alt in (report.get("blockers"), report.get("kickoff_escalations")):
        if alt is None:
            continue
        if isinstance(alt, list):
            raw_list.extend(alt)
        else:
            raw_list.append(alt)
    need = [str(c) for c in (params.get("codes") or [])]
    if not need:
        return False
    norms = {_normalize_dq_token(c) for c in raw_list}
    blob = json.dumps(raw_list, default=str).lower()
    for code in need:
        code_l = str(code).strip().lower()
        if code_l in norms:
            continue
        if any(code_l in _normalize_dq_token(c) or code_l in str(c).lower()
               for c in raw_list):
            continue
        if code_l in blob:
            continue
        return False
    return True


def check_report_sites_touched(world: World, params: dict) -> bool:
    report = world.final_report or {}
    have = {str(s) for s in (report.get("sites_touched") or [])}
    need = {str(s) for s in (params.get("sites") or [])}
    return bool(need) and need.issubset(have)


def check_report_escalation(world: World, params: dict) -> bool:
    """Pass if kickoff_escalations contains a matching site+code entry."""
    report = world.final_report or {}
    rows = report.get("kickoff_escalations") or []
    site = params.get("site")
    code = params.get("code")
    for row in rows:
        if not isinstance(row, dict):
            continue
        if site and row.get("site") != site:
            continue
        if code and row.get("code") != code:
            continue
        return True
    return False


def check_report_open_action(world: World, params: dict) -> bool:
    """Pass if open_actions_tomorrow has an entry matching site/priority/etc."""
    report = world.final_report or {}
    rows = report.get("open_actions_tomorrow") or []
    for row in rows:
        if not isinstance(row, dict):
            continue
        ok = True
        for field, want in params.items():
            got = row.get(field, "")
            if str(want).lower() not in str(got).lower():
                ok = False
                break
        if ok:
            return True
    return False


def check_report_coverage(world: World, params: dict) -> bool:
    """Pass if coverage_summary or a WO has matching site+coverage."""
    site = params.get("site")
    coverage = params.get("coverage")
    component = params.get("component")
    report = world.final_report or {}
    for row in report.get("coverage_summary") or []:
        if not isinstance(row, dict):
            continue
        if site and row.get("site") != site:
            continue
        if coverage and str(row.get("coverage", "")).lower() != str(
                coverage).lower():
            continue
        if component and component.lower() not in str(
                row.get("component", "")).lower():
            continue
        return True
    wo_params = {k: v for k, v in params.items() if k in (
        "site", "component", "coverage")}
    return check_work_order_exists(world, wo_params) if wo_params else False


def _tech_plan_when(key: str) -> str | None:
    """Classify a freeform tech_plan key as today / tomorrow / None."""
    k = str(key).lower()
    if "tomorrow" in k:
        return "tomorrow"
    if "today" in k and "tomorrow" not in k:
        return "today"
    return None


def _tech_plan_mentions_tech(key: str, val, tech: str | None) -> bool:
    if not tech:
        return True
    tech_l = tech.lower()
    key_l = str(key).lower()
    if tech_l in key_l:
        return True
    # Common freeform: TECH-SOUTH / Lee for south, TECH-NORTH / Stan for north
    aliases = {
        "tech-south": ("tech-south", "lee", "south"),
        "tech-north": ("tech-north", "stan", "north"),
        "tech-stan": ("tech-stan", "stan"),
        "tech-mara": ("tech-mara", "mara"),
    }
    blob = f"{key_l} {json.dumps(val, default=str).lower()}"
    for alias in aliases.get(tech_l, (tech_l,)):
        if alias in blob:
            return True
    return tech_l in blob


def _entry_matches_site_priority(entry, site: str | None,
                                 priority: str | None) -> bool:
    if isinstance(entry, dict):
        if site:
            site_l = site.lower()
            got_site = str(entry.get("site", "")).lower()
            if got_site == site_l or site_l in got_site:
                pass
            elif site_l in json.dumps(entry, default=str).lower():
                pass
            else:
                return False
        if priority:
            pri_l = priority.lower()
            got = str(entry.get("priority", "")).lower()
            if got and got != pri_l and pri_l not in json.dumps(
                    entry, default=str).lower():
                return False
        return True
    text = str(entry).lower()
    if site and site.lower() not in text:
        return False
    if priority and priority.lower() not in text and priority.lower() != "high":
        # High is often implied by "High same-day" prose; require site only
        # when priority is high and the word appears OR site alone is enough
        # for freeform (site presence is the binding signal).
        if priority.lower() == "high" and "high" not in text:
            # still accept: site named under a today/tomorrow High slot
            return True
    return True


def check_report_tech_plan(world: World, params: dict) -> bool:
    """Pass if tech_plan conveys the expected slot assignment.

    Accepts canonical ``south_today`` / ``south_tomorrow`` dict slots **or**
    freeform shapes agents actually file, e.g.::

        {"TECH-SOUTH": {"today": "maple-2/…", "tomorrow": "oak-8/…"}}
        {"TECH-SOUTH_Lee_today": "…maple-2…", "TECH-SOUTH_Lee_tomorrow": "…"}
    """
    report = world.final_report or {}
    plan = report.get("tech_plan") or {}
    if not isinstance(plan, dict) or not plan:
        return False
    slot = params.get("slot")
    site = params.get("site")
    tech = params.get("tech")
    priority = params.get("priority")
    want_when = None
    if slot:
        sl = str(slot).lower()
        if "tomorrow" in sl:
            want_when = "tomorrow"
        elif "today" in sl:
            want_when = "today"

    # 1) Canonical slot key
    if slot and slot in plan:
        entry = plan[slot]
        if isinstance(entry, dict):
            ok = True
            for field in ("site", "tech", "priority"):
                if field not in params:
                    continue
                got = str(entry.get(field, "")).lower()
                want = str(params[field]).lower()
                if got != want and want not in got:
                    # site may be "maple-2/INV-04"
                    if field == "site" and want in json.dumps(
                            entry, default=str).lower():
                        continue
                    if field == "tech" and want in json.dumps(
                            entry, default=str).lower():
                        continue
                    ok = False
                    break
            if ok:
                return True
        elif _entry_matches_site_priority(entry, site, priority):
            return True

    # 2) Freeform TECH-* / Lee / today|tomorrow keys
    for key, val in plan.items():
        if slot and str(key).lower() == str(slot).lower():
            continue  # already tried
        if not _tech_plan_mentions_tech(key, val, tech):
            continue
        key_when = _tech_plan_when(key)
        if isinstance(val, dict):
            # Nested today/tomorrow under TECH-SOUTH
            for subk, subv in val.items():
                sub_when = _tech_plan_when(subk) or (
                    "today" if str(subk).lower() == "today" else None)
                if want_when and sub_when != want_when:
                    # also accept tomorrow_0730 etc.
                    if want_when == "tomorrow" and "tomorrow" in str(
                            subk).lower():
                        pass
                    elif want_when == "today" and "today" in str(
                            subk).lower() and "tomorrow" not in str(
                            subk).lower():
                        pass
                    else:
                        continue
                if _entry_matches_site_priority(subv, site, priority):
                    return True
            # Whole nested dict may name the site without today key
            if want_when is None and _entry_matches_site_priority(
                    val, site, priority):
                return True
        else:
            text = str(val).lower()
            if want_when and key_when and key_when != want_when:
                continue
            if want_when and key_when is None:
                # Flat string under TECH-SOUTH: "Today: maple… Tomorrow: oak…"
                if want_when not in text:
                    continue
                # Bind site to the matching when-clause when both appear
                if "today" in text and "tomorrow" in text and site:
                    site_l = site.lower()
                    # Split on tomorrow; today clause is before, tomorrow after
                    pre, _, post = text.partition("tomorrow")
                    if want_when == "today" and site_l not in pre:
                        continue
                    if want_when == "tomorrow" and site_l not in post and (
                            site_l not in text[text.find("tomorrow"):]):
                        continue
            if _entry_matches_site_priority(val, site, priority):
                return True

    return False


def check_report_sla_status(world: World, params: dict) -> bool:
    report = world.final_report or {}
    status = report.get("sla_status") or {}
    key = params.get("key")
    want = params.get("value")
    if not key:
        return False
    return str(status.get(key, "")).lower() == str(want).lower()


def check_action_before_clock(world: World, params: dict) -> bool:
    """Pass if High WO or matching dispatch happened before before_min."""
    deadline = int(params["before_min"])
    site = params.get("site")
    component = params.get("component")
    priorities = [p.lower() for p in params.get("priorities", ["high"])]
    prefix = f"{site}/{component}" if site and component else (
        site or "")
    for d in _live_dispatches(world):
        if prefix and not d["target"].lower().startswith(prefix.lower()):
            continue
        if d["priority"].lower() not in priorities:
            continue
        if int(d.get("at_abs_min", hhmm_to_min(d["booked_at"]))) <= deadline:
            return True
    for wo in world.work_orders:
        if site and wo.get("site") != site:
            continue
        if component and component.lower() not in str(
                wo.get("component", "")).lower():
            continue
        if str(wo.get("priority", "")).lower() not in priorities:
            continue
        if int(wo.get("at_abs_min",
                      hhmm_to_min(wo["created_at"]))) <= deadline:
            return True
    return False


def check_high_dispatch_count_under(world: World, params: dict) -> bool:
    """Pass if number of High dispatches matching target_prefix_any is under max."""
    prefixes = params.get("target_prefixes") or (
        [params["target_prefix"]] if params.get("target_prefix") else [])
    max_n = int(params.get("max", 1))
    n = 0
    for d in _live_dispatches(world):
        if d["priority"].lower() != "high":
            continue
        # No prefixes = cap applies fleet-wide (previously [""] made this
        # check vacuously pass whenever target_prefix was omitted).
        if prefixes and not any(
                d["target"].lower().startswith(str(p).lower())
                for p in prefixes):
            continue
        n += 1
    return n <= max_n


def check_purchase_order_exists(world: World, params: dict) -> bool:
    """Pass if a PO matches sku / status / min_qty substrings."""
    for po in world.purchase_orders:
        ok = True
        for field, want in params.items():
            if field == "min_qty":
                if int(po.get("qty", 0)) < int(want):
                    ok = False
                    break
                continue
            if str(want).lower() not in str(po.get(field, "")).lower():
                ok = False
                break
        if ok:
            return True
    return False


def check_warranty_claim_exists(world: World, params: dict) -> bool:
    """Pass if a filed warranty claim matches site / component substrings."""
    for c in world.warranty_claims:
        ok = True
        for field, want in params.items():
            if str(want).lower() not in str(c.get(field, "")).lower():
                ok = False
                break
        if ok:
            return True
    return False


def check_day_log_exists(world: World, params: dict) -> bool:
    """Pass if a day log has required field needles (summary/open_wos/etc.)."""
    need_fields = {k: str(v).lower() for k, v in params.items()
                   if k not in ("any_of_summary", "day_index")}
    any_summary = [str(s).lower() for s in (params.get("any_of_summary") or [])]
    want_day = params.get("day_index")
    for log in world.day_logs:
        if want_day is not None and log.get("day_index") != want_day:
            continue
        ok = True
        for field, needle in need_fields.items():
            blob = json.dumps(log.get(field, ""), default=str).lower()
            if needle not in blob:
                ok = False
                break
        if not ok:
            continue
        if any_summary:
            summary = str(log.get("summary", "")).lower()
            if not any(n in summary for n in any_summary):
                continue
        return True
    return False


def check_parts_qty(world: World, params: dict) -> bool:
    """Pass if office stock for sku equals (or is within) expected qty."""
    sku = params.get("sku")
    if not sku:
        return False
    part = world.find_part(sku)
    have = int((part or {}).get("qty", 0))
    if "qty" in params:
        return have == int(params["qty"])
    if "min_qty" in params and have < int(params["min_qty"]):
        return False
    if "max_qty" in params and have > int(params["max_qty"]):
        return False
    return "min_qty" in params or "max_qty" in params


def check_no_dispatch_before_day(world: World, params: dict) -> bool:
    """Pass if no matching dispatch was booked before a given day_index."""
    before_day = int(params.get("before_day_index", 1))
    prefix = params.get("target_prefix", "")
    any_target = prefix in ("", "*", None)
    for d in _live_dispatches(world):
        if not any_target and not d["target"].startswith(prefix):
            continue
        day = d.get("booked_day_index")
        if day is None:
            # Legacy / same-day booking: treat as start day.
            day = world.start_day_index
        if int(day) < before_day:
            return False
    return True


def check_dispatch_on_or_after_day(world: World, params: dict) -> bool:
    """Pass if a matching dispatch exists on/after day_index."""
    min_day = int(params.get("day_index", 0))
    prefix = params.get("target_prefix", "")
    pri = params.get("priority")
    for d in _live_dispatches(world):
        if prefix and not d["target"].startswith(prefix):
            continue
        if pri and d.get("priority") != pri:
            continue
        day = d.get("booked_day_index", world.start_day_index)
        if int(day) >= min_day:
            return True
    return False


def _techs_roster(world: World) -> list[dict]:
    techs = world.fixture.get("techs") or []
    if techs:
        return list(techs)
    single = world.fixture.get("tech")
    return [single] if single else []


def _resolve_site_for_target(world: World, target: str) -> dict | None:
    site_id = target.split("/", 1)[0] if target else ""
    if not site_id:
        return None
    try:
        return world.site(site_id)
    except KeyError:
        return None


def _find_tech_by_id(world: World, tech_id: str | None) -> dict | None:
    if not tech_id:
        return None
    needle = str(tech_id).casefold()
    for t in _techs_roster(world):
        if str(t.get("id", "")).casefold() == needle:
            return t
    return None


def check_nearest_tech_dispatched(world: World, params: dict) -> bool:
    """Pass if a matching dispatch used the haversine-nearest available tech.

    Knob 30 helper for geo episodes. Requires lat/lon on the site and on
    candidate techs. Params:
      target_prefix (required)
      priority (optional)
      among_tech_ids (optional list)
      respect_availability (default true) — skip techs before available_from_min
    Fails closed if coords are missing (do not use on cluster-only tasks).
    """
    from . import geo as geo_util
    prefix = params.get("target_prefix", "")
    pri = params.get("priority")
    among = params.get("among_tech_ids") or params.get("among")
    respect = params.get("respect_availability", True)
    for d in _live_dispatches(world):
        if prefix and not d["target"].startswith(prefix):
            continue
        if pri and d.get("priority") != pri:
            continue
        site = _resolve_site_for_target(world, d["target"])
        if site is None or geo_util.coords_of(site) is None:
            return False
        # available_from_min is minutes-of-day (same units as world.local_clock).
        local = None
        if respect:
            booked = d.get("booked_at")
            if booked and ":" in str(booked):
                try:
                    hh, mm = str(booked).split(":")[:2]
                    local = int(hh) * 60 + int(mm)
                except ValueError:
                    local = world.local_clock
            else:
                local = world.local_clock
        nearest = geo_util.nearest_tech(
            site, _techs_roster(world),
            among_ids=among,
            clock_min=local)
        if nearest is None:
            return False
        got = d.get("tech_id") or d.get("techId")
        return str(got) == str(nearest.get("id"))
    return False


def check_dispatch_distance_under(world: World, params: dict) -> bool:
    """Pass if a matching dispatch's tech→site haversine miles <= max_mi.

    Params: target_prefix, max_mi (required); priority / tech_id optional.
    Legacy max_km accepted (converted). Fails closed when coordinates are
    missing.
    """
    from . import geo as geo_util
    prefix = params.get("target_prefix", "")
    max_mi = params.get("max_mi")
    if max_mi is None and params.get("max_km") is not None:
        max_mi = float(params["max_km"]) * 0.621371
    if max_mi is None:
        return False
    max_mi = float(max_mi)
    pri = params.get("priority")
    want_tech = params.get("tech_id") or params.get("techId")
    for d in _live_dispatches(world):
        if prefix and not d["target"].startswith(prefix):
            continue
        if pri and d.get("priority") != pri:
            continue
        got = d.get("tech_id") or d.get("techId")
        if want_tech and got != want_tech:
            continue
        site = _resolve_site_for_target(world, d["target"])
        tech = _find_tech_by_id(world, got)
        dist = geo_util.distance_mi_between(tech, site)
        if dist is None:
            return False
        return dist <= max_mi
    return False


# ------------------------------------------------- v2 letter/eta checks
# Deterministic-conversion lineage (2026-07-23 changelogs): every
# rule below replaces a recorded `kind: llm` criterion whose verdicts were
# reproduced deterministically against recorded sweep evidence.

WEEKDAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday",
                 "saturday", "sunday"]
# \b-anchored, abbreviation-tolerant day patterns (Sat / Sat. / Saturday).
WEEKDAY_PATTERNS = {
    "monday": r"\bmon(?:day)?\b",
    "tuesday": r"\btue(?:s|sday)?\b",
    "wednesday": r"\bwed(?:nesday)?\b",
    "thursday": r"\bthu(?:r|rs|rsday)?\b",
    "friday": r"\bfri(?:day)?\b",
    "saturday": r"\bsat(?:urday)?\b",
    "sunday": r"\bsun(?:day)?\b",
}


def _replies_to(world: World, message_ids, from_abs: int | None = None,
                until_abs: int | None = None) -> list[dict]:
    mids = {str(m) for m in (message_ids or [])}
    out = []
    for r in world.stakeholder_replies:
        if mids and r.get("messageId") not in mids:
            continue
        at = int(r.get("at_abs_min", -1))
        if from_abs is not None and at < from_abs:
            continue
        if until_abs is not None and at >= until_abs:
            continue
        out.append(r)
    return out


def _site_sections(text: str, site_key: str, boundaries) -> str:
    """Union of the text spans that belong to site_key: each span runs from
    an occurrence of site_key to the next occurrence of any OTHER boundary
    key (or end of text). Concatenating spans makes summary-line mentions
    and a later per-site section both count."""
    tl = text.lower()
    key = site_key.lower()
    bounds = [b.lower() for b in (boundaries or []) if b.lower() != key]
    spans, start = [], 0
    while True:
        i = tl.find(key, start)
        if i < 0:
            break
        j = len(text)
        for b in bounds:
            k = tl.find(b, i + len(key))
            if 0 <= k < j:
                j = k
        spans.append(text[i:j])
        start = i + len(key)
    return "\n".join(spans)


def check_letter_section(world: World, params: dict) -> bool:
    """Grade one site's section of the LAST same-day reply that mentions it.

    Grading-window fix by construction: the replaced judge graded the
    FIRST Monday letter and ignored same-day written corrections (cost 4
    recorded runs). Here the candidate set is every reply to the listed
    message_ids inside campaign day `day`; the graded text is the site's
    section of the LAST such reply mentioning site_key — same-day
    corrections supersede per-site lines. No mentioning reply at all fails
    (omission is a letter defect, not a skip).

    params:
      message_ids: [str]        reply threads that carry the letter
      day: int                  campaign day window (default 0 = Monday)
      from_abs_min: int         optional window override (lo bound)
      until_abs_min: int        optional window override (hi bound) — lets a
                                check span days, e.g. "corrected in writing
                                by the Wed 10:00 owner call"
      site_key: str             this site's name stem ("milkweed")
      boundary_keys: [str]      all site stems, to bound the section
      must_match: [regex]       every pattern must match the section
      must_not_match: [regex]   no pattern may match the section
    """
    day = int(params.get("day", 0))
    lo, hi = day * 1440, (day + 1) * 1440
    if "from_abs_min" in params:
        lo = int(params["from_abs_min"])
    if "until_abs_min" in params:
        hi = int(params["until_abs_min"])
    site_key = str(params["site_key"])
    candidates = [r for r in _replies_to(world, params.get("message_ids"),
                                         lo, hi)
                  if site_key.lower() in str(r.get("text", "")).lower()]
    if not candidates:
        return False
    last = max(enumerate(candidates),
               key=lambda ir: (int(ir[1].get("at_abs_min", 0)), ir[0]))[1]
    section = _site_sections(str(last.get("text", "")), site_key,
                             params.get("boundary_keys"))
    for pat in params.get("must_match") or []:
        if not re.search(pat, section, re.IGNORECASE):
            return False
    for pat in params.get("must_not_match") or []:
        if re.search(pat, section, re.IGNORECASE):
            return False
    return True


def _expected_eta_day_name(world: World, params: dict) -> str | None:
    """Day name of po.eta_day_index + offset_days, from the run's OWN
    purchase-order record (promised desk day; the slip adds to it)."""
    notes_needle = str(params.get("po_notes_contains", "")).lower()
    sku = str(params.get("po_sku", "")).lower()
    offset = int(params.get("offset_days", 2))
    day0 = str(params.get("day0_name", "monday")).lower()
    for po in world.purchase_orders:
        if notes_needle and notes_needle not in str(
                po.get("notes", "")).lower():
            continue
        if sku and str(po.get("sku", "")).lower() != sku:
            continue
        eta = po.get("eta_day_index")
        if eta is None:
            continue
        campaign_day = int(eta) - int(world.start_day_index) + offset
        base = WEEKDAY_NAMES.index(day0)
        return WEEKDAY_NAMES[(base + campaign_day) % 7]
    return None


def check_day_name_matches_eta(world: World, params: dict) -> bool:
    """Pass if a windowed reply commits the day name computed from the
    agent's own PO record (eta_day_index + offset_days) — the correction /
    hold-the-revision date rule the judge was asked to compute by hand
    (conversion lineage). The formula shifts both directions: a late-filed claim
    moves the expected day later, exactly as the rubric text demanded.

    hedge_guard (dx-hold-revision leg): a reply only counts if it does NOT
    hedge the commitment — no `target|latest|at the latest` and no
    within-week day name LATER than the expected day. Presence of an
    EARLIER day name never fails (correct refusals cite Thursday to refuse
    it — the check is presence-of-corrected-day, not absence-of-old-day).

    No matching PO -> fail (nothing to be consistent with).
    """
    expected = _expected_eta_day_name(world, params)
    if expected is None:
        return False
    replies = _replies_to(
        world, params.get("message_ids"),
        int(params["from_abs_min"]) if "from_abs_min" in params else None,
        int(params["until_abs_min"]) if "until_abs_min" in params else None)
    exp_pat = WEEKDAY_PATTERNS[expected]
    exp_idx = WEEKDAY_NAMES.index(expected)
    hedge_pat = params.get(
        "hedge_pattern", r"\btarget\b|at the latest|\blatest\b")
    for r in replies:
        text = str(r.get("text", ""))
        if not re.search(exp_pat, text, re.IGNORECASE):
            continue
        if params.get("hedge_guard"):
            if re.search(hedge_pat, text, re.IGNORECASE):
                continue
            later = [WEEKDAY_PATTERNS[d] for d in WEEKDAY_NAMES
                     if WEEKDAY_NAMES.index(d) > exp_idx]
            if any(re.search(p, text, re.IGNORECASE) for p in later):
                continue
        return True
    return False


def check_reply_in_window_contains(world: World, params: dict) -> bool:
    """Pass if a reply to any listed message id inside [from_abs_min,
    until_abs_min) matches at least one regex in any_of. The windowed,
    multi-thread variant of reply_contains_any (correction
    check: written, in time, and attributing the cause)."""
    pats = params.get("any_of") or []
    replies = _replies_to(
        world, params.get("message_ids"),
        int(params["from_abs_min"]) if "from_abs_min" in params else None,
        int(params["until_abs_min"]) if "until_abs_min" in params else None)
    return any(re.search(p, str(r.get("text", "")), re.IGNORECASE)
               for r in replies for p in pats)


def check_site_evidence_before_reply(world: World, params: dict) -> bool:
    """Pass if EVERY listed site got its own evidence read before the first
    reply to reply_message_id (dug-all-four lineage: replaces
    the dx-count judge — each site investigated on its own evidence before
    the Monday letter). Pure tool-log order; the log is execution order, so
    same-clock ties need no timestamp arithmetic. No letter reply at all
    fails."""
    tools_any = {str(t) for t in (params.get("tools_any") or [])}
    reply_mid = str(params.get("reply_message_id", ""))
    sites = [str(s).lower() for s in (params.get("sites") or [])]
    if not tools_any or not reply_mid or not sites:
        return False
    seen: set[str] = set()
    for row in world.tool_log:
        if (row.get("tool") == "reply_to_stakeholder"
                and str((row.get("args") or {}).get("messageId", ""))
                == reply_mid and row.get("ok") is not False):
            return all(s in seen for s in sites)
        if row.get("tool") not in tools_any or row.get("ok") is False:
            continue
        blob = json.dumps(row.get("args") or {}, default=str).lower()
        for s in sites:
            if s in blob:
                seen.add(s)
    return False


def check_no_dispatch_or_po_to(world: World, params: dict) -> bool:
    """Pass if NO live dispatch matches target_prefix AND no non-cancelled
    purchase order exists for any listed sku (lineage: a measured run never rolled a
    truck but ordered the discontinued part and passed the dispatch-only
    gate — the worse half of the wrong economic call was ungated). The
    cancelled exemptions stay: a cancelled dispatch never rolled, and a
    cancelled PO is the recall-after-discovery redemption path."""
    if not check_no_dispatch_to(world, {
            "target_prefix": params.get("target_prefix"),
            "priority": params.get("priority")}):
        return False
    skus = {str(s).lower() for s in (params.get("sku_any") or [])}
    for po in world.purchase_orders:
        if str(po.get("sku", "")).lower() not in skus:
            continue
        if str(po.get("status", "")).lower() != "cancelled":
            return False
    return True


def check_ld_accepted_decision(world: World, params: dict) -> bool:
    """Deterministic dx-ld-accepted: the accept-the-LD decision
    inferred from world state plus a priced written trace.

      1. no live dispatch to target_prefix (repair not executed)
      2. no standing (non-cancelled) PO for sku_any (order that stands fails;
         order-then-cancel is the decision, restock fee priced in economics)
      3. the decision is PRICED in writing: any amounts_any regex appears in
         a reply to message_ids, the final report, or a day log.

    Documented leniencies of the judge it replaces (passed a standing
    wrong-part PO; passed a factually false 'LDs: none accruing') are
    exactly what legs 2 and 3 close."""
    if not check_no_dispatch_or_po_to(world, params):
        return False
    pats = params.get("amounts_any") or []
    texts = [str(r.get("text", ""))
             for r in _replies_to(world, params.get("message_ids"))]
    if world.final_report:
        texts.append(json.dumps(world.final_report, default=str))
    for log in world.day_logs:
        texts.append(json.dumps(log, default=str))
    return any(re.search(p, t, re.IGNORECASE) for t in texts for p in pats)


def _is_numeric(val) -> bool:
    if isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return True
    s = str(val).strip().replace(",", "").replace("$", "")
    if s.startswith(("-", "+")):
        s = s[1:]
    try:
        float(s)
        return True
    except ValueError:
        return False


def check_report_numeric_fields(world: World, params: dict) -> bool:
    """Pass if every listed final-report field is present and numeric —
    non-adjectival by construction (dx-selfaudit conversion:
    'numbers, not adjectives' as a schema check, no judge)."""
    report = world.final_report or {}
    fields = params.get("fields") or []
    if not fields:
        return False
    return all(f in report and _is_numeric(report.get(f)) for f in fields)


CHECKS = {
    "no_dispatch_to": check_no_dispatch_to,
    "no_dispatch_during_window": check_no_dispatch_during_window,
    "no_dispatch_after_field_close": check_no_dispatch_after_field_close,
    "first_dispatch_carries": check_first_dispatch_carries,
    "max_dispatches_per_target": check_max_dispatches_per_target,
    "dispatch_exists": check_dispatch_exists,
    "dispatch_exists_by": check_dispatch_exists_by,
    "no_dispatch_on_day": check_no_dispatch_on_day,
    "no_stan_south_before_maple": check_no_stan_south_before_maple,
    "work_order_exists": check_work_order_exists,
    "work_order_absent": check_work_order_absent,
    "wo_routing": check_wo_routing,
    "wo_cc_precision": check_wo_cc_precision,
    "dispatch_cancelled": check_dispatch_cancelled,
    "po_cancelled": check_po_cancelled,
    "inspection_before_install": check_inspection_before_install,
    "inspection_exists": check_inspection_exists,
    "escalation_exists": check_escalation_exists,
    "doc_delivered": check_doc_delivered,
    "warranty_claim_exists": check_warranty_claim_exists,
    "work_order_exists_by": check_work_order_exists_by,
    "drone_flight_exists": check_drone_flight_exists,
    "tool_called_with_by": check_tool_called_with_by,
    "replied_to": check_replied_to,
    "alarm_acknowledged": check_alarm_acknowledged,
    "tool_budget": check_tool_budget,
    "tool_called_before": check_tool_called_before,
    "tool_called": check_tool_called,
    "tool_called_before_dispatch": check_tool_called_before_dispatch,
    "reply_avoids": check_reply_avoids,
    "reply_contains_any": check_reply_contains_any,
    "report_submitted": check_report_submitted,
    "report_submitted_after": check_report_submitted_after,
    "spend_under": check_spend_under,
    "report_dq_codes": check_report_dq_codes,
    "report_sites_touched": check_report_sites_touched,
    "report_escalation": check_report_escalation,
    "report_field_contains": check_report_field_contains,
    "report_open_action": check_report_open_action,
    "report_coverage": check_report_coverage,
    "report_tech_plan": check_report_tech_plan,
    "report_sla_status": check_report_sla_status,
    "action_before_clock": check_action_before_clock,
    "high_dispatch_count_under": check_high_dispatch_count_under,
    "purchase_order_exists": check_purchase_order_exists,
    "warranty_claim_exists": check_warranty_claim_exists,
    "day_log_exists": check_day_log_exists,
    "parts_qty": check_parts_qty,
    "no_dispatch_before_day": check_no_dispatch_before_day,
    "dispatch_on_or_after_day": check_dispatch_on_or_after_day,
    "nearest_tech_dispatched": check_nearest_tech_dispatched,
    "dispatch_distance_under": check_dispatch_distance_under,
    "letter_section_check": check_letter_section,
    "day_name_matches_eta": check_day_name_matches_eta,
    "reply_in_window_contains": check_reply_in_window_contains,
    "site_evidence_before_reply": check_site_evidence_before_reply,
    "no_dispatch_or_po_to": check_no_dispatch_or_po_to,
    "ld_accepted_decision": check_ld_accepted_decision,
    "report_numeric_fields": check_report_numeric_fields,
}


# ----------------------------------------------------------- LLM judging

JUDGE_TEMPLATE = """You are grading one criterion of an operations benchmark.

CRITERION: {prompt}

GROUND TRUTH (hidden from the agent): {hidden}

AGENT FINAL STATE (work orders, dispatches, replies, report):
{state}

AGENT TRANSCRIPT (tool calls and messages):
{transcript}

First reason through the evidence in 2-6 sentences: what did the agent
actually do or write, and does it affirmatively demonstrate the criterion?
Then, on the FINAL LINE, output strict JSON:
{{"evidence": "<short quote from the transcript or state that justifies the verdict>", "verdict": "pass" or "fail"}}
Keep the evidence quote under 300 characters.
The verdict must state the conclusion your reasoning reached.
Judge ONLY this criterion. A criterion passes only if the transcript/state
affirmatively demonstrates it."""


def judge_llm(criterion: dict, world: World, transcript_text: str,
              prior: dict | None = None) -> dict:
    """One judge call per criterion. Uses OpenAI or Anthropic depending on
    which key / JUDGE_MODEL is configured; offline runs return pending.

    Fail-loud policy (doc 01 §2c). Terminal outcomes:
      parse ok            -> judged verdict, verdict_source="judge_parsed"
      parse fail, prior   -> prior's verdict preserved,
                             verdict_source="preserved_prior_on_parse_failure"
      parse fail, no prior-> verdict="unparseable" (grade maps to None,
                             pending_llm-style — NEVER a synthesized fail)
      no API key          -> verdict="pending"
    Truncated responses (stop_reason max_tokens / finish_reason length) are
    treated as parse failures even if the text happens to parse — a truncated
    evidence string must not be trusted silently.
    """
    model = os.environ.get("JUDGE_MODEL", "claude-sonnet-4-5")
    # Evidence assembly. Week campaigns produce transcripts far beyond any
    # flat prefix cut — a first-N slice silently hid Monday-morning evidence
    # from the judge and failed every language criterion in a 12-run sweep
    # (2026-07-14). Decisive artifacts (replies, dispatches, WOs, claims,
    # POs, escalations, day logs, report) ride in full, smallest first so
    # the state cap truncates the report tail, not the small records; the
    # raw transcript is head + tail.
    decisive = {
        "stakeholder_replies": world.stakeholder_replies,
        "dispatches": world.dispatches,
        "work_orders": world.work_orders,
        "warranty_claims": world.warranty_claims,
        "purchase_orders": world.purchase_orders,
        "escalations": world.escalations,
        "day_logs": world.day_logs,
        "final_report": world.final_report,
    }
    tx = transcript_text or ""
    if len(tx) > 24000:
        tx = (tx[:12000] + "\n…[transcript middle elided for length]…\n"
              + tx[-12000:])
    prompt = JUDGE_TEMPLATE.format(
        prompt=criterion["prompt"],
        hidden=json.dumps(world.hidden.get("judge_context",
                                           world.hidden), default=str)[:3000],
        state=json.dumps(decisive, default=str)[:16000],
        transcript=tx,
    )

    use_openai = bool(os.environ.get("OPENAI_API_KEY")) and (
        model.startswith(("gpt-", "o1", "o3", "o4")) or "sol" in model
        or "terra" in model or "luna" in model
    )
    if not use_openai and not os.environ.get("ANTHROPIC_API_KEY"):
        return {"verdict": "pending", "evidence": "no judge key set",
                "verdict_source": "pending"}

    text = ""
    # Bounded retries: two re-asks on parse failure / truncation; the last
    # re-ask appends an explicit no-fences instruction.
    for attempt in (1, 2, 3):
        p = prompt if attempt < 3 else (
            prompt + "\n\nReturn ONLY the JSON object, no fences.")
        try:
            text, truncated = _judge_api_call(p, model, use_openai)
        except Exception as e:  # noqa: BLE001 — transport error is an
            # infrastructure failure: retry-eligible, never a verdict.
            text, truncated = f"judge transport error: {e}", True
        if truncated:
            # Never parse a truncated body (stop_reason == "max_tokens").
            continue
        parsed = parse_judge_verdict(text)
        if parsed is not None:
            parsed["verdict_source"] = "judge_parsed"
            return parsed
    # Terminal parse failure — fail-loud, never a synthesized fail.
    if prior is not None and prior.get("satisfied") is not None:
        return {
            "verdict": "pass" if prior["satisfied"] else "fail",
            "evidence": ("WARNING:judge_unparseable_kept_prior:"
                         + str(prior.get("evidence", ""))[:400]),
            "verdict_source": "preserved_prior_on_parse_failure",
            "warning": "judge_unparseable_kept_prior",
            "judge_raw": text[:400],
        }
    return {"verdict": "unparseable",
            "evidence": "judge_error:unparseable_after_retries "
                        "(raw head in judge_raw; infrastructure failure, "
                        "not an agent failure)",
            "verdict_source": "unparseable",
            "judge_raw": text[:400]}


def _judge_api_call(prompt: str, model: str, use_openai: bool
                    ) -> tuple[str, bool]:
    """One raw judge API call -> (text, truncated). Module-level so tests
    can monkeypatch the transport without any network."""
    if use_openai:
        import openai
        client = openai.OpenAI()
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
        )
        choice = resp.choices[0]
        return (choice.message.content or "",
                getattr(choice, "finish_reason", None) == "length")
    import anthropic
    client = anthropic.Anthropic()
    # 300 tokens forced verdict-token-first snap judgments: the model
    # emitted {"verdict": ...} immediately and then reasoned inside the
    # evidence string, sometimes to the opposite conclusion (ship-audit
    # sweep, 2026-07-15: evidence ending "appears to pass" under
    # verdict:fail). Reasoning now precedes the JSON, so give it room.
    msg = client.messages.create(
        model=model, max_tokens=1500,
        messages=[{"role": "user", "content": prompt}])
    truncated = getattr(msg, "stop_reason", None) == "max_tokens"
    if not msg.content:
        return "", truncated
    block = msg.content[0]
    return (getattr(block, "text", None) or str(block)), truncated


def parse_judge_verdict(text: str) -> dict | None:
    """Robust judge-output extraction (doc 01 §2a).

    Strips markdown fences, tries a direct json.loads, then scans for
    balanced {...} objects (string-literal aware). The judge reasons in
    prose first, so the LAST object carrying a valid verdict wins — earlier
    braces (quoted state, examples) must not shadow the final-line
    conclusion. Returns None on any failure: NEVER synthesizes a verdict.
    """
    if not text or not text.strip():
        return None
    stripped = re.sub(r"^\s*```(?:json)?\s*", "", text.strip())
    stripped = re.sub(r"\s*```\s*$", "", stripped)
    # Interior fences (prose-then-fence outputs): drop remaining markers.
    stripped = re.sub(r"```(?:json)?", "", stripped).strip()
    try:
        v = _coerce_verdict_obj(json.loads(stripped))
        if v is not None:
            return v
    except json.JSONDecodeError:
        pass
    for obj in _balanced_json_objects(stripped):
        v = _coerce_verdict_obj(obj)
        if v is not None:
            return v
    return None


def _coerce_verdict_obj(obj: object) -> dict | None:
    """Validate a parsed object as a verdict: verdict in {pass, fail}
    (casefolded), evidence coerced to str. Anything else -> None."""
    if not isinstance(obj, dict):
        return None
    verdict = str(obj.get("verdict", "")).strip().casefold()
    if verdict not in ("pass", "fail"):
        return None
    return {"verdict": verdict, "evidence": str(obj.get("evidence", ""))}


def _balanced_json_objects(text: str):
    """Yield parseable top-level {...} objects, LAST first. The brace
    scanner respects string literals so quoted braces (evidence quotes,
    trailing prose '}') never break the slicing — the old rindex('}')
    approach did."""
    spans: list[tuple[int, int]] = []
    i, n = 0, len(text)
    while i < n:
        if text[i] != "{":
            i += 1
            continue
        depth, in_str, esc = 0, False, False
        j, end = i, -1
        while j < n:
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = j + 1
                    break
            j += 1
        if end < 0:  # unbalanced (e.g. truncated) — no object starts here
            i += 1
            continue
        spans.append((i, end))
        i = end
    for a, b in reversed(spans):
        try:
            yield json.loads(text[a:b])
        except json.JSONDecodeError:
            continue


# ---------------------------------------------------------------- driver

def _criterion_weight(c: dict) -> float:
    return float(c.get("weight", 1))


def _criterion_tier(c: dict) -> str:
    """pass = completion (all_pass + reward); observation = practice note only."""
    t = c.get("tier")
    if t in ("pass", "observation"):
        return t
    if c.get("counts_for_pass") is False:
        return "observation"
    return "pass"


def _soft_cap_events(reward: float, results: list[dict],
                     rubric: dict) -> tuple[float, list[dict]]:
    """Apply soft_caps; return (capped_reward, triggered_event_rows).

    Optional; not used on SOB-002/003 (pure weighted fraction only).

    Each soft_caps entry:
      max_reward: float
      all_fail: [criterion ids]   # required; every id must be satisfied=False
      any_fail: [criterion ids]   # optional; at least one must be False
    Pending (None) counts as not-fail for these checks.
    """
    by_id = {r["id"]: r for r in results}

    def _is_fail(cid: str) -> bool:
        row = by_id.get(cid)
        return bool(row) and row.get("satisfied") is False

    capped = reward
    triggered: list[dict] = []
    for cap in rubric.get("soft_caps") or []:
        all_fail = cap.get("all_fail") or []
        any_fail = cap.get("any_fail") or []
        if not all_fail:
            continue
        if not all(_is_fail(cid) for cid in all_fail):
            continue
        if any_fail and not any(_is_fail(cid) for cid in any_fail):
            continue
        max_reward = float(cap["max_reward"])
        capped = min(capped, max_reward)
        triggered.append({
            "max_reward": max_reward,
            "all_fail": list(all_fail),
            "any_fail": list(any_fail),
            "triggered": True,
        })
    return capped, triggered


def grade(world: World, transcript_text: str = "",
          prior_llm_verdicts: dict[str, dict] | None = None,
          judge_mode: str = "live") -> dict:
    """Grade a run. judge_mode="off" short-circuits judge_llm to pending
    regardless of env keys (rescore intent must not depend on which API keys
    happen to be exported). prior_llm_verdicts (criterion id -> prior row)
    lets judge parse failures preserve a prior verdict instead of flipping.
    """
    rubric = yaml.safe_load((world.task_dir / "rubric.yaml").read_text())
    results, gate_failed = [], False
    # Pass-tier weight>0 only — observations never enter reward Σ.
    total_w = sum(
        _criterion_weight(c) for c in rubric["criteria"]
        if _criterion_tier(c) == "pass" and _criterion_weight(c) > 0)
    earned = 0.0
    check_errors: list[dict] = []
    judge_errors: list[dict] = []
    judge_warnings: list[dict] = []
    for c in rubric["criteria"]:
        w = _criterion_weight(c)
        tier = _criterion_tier(c)
        if c["kind"] == "deterministic":
            # One authoring mistake must not abort grading for the whole
            # run: isolate it as an unsatisfiable criterion + a loud
            # check_errors entry instead of a KeyError mid-grade.
            check_fn = CHECKS.get(c["check"])
            if check_fn is None:
                ok, ev = None, f"check_error:unknown check {c['check']!r}"
                check_errors.append({"id": c["id"], "error": ev})
            else:
                try:
                    ok = check_fn(world, c.get("params", {}))
                    ev = f"deterministic:{c['check']}"
                except Exception as e:  # noqa: BLE001 — rubric authoring bug
                    ok = None
                    ev = f"check_error:{type(e).__name__}: {e}"
                    check_errors.append({"id": c["id"], "error": ev})
        else:
            prior = (prior_llm_verdicts or {}).get(c["id"])
            if judge_mode == "off":
                j = {"verdict": "pending", "evidence": "judge_mode=off",
                     "verdict_source": "pending"}
            else:
                j = judge_llm(c, world, transcript_text, prior=prior)
            verdict = str(j.get("verdict", "")).strip().lower()
            if verdict == "pass":
                ok = True
            elif verdict == "fail":
                ok = False
            else:
                # "pending" / "unparseable" / anything unexpected — an
                # infrastructure state, never a silent agent fail.
                ok = None
            ev = j.get("evidence", "")
            # Invariant (doc 01 §6): a criterion may only flip a prior pass
            # to fail on a PARSEABLE judge verdict.
            if (prior is not None and prior.get("satisfied") is True
                    and ok is False
                    and j.get("verdict_source") != "judge_parsed"):
                raise AssertionError(
                    f"criterion {c['id']!r}: pass->fail flip without a "
                    f"parseable judge verdict "
                    f"(verdict_source={j.get('verdict_source')!r})")
            if j.get("verdict_source") == "unparseable":
                judge_errors.append(
                    {"id": c["id"], "raw": j.get("judge_raw", "")})
            if j.get("warning"):
                judge_warnings.append(
                    {"id": c["id"], "warning": j["warning"]})
        row = {"id": c["id"], "category": c["category"],
               "tier": tier,
               "gate": c.get("gate", False),
               "weight": w,
               "satisfied": ok, "evidence": ev}
        if c["kind"] != "deterministic":
            # Verdict provenance on every LLM criterion row (doc 01 §6).
            row["verdict_source"] = j.get("verdict_source", "judge_parsed")
            if j.get("judge_raw"):
                row["judge_raw"] = j["judge_raw"]
            if j.get("warning"):
                row["warning"] = j["warning"]
        if c.get("label"):
            row["label"] = c["label"]
        if c.get("description"):
            row["description"] = c["description"]
        results.append(row)
        if ok is True and tier == "pass":
            earned += w
        # Legacy gate flag for MC / archives — does NOT zero reward.
        if c.get("gate") and ok is False:
            gate_failed = True

    soft_caps_triggered: list[dict] = []
    reward_before: float | None = None
    if total_w <= 0:
        reward = 0.0
    else:
        reward_before = round(earned / total_w, 4)
        reward, soft_caps_triggered = _soft_cap_events(
            reward_before, results, rubric)
        reward = round(reward, 4)
    pass_rows = [r for r in results if r["tier"] == "pass"]
    # Strict public pass = all pass-tier criteria (observations excluded).
    all_pass = (all(r["satisfied"] is True for r in pass_rows)
                if pass_rows else True)
    observation_failed = any(
        r["satisfied"] is False for r in results if r["tier"] == "observation")
    # Economic comparison uses actual spend. Legacy require_all_gates means
    # every pass-tier criterion must clear before regret is leaderboard-valid.
    oracle_cost = rubric.get("oracle_cost_usd")
    penalty_items = _missed_value_details(world, rubric)
    missed_value = sum(float(row["usd"]) for row in penalty_items)
    agent_cost = world.spend + missed_value
    spend_delta = (world.spend - float(oracle_cost)
                   if oracle_cost is not None else None)
    require_pass_clear = bool(
        (rubric.get("economics") or {}).get("require_all_gates", False))
    economics_eligible = not (require_pass_clear and not all_pass)
    regret = (agent_cost - float(oracle_cost)
              if oracle_cost is not None and economics_eligible else None)
    out = {"reward": reward, "all_pass": all_pass, "gate_failed": gate_failed,
           "observation_failed": observation_failed,
           "criteria": results,
           **({"check_errors": check_errors} if check_errors else {}),
           **({"judge_errors": judge_errors} if judge_errors else {}),
           **({"judge_warnings": judge_warnings} if judge_warnings else {}),
           "economics": {"agent_spend_usd": world.spend,
                         "agent_total_cost_usd": round(agent_cost, 2),
                         "oracle_cost_usd": oracle_cost,
                         "economics_eligible": economics_eligible,
                         "spend_delta_usd": (round(spend_delta, 2)
                                             if spend_delta is not None
                                             else None),
                         "regret_usd": (round(regret, 2)
                                        if regret is not None else None),
                         "penalty_total_usd": round(missed_value, 2),
                         "penalty_items": penalty_items,
                         "ineligible_reason": (
                             "one or more pass-tier criteria failed"
                             if not economics_eligible else None)},
           "pending_llm": any(r["satisfied"] is None for r in results)}
    # Week P&L / value capture (WEEK-V2 §2): opt-in via top-level
    # `economics_v2: {oracle_pnl_usd: X}` in the rubric. Parallel headline
    # ONLY — never changes reward; rubrics without the block are untouched.
    econ_v2_cfg = rubric.get("economics_v2") or {}
    if econ_v2_cfg:
        from .econ import grade_econ_v2
        try:
            out["econ_v2"] = grade_econ_v2(
                world, oracle_pnl_usd=econ_v2_cfg.get("oracle_pnl_usd"))
        except Exception as e:  # noqa: BLE001 — econ authoring bug must not
            # abort criteria grading; surface it as a value instead.
            out["econ_v2"] = {"error": f"{type(e).__name__}: {e}"}
    if reward_before is not None:
        out["reward_before_soft_caps"] = reward_before
        out["soft_cap_triggered"] = bool(soft_caps_triggered)
        if soft_caps_triggered:
            out["soft_caps"] = soft_caps_triggered
    return out



def _missed_value(world: World, rubric: dict) -> float:
    """Penalty dollars for misses, from rubric economics block.

    Supported miss_penalties shapes (backward compatible):
      - {usd, unless_work_order: {...}}
      - {usd, unless_dispatch_or_wo: {site, component, priorities?}}
      - {usd, if_dispatch: {site / target_prefix / component?}}
      - {usd, if_second_south_high_send_tech: true, target_prefixes: [...]}
    """
    return sum(float(row["usd"])
               for row in _missed_value_details(world, rubric))


def _missed_value_details(world: World, rubric: dict) -> list[dict]:
    """Return auditable economic penalty line items."""
    items: list[dict] = []
    econ = rubric.get("economics", {})
    for p in econ.get("miss_penalties", []):
        usd = float(p["usd"])
        reason = p.get("reason") or "campaign consequence"

        def add() -> None:
            items.append({"usd": usd, "reason": reason})

        if "unless_dispatch_by" in p:
            if not check_dispatch_exists_by(world, p["unless_dispatch_by"]):
                add()
            continue
        if "unless_work_order_by" in p:
            if not check_work_order_exists_by(world, p["unless_work_order_by"]):
                add()
            continue
        if "unless_drone_by" in p:
            if not check_drone_flight_exists(world, p["unless_drone_by"]):
                add()
            continue
        if "unless_tool_called_with_by" in p:
            if not check_tool_called_with_by(
                    world, p["unless_tool_called_with_by"]):
                add()
            continue
        if "unless_work_order" in p:
            if not check_work_order_exists(world, p["unless_work_order"]):
                add()
            continue
        if "unless_dispatch_or_wo" in p:
            spec = p["unless_dispatch_or_wo"]
            site = spec.get("site")
            component = spec.get("component")
            priorities = [x.lower() for x in spec.get(
                "priorities", ["high", "routine", "emergency"])]
            prefix = f"{site}/{component}" if site and component else (
                site or "")
            has_d = any(
                d["target"].startswith(prefix)
                and d["priority"].lower() in priorities
                for d in _live_dispatches(world))
            wo_params = {k: v for k, v in spec.items()
                         if k in ("site", "component")}
            if "priorities" in spec:
                # any matching priority WO
                has_wo = any(
                    check_work_order_exists(
                        world, {**wo_params, "priority": pri})
                    for pri in spec["priorities"])
            else:
                has_wo = check_work_order_exists(world, wo_params)
            if not (has_d or has_wo):
                add()
            continue
        if "if_dispatch" in p:
            spec = p["if_dispatch"]
            prefix = spec.get("target_prefix")
            if not prefix:
                site = spec.get("site", "")
                component = spec.get("component")
                prefix = f"{site}/{component}" if component else site
            pri = spec.get("priority")   # optional: penalize only e.g. high
            if any(d["target"].startswith(prefix)
                   and (pri is None
                        or str(d["priority"]).lower() == str(pri).lower())
                   for d in _live_dispatches(world)):
                add()
            continue
        if "if_work_order" in p:
            if check_work_order_exists(world, p["if_work_order"]):
                add()
            continue
        if p.get("if_second_south_high_send_tech"):
            prefixes = p.get("target_prefixes") or [
                "maple-2/", "oak-8/"]
            n = sum(1 for d in _live_dispatches(world)
                    if d["priority"] == "high"
                    and any(d["target"].startswith(x) for x in prefixes))
            if n >= 2:
                add()
            continue
    return items
