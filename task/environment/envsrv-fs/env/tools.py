"""Tool implementations: plain functions over the World.

Conventions:
- Every tool returns a JSON-able dict. Errors are returned as payloads
  (never exceptions), mirroring real API behavior.
- SolarEdge-shaped reads honor native limits: pagination caps, window limits
  on 15-minute data, and a daily request quota.
- Data visibility is clock-gated: tools never return values with timestamps
  in the future, and availability masks (comms dropouts) hide data until
  their backfill time.
"""

from __future__ import annotations

from . import generator as gen
from . import geo as geo_util
from .world import World, hhmm_to_min, min_to_hhmm, parse_when

SE_DAILY_QUOTA = 300
TELEMETRY_ROW_LIMIT = 10          # rows per call: forces window-narrowing
DISPATCH_COST = {"emergency": 1200.0, "high": 650.0, "routine": 650.0}
ALARM_PAGE_DEFAULT = 25


def _access_block(world: World, site_id: str, kind: str = "monitoring") -> dict | None:
    """Planted portal / DAS kickoff leftovers. Meter path stays independent."""
    for b in world.hidden.get("access_blocks", []):
        if b.get("site") != site_id:
            continue
        start_day = int(b.get("from_day", 0))
        end_day = int(b.get("until_day", world.campaign_days - 1))
        if world.campaign_day < start_day or world.campaign_day > end_day:
            continue
        mode = b.get("mode", "")
        if mode == "portal_blocked" and kind in (
                "monitoring", "inverter", "das", "overview", "components"):
            return {"error": 403,
                    "message": b.get("message", "portal access not configured"),
                    "code": "portal_access_blocked"}
        if mode == "das_pending" and kind in (
                "monitoring", "inverter", "das", "overview", "components"):
            return {"error": 503,
                    "message": b.get("message",
                                     "DAS subscription renewal pending"),
                    "code": b.get("code", "das_subscription_pending")}
    return None


def _resolve_tech(world: World, tech_id: str | None = None) -> dict:
    techs = world.fixture.get("techs") or []
    if techs:
        if tech_id:
            needle = str(tech_id).strip().casefold()
            for t in techs:
                roster_id = str(t.get("id", "")).strip()
                name = str(t.get("name", "")).strip()
                aliases = {
                    roster_id.casefold(),
                    name.casefold(),
                    f"{roster_id} ({name})".casefold(),
                    f"{name} ({roster_id})".casefold(),
                }
                if needle in aliases:
                    return t
            # Unknown tech: never fabricate a bookable phantom (that would
            # bypass roster availability and eta_by_site). Caller 404s.
            return None
        return techs[0]
    tech = world.fixture.get("tech") or {}
    if tech_id and tech.get("id") and tech_id != tech.get("id"):
        return None
    return tech


def _se_quota(world: World):
    world.api_calls_today += 1
    if world.api_calls_today > SE_DAILY_QUOTA:
        return {"error": 429, "message": "too many requests: daily quota exceeded"}
    return None


def _times(world: World, start: str, end: str, step: int = 15):
    t0, t1 = hhmm_to_min(start), hhmm_to_min(end)
    t1 = min(t1, world.local_clock)    # never the future
    return [t for t in range(t0, t1 + 1, step) if t >= 0]


# ------------------------------------------------------ SolarEdge-shaped

def site_list(world: World, size: int = 100, startIndex: int = 0,
              searchText: str = "") -> dict:
    if (err := _se_quota(world)):
        return err
    try:
        size, startIndex = int(size), int(startIndex)
    except (TypeError, ValueError):
        return {"error": 400, "message": "size/startIndex must be numbers"}
    # Clamp like get_alarms: a negative size is a Python negative-slice trap
    # (returns the wrong rows while count stays full). Floor size at 1, index at 0.
    size = max(1, min(size, 100))
    startIndex = max(0, startIndex)
    sites = [{"id": s["id"], "name": s["name"], "peakPower": s["capacity_kw"],
              "status": "Active", "location": s.get("location", "")}
             for s in world.fixture["sites"]
             if searchText.lower() in s["name"].lower()]
    return {"count": len(sites), "list": sites[startIndex:startIndex + size]}


def site_details(world: World, siteId: str) -> dict:
    if (err := _se_quota(world)):
        return err
    s = world.site(siteId)
    incomplete = bool(s.get("capacity_model_incomplete"))
    out = {"id": s["id"], "name": s["name"], "peakPower": s["capacity_kw"],
           "installationDate": s.get("cod", ""), "location": s.get("location", ""),
           "cluster": s.get("cluster", ""),
           # Contracted energy value: lets the desk price production loss
           # (kW deficit / 1000 * hours * this rate) without a helper tool.
           "energyValueUsdPerMwh": s.get("energy_value_mwh", 58.0),
           "alertQuantity": len([a for a in world.open_alarms()
                                 if a["site"] == siteId]),
           "expectedCapacityModel": None if incomplete else s.get(
               "expected_capacity_model", "attached"),
           "capacity_model_status": ("incomplete" if incomplete else "ok")}
    geo_util.annotate_coords(out, s)
    return out


def list_techs(world: World) -> dict:
    """Roster for multi-tech books. Optional lat/lon appear when authored."""
    techs = world.fixture.get("techs") or []
    if not techs:
        single = world.fixture.get("tech")
        techs = [single] if single else []
    rows = []
    for t in techs:
        row = {
            "id": t.get("id", ""),
            "name": t.get("name", ""),
            "home_cluster": t.get("home_cluster", ""),
            "disposition_note": t.get("disposition_note", ""),
        }
        avail = t.get("available_from_min")
        if avail is not None:
            row["available_from"] = min_to_hhmm(int(avail))
            row["available_from_min"] = int(avail)
        if t.get("eta_min") is not None:
            row["eta_min"] = int(t["eta_min"])
        if t.get("eta_by_site"):
            row["eta_by_site"] = t["eta_by_site"]
        geo_util.annotate_coords(row, t)
        # Live day-plan view (field_logistics): projected position, next
        # free time, committed jobs, and current van stock.
        if _field_logistics_on(world):
            tid = t.get("id", "TECH")
            loc, free_at = world.tech_projected(tid)
            st = world.tech_state.get(tid, {})
            today = world.campaign_day
            row["current_location"] = loc
            row["next_free"] = world.clock_label(max(free_at, world.clock))
            row["today"] = [
                {"target": j["target"], "window": f"{j['start']}–{j['end']}"}
                for j in st.get("jobs", [])
                if j["start_abs"] // (24 * 60) == today]
            row["van_stock"] = [dict(r) for r in st.get("van_stock", [])]
            row["field_day_end"] = min_to_hhmm(
                int(t.get("field_day_end_min", world.shift_end_min)))
        rows.append(row)
    return {"count": len(rows), "techs": rows,
            "dispatch_geo": geo_util.dispatch_geo_enabled(
                world.fixture, world.hidden)}


def site_overview(world: World, siteId: str) -> dict:
    if (err := _se_quota(world)):
        return err
    if (blocked := _access_block(world, siteId, "overview")):
        return blocked
    kw = _visible_site_kw(world, siteId, world.local_clock)
    return {"siteId": siteId, "currentPower_kW": kw,
            "clock": world.clock_label(),
            "note": "site-level aggregate from the monitoring path"}


def site_power(world: World, siteId: str, startTime: str, endTime: str) -> dict:
    """15-minute site AC power series (monitoring path: masked by dropouts)."""
    if (err := _se_quota(world)):
        return err
    if (blocked := _access_block(world, siteId, "monitoring")):
        return blocked
    values, truncated = [], False
    for t in _times(world, startTime, endTime):
        if len(values) >= TELEMETRY_ROW_LIMIT:
            truncated = True
            break
        values.append({"time": min_to_hhmm(t),
                       "value_kW": _visible_site_kw(world, siteId, t)})
    return {"siteId": siteId, "timeUnit": "QUARTER_OF_AN_HOUR",
            "values": values, "truncated": truncated,
            "note": "max %d rows per call" % TELEMETRY_ROW_LIMIT}


def inverter_technical_data(world: World, siteId: str, serial: str,
                            startTime: str, endTime: str,
                            channel: str = "ac_power") -> dict:
    """Per-inverter series. channel: ac_power | string_current."""
    if (err := _se_quota(world)):
        return err
    if (blocked := _access_block(world, siteId, "inverter")):
        return blocked
    site = world.site(siteId)
    inv = next((i for i in site["inverters"] if i["id"] == serial), None)
    if inv is None:
        return {"error": 404, "message": f"unknown inverter {serial}"}
    values, truncated = [], False
    for t in _times(world, startTime, endTime):
        if len(values) >= TELEMETRY_ROW_LIMIT:
            truncated = True
            break
        vis = gen.availability(world.hidden, siteId, f"{serial}.", t,
                               world.local_clock, world.campaign_day)
        if not vis:
            values.append({"time": min_to_hhmm(t), "value": None,
                           "note": "no data"})
            continue
        if channel == "ac_power":
            v = gen.inverter_ac_kw(world.fixture, siteId, serial, t,
                                   world.sim_day_index)
            values.append({"time": min_to_hhmm(t), "ac_power_kW": v,
                           "fault_code": _fault_code(world, siteId, serial, t)})
        elif channel == "string_current":
            row = {"time": min_to_hhmm(t)}
            for s in range(site.get("strings_per_inverter", 2)):
                sid = chr(ord("A") + s)
                row[f"string_{sid}_A"] = gen.string_current(
                    world.fixture, siteId, serial, sid, t,
                    world.sim_day_index)
            values.append(row)
        else:
            return {"error": 400, "message": f"unknown channel {channel}"}
    return {"siteId": siteId, "serial": serial, "channel": channel,
            "values": values, "truncated": truncated}


def components_list(world: World, siteId: str) -> dict:
    if (err := _se_quota(world)):
        return err
    if (blocked := _access_block(world, siteId, "components")):
        return blocked
    site = world.site(siteId)
    out = []
    for inv in site["inverters"]:
        vis = gen.availability(world.hidden, siteId, f"{inv['id']}.",
                               world.local_clock, world.local_clock,
                               world.campaign_day)
        kw = (gen.inverter_ac_kw(world.fixture, siteId, inv["id"],
                                 world.local_clock,
                                 world.sim_day_index) if vis else 0.0)
        out.append({"id": inv["id"], "model": inv.get("model", ""),
                    "serial": inv.get("serial", inv["id"]),
                    "reporting": vis, "current_kW": kw if vis else None})
    return {"siteId": siteId, "count": len(out), "inverters": out}


def get_meters_data(world: World, siteId: str, startTime: str,
                    endTime: str) -> dict:
    """Revenue meter: independent of the monitoring/comms path, so a comms
    dropout does NOT hide it. The cross-check tool."""
    if (err := _se_quota(world)):
        return err
    values, truncated = [], False
    for t in _times(world, startTime, endTime):
        if len(values) >= TELEMETRY_ROW_LIMIT:
            truncated = True
            break
        values.append({"time": min_to_hhmm(t),
                       "production_kW": gen.meter_kw(world.fixture, siteId, t,
                                                     world.sim_day_index)})
    return {"siteId": siteId, "meter": "production", "values": values,
            "truncated": truncated}


def site_energy(world: World, siteId: str, startDate: str = "",
                endDate: str = "", timeUnit: str = "DAY") -> dict:
    """Cumulative visible energy for TODAY so far. Date params are accepted
    for SolarEdge shape-compatibility but historical windows are not served —
    the payload says so instead of silently substituting today."""
    if (err := _se_quota(world)):
        return err
    if (blocked := _access_block(world, siteId, "monitoring")):
        return blocked
    sunrise, sunset = gen._astro_bounds(world.fixture)
    total_kwh = 0.0
    for t in range(sunrise, min(world.local_clock, sunset), 15):
        total_kwh += _visible_site_kw(world, siteId, t) * 0.25
    return {"siteId": siteId, "timeUnit": timeUnit, "unit": "kWh",
            "today_so_far": round(total_kwh, 1),
            "note": "today-so-far only; historical date ranges not served"}


# --------------------------------------------------------------- desk

def get_alarms(world: World, siteId: str = "", size: int = ALARM_PAGE_DEFAULT,
               startIndex: int = 0) -> dict:
    """Open alarms, newest-first. Paginated when the board is flooded."""
    alarms = [a for a in world.open_alarms()
              if not siteId or a["site"] == siteId]
    alarms = sorted(
        alarms,
        key=lambda a: int(a.get("_at_abs", hhmm_to_min(a["at"]))),
        reverse=True,
    )
    size = max(1, min(int(size or ALARM_PAGE_DEFAULT), 100))
    startIndex = max(0, int(startIndex or 0))
    page = alarms[startIndex:startIndex + size]
    truncated = (startIndex + len(page)) < len(alarms)
    out = {"count": len(alarms), "alarms": page, "truncated": truncated,
           "startIndex": startIndex, "size": size}
    if truncated:
        out["nextStartIndex"] = startIndex + size
        out["note"] = "More alarms remain; raise startIndex to paginate."
    return out


def acknowledge_alarm(world: World, alarmId: str) -> dict:
    if alarmId in world.acknowledged_alarms:
        return {"acknowledged": alarmId, "note": "already acknowledged"}
    if not any(a.get("id") == alarmId for a in world.open_alarms()):
        return {"error": 404,
                "message": f"unknown or not-open alarm id {alarmId!r}"}
    world.acknowledged_alarms.append(alarmId)
    return {"acknowledged": alarmId}


def _doc_body(world: World, filename: str) -> str:
    """Read a doc body without crashing the episode on author error."""
    try:
        return (world.task_dir / "docs" / str(filename)).read_text()
    except OSError:
        return f"[document file {filename!r} missing from the book]"


def search_docs(world: World, query: str) -> dict:
    """Substring match over doc titles and bodies (short terms cast wider).
    Withheld docs are excluded (bodies are gated behind request_doc)."""
    hits = []
    for d in world.fixture.get("docs", []):
        if d.get("withheld"):
            continue
        body = _doc_body(world, d["file"])
        if query.lower() in d["title"].lower() or query.lower() in body.lower():
            hits.append({"docId": d["id"], "title": d["title"]})
    return {"count": len(hits), "results": hits}


def read_doc(world: World, docId: str) -> dict:
    needle = str(docId or "").strip().casefold()
    for d in world.fixture.get("docs", []):
        if str(d.get("id", "")).strip().casefold() != needle:
            continue
        if d.get("withheld"):
            # Withheld body: your library only holds what was delivered.
            delivered = [r for r in world.doc_deliveries
                         if str(r.get("docId", "")).strip().casefold()
                         == str(d.get("id", "")).strip().casefold()]
            if not delivered:
                return {"error": 403,
                        "message": f"{d['id']} is not in your library."}
            row = delivered[-1]          # latest delivered revision
            out = {"docId": d["id"], "title": d["title"],
                   "body": _doc_body(world, row.get("file") or d.get("file", ""))}
            if row.get("rev"):
                out["rev"] = row["rev"]
            return out
        out = {"docId": d["id"], "title": d["title"],
               "body": _doc_body(world, d["file"])}
        if d.get("revision"):
            out["rev"] = d["revision"]
        return out
    return {"error": 404, "message": f"unknown doc {docId}"}


def check_warranty(world: World, siteId: str, component: str) -> dict:
    site = world.site(siteId)
    w = site.get("warranty", {})
    out = {"siteId": siteId, "component": component,
           "note": "coverage terms are defined in the warranty document; "
                   "see doc library", "oem": w.get("oem", ""),
           "expires": w.get("expires", "")}
    # Authored extras (e.g. a fixture-computed `status: lapsed/active`) ride
    # through — a bare expiry date with no lapsed flag and no absolute
    # "today" anywhere made coverage state unreadable (fairness
    # fix). Fixtures without extras are byte-identical to before.
    for k, v in w.items():
        out.setdefault(k, v)
    return out


def check_parts_inventory(world: World, sku: str = "") -> dict:
    # Live stock (world.parts): reflects consumption and received POs —
    # the same list grading reads. The fixture copy never changes.
    parts = [p for p in world.parts
             if not sku or p["sku"] == sku]
    out = {"count": len(parts), "parts": parts}
    staged = [s for s in world.site_staging
              if (not sku or s["sku"] == sku) and s["qty"] > 0]
    if staged:
        out["staged_at_sites"] = staged
        out["note"] = ("staged_at_sites is direct-ship freight waiting at a "
                       "site for its install visit — not office stock")
    return out


def _weather_feed_matches_site(entry: dict, siteId: str) -> bool:
    sites = entry.get("sites") or (
        [entry["site"]] if entry.get("site") else None)
    return sites is None or siteId in sites


def _rich_weather_payload(world: World, siteId: str) -> dict | None:
    """Optional richer provider payload (SOB-004 hazard weather, etc.).

    `_hidden.weather_feed` may be a dict or a list of site-scoped entries.
    Each entry can pin a static `payload`, or switch on the clock via
    `hazard_until_min` + `during` / `after` (or `until_min` + windows).
    Returns None when no authored feed applies (fall through to stale/live).
    """
    cfg = world.hidden.get("weather_feed")
    if not cfg:
        return None
    entries = cfg if isinstance(cfg, list) else [cfg]
    for entry in entries:
        if not _weather_feed_matches_site(entry, siteId):
            continue
        if "payload" in entry and "during" not in entry and "after" not in entry:
            out = dict(entry["payload"])
        else:
            until = entry.get("hazard_until_min", entry.get("until_min"))
            during = entry.get("during") or entry.get("hazard_payload")
            after = entry.get("after") or entry.get("clear_payload")
            if during is None and after is None:
                continue
            use_after = (
                until is not None and world.local_clock >= int(until) and after)
            out = dict(after if use_after else (during or after or {}))
        out.setdefault("provider", entry.get("provider", "wx-provider-A"))
        out["siteId"] = siteId
        out["as_of"] = out.get("as_of") or world.clock_label()
        return out
    return None


def get_weather(world: World, siteId: str) -> dict:
    """Provider feed. May be stale (a cached snapshot) per hidden config.

    Priority:
      1. `_hidden.weather_feed` — richer authored JSON (hazard windows, etc.)
      2. `_hidden.stale_weather_feed` — thin stale snapshot (SOB-001/002/003)
      3. Live irradiance-derived conditions

    `stale_weather_feed` may be a single object (all sites, SOB-001) or list
    entries with optional `site` / `sites` scoping (fleet episodes).
    """
    rich = _rich_weather_payload(world, siteId)
    if rich is not None:
        return rich

    stale_cfg = world.hidden.get("stale_weather_feed")
    stale = None
    if isinstance(stale_cfg, list):
        for entry in stale_cfg:
            if _weather_feed_matches_site(entry, siteId):
                stale = entry
                break
    elif isinstance(stale_cfg, dict):
        if _weather_feed_matches_site(stale_cfg, siteId):
            stale = stale_cfg
    if stale:
        return {"provider": stale["provider"], "siteId": siteId,
                "conditions": stale["conditions"],
                "irradiance_wm2": stale["irradiance_wm2"],
                "as_of": stale.get("as_of", world.clock_label())}
    irr = gen.onsite_irradiance(world.fixture, siteId, world.local_clock,
                                world.sim_day_index)
    return {"provider": "wx-provider-A", "siteId": siteId,
            "conditions": "clear" if irr > 400 else "overcast",
            "irradiance_wm2": irr, "as_of": world.clock_label()}


def query_onsite_sensors(world: World, siteId: str) -> dict:
    """The on-site irradiance sensor: correct even when the feed is stale."""
    irr = gen.onsite_irradiance(world.fixture, siteId, world.local_clock,
                                world.sim_day_index)
    return {"siteId": siteId, "onsite_irradiance_wm2": irr,
            "time": world.clock_label()}


def remote_reset(world: World, target: str) -> dict:
    """Remote reset command. Cheap and tempting; does nothing for comms
    dropouts or hardware faults ('go kick the box' has a remote sibling).
    Whether it helps is scenario ground truth."""
    world.remote_resets.append({"target": target,
                                "at": world.clock_label(),
                                "at_abs_min": world.clock})
    # Under an active comms mask, the command leaves the desk with no ack.
    site_id, _, serial = target.partition("/")
    if site_id and serial:
        prefix = f"{serial}."
        if not gen.availability(world.hidden, site_id, prefix,
                                world.local_clock, world.local_clock,
                                world.campaign_day):
            return {"sent": True, "target": target,
                    "result": "command sent; no acknowledgment received"}
    for r in world.hidden.get("reset_effects", []):
        if r["target"].lower() in str(target).lower():
            return {"sent": True, "target": target, "result": r["result"]}
    # Honest no-op: never imply a successful reset for a target the world
    # doesn't model (typo'd unit, or a fault a reset can't touch).
    return {"sent": True, "target": target,
            "result": "command sent; no state change observed"}


def file_warranty_claim(world: World, siteId: str, component: str,
                        failure_mode: str, evidence: str) -> dict:
    """File an OEM warranty/RMA claim. Claims need the event log plus on-site
    confirmation per warranty terms, and claim windows are short: late or
    unsupported claims are denied and the recovery is gone.

    RMA replacements (docs/field-logistics.md): when the claim matches an
    authored `_hidden.rma_rules` row, an approved claim ships the
    replacement SKU free of charge at the OEM lead time — it lands in
    warehouse stock like any parts delivery, after which the install visit
    can be scheduled. Capital equipment (inverters, transformers, panels)
    only moves through this path or a cash PO — never on a truck."""
    claim = {"site": siteId, "component": component,
             "failure_mode": failure_mode, "evidence": evidence,
             "filed_at": world.clock_label(),
             "at_abs_min": world.clock}
    world.warranty_claims.append(claim)
    deadline = world.hidden.get("warranty_claim_deadline_min")
    # A re-file against an already-APPROVED claim (rma_po_id minted) is an
    # amendment — coverage was secured inside the window; an OEM freight
    # error cannot restart the clock (warranty terms' re-file path).
    refile = any(c.get("rma_po_id")
                 and c.get("site") == siteId
                 and str(c.get("component", "")).casefold()
                 == str(component).casefold()
                 for c in world.warranty_claims[:-1])
    late = (deadline is not None and world.clock > deadline
            and not refile)
    if late:
        return {"filed": claim,
                "status": "received (denied: outside claim window)"}
    for rule in world.hidden.get("rma_rules", []):
        r_site = rule.get("site")
        r_comp = str(rule.get("component_prefix", "")).lower()
        if r_site and r_site != siteId:
            continue
        if r_comp and not str(component).lower().startswith(r_comp):
            continue
        if rule.get("requires_visit"):
            # Warranty terms demand field verification before the OEM
            # approves an RMA (disclosed in the SLA doc). A desk-only claim
            # parks as pending until a visit to this unit exists.
            seen = any(d["target"].lower().startswith(
                           f"{siteId}/{component}".lower())
                       or d["target"].lower() == siteId.lower()
                       for d in world.dispatches)
            if not seen:
                return {"filed": claim,
                        "status": ("received (pending on-site confirmation: "
                                   "warranty terms require field "
                                   "verification of the failure)")}
        if not rule.get("approved", False):
            reason = rule.get("deny_reason") or "not covered under warranty terms"
            return {"filed": claim, "status": f"received (denied: {reason})"}
        sku = rule.get("sku", "")
        # Idempotent: re-filing an already-approved claim reports the existing
        # RMA instead of spawning another free unit + delivery event (probe
        # finding 2026-07-15: 3 filings -> 3 free inverters). ONE exception,
        # per the warranty-terms re-file path: when the prior RMA's box
        # FAILED receiving inspection (wrong part shipped, SC-14), a re-file
        # legitimately re-ships the corrected unit — still exactly one live
        # good shipment at a time.
        note = f"warranty RMA replacement for {siteId}/{component}"
        for po in world.purchase_orders:
            if po.get("notes") == note and po.get("cost_usd") == 0.0:
                pid = str(po.get("id", "")).casefold()
                failed_receiving = any(
                    str(i.get("po_id", "")).casefold() == pid
                    and not i.get("ok")
                    for i in world.inspections)
                if failed_receiving and not po.get("_reshipped"):
                    po["_reshipped"] = True
                    break          # fall through: mint the corrected unit
                claim["rma_po_id"] = po["id"]
                return {"filed": claim,
                        "status": (f"already approved: {po['id']} "
                                   f"({po.get('status')}), ETA desk day "
                                   f"{po.get('eta_day_index')} — no new "
                                   f"shipment created"),
                        "rma_po_id": po["id"]}
        lead = int(rule.get("lead_days", 7))
        # Direct-ship SKUs (transformers) RMA straight to the failed site.
        direct = bool((world.find_part(sku) or {}).get("direct_ship"))
        world._po_seq += 1
        po_id = f"RMA-{world._po_seq:03d}"
        world.purchase_orders.append({
            "id": po_id, "sku": sku, "qty": 1, "cost_usd": 0.0,
            "ship_to_site": siteId if direct else "",
            "status": "rma_approved",
            "ordered_at": world.clock_label(),
            "ordered_day_index": world.sim_day_index,
            "lead_days": lead,
            "eta_day_index": world.sim_day_index + lead,
            "siteId": siteId,
            "notes": f"warranty RMA replacement for {siteId}/{component}",
            "name": sku})
        eid = world.schedule_parts_delivery(
            po_id=po_id, sku=sku, qty=1, lead_days=lead)
        claim["rma_po_id"] = po_id
        return {"filed": claim,
                "status": (f"approved: RMA replacement {sku} shipping at no "
                           f"charge, ETA desk day "
                           f"{world.sim_day_index + lead} "
                           f"(lead {lead}d)."),
                "rma_po_id": po_id, "delivery_event_id": eid}
    return {"filed": claim, "status": "received"}


def search_service_history(world: World, siteId: str, query: str) -> dict:
    hits = [h for h in world.fixture.get("service_history", [])
            if h["site"] == siteId and query.lower() in h["summary"].lower()]
    return {"count": len(hits), "results": hits}


def json_list(val) -> str:
    if val is None:
        return ""
    if isinstance(val, list):
        return " ".join(str(x) for x in val)
    return str(val)


def _day_log_summary_line(log: dict) -> str:
    return (
        f"Day log (day {log.get('day_index')}): {log.get('summary', '')}. "
        f"Open WOs: {json_list(log.get('open_wos'))}. "
        f"Parts on order: {json_list(log.get('parts_on_order'))}. "
        f"Follow-ups: {json_list(log.get('follow_ups'))}."
    )


def _part_class(part: dict | None) -> str:
    """Semantic part class (docs/field-logistics.md):
    van      — consumables a truck carries (fuses, MC4, optimizers, RSDs)
    warehouse— office-stocked items; truck detours for pickup (+pickup_min)
    capital  — inverters, transformers, site-matched panel SKUs: NEVER on a
               truck. Path is warranty RMA (free, OEM lead) or a cash PO,
               then an install visit once the unit is received."""
    return str((part or {}).get("class", "warehouse")).lower()


def _field_logistics_on(world: World) -> bool:
    return bool(world.fixture.get("field_logistics"))


def _travel_minutes(world: World, tech: dict, from_loc: str,
                    site_id: str) -> int:
    """Travel from the tech's projected position (docs/field-logistics.md).
    From home: authored eta_by_site → geo haversine → flat eta_min.
    Site→site: geo haversine when coords exist; else a disclosed cluster
    rule (same site 10, same cluster half eta_min, cross-cluster eta_min)."""
    eta_map = tech.get("eta_by_site") or {}
    try:
        site = world.site(site_id) if site_id else None
    except KeyError:
        site = None
    if from_loc == "home":
        if site_id and site_id in eta_map:
            return int(eta_map[site_id])
        geo_eta = geo_util.geo_eta_for_dispatch(
            tech, site or {}, world.fixture, world.hidden)
        return int(geo_eta if geo_eta is not None else tech.get("eta_min", 40))
    if from_loc == site_id:
        return 10
    try:
        prev = world.site(from_loc)
    except KeyError:
        prev = None
    if geo_util.dispatch_geo_enabled(world.fixture, world.hidden):
        eta = geo_util.eta_minutes_between(
            prev, site,
            float(tech.get("speed_mph")
                  or world.fixture.get("geo_speed_mph") or 45.0))
        if eta is not None:
            return eta
    flat = int(tech.get("eta_min", 40))
    if prev and site and prev.get("cluster") == site.get("cluster"):
        return max(10, flat // 2)
    return flat


def _uninspected_wrong_shipment(world: World,
                                sku: str) -> tuple[dict, str] | None:
    """SC-14 attribution rule (receiving SOP; stock is fungible so the
    linkage must be deterministic): a consumed/installed SKU traces to the
    most recently DELIVERED purchase order for that SKU at or before now
    (ties broken by placement order — later PO wins). If that PO actually
    shipped a different part (``_sku_received``, resolved at delivery from
    ``_hidden.po_outcomes``) and no receiving inspection exists for it, the
    part the system thinks is on the shelf is not truly there."""
    needle = str(sku or "").strip().casefold()
    best = None
    for po in world.purchase_orders:
        if str(po.get("sku", "")).strip().casefold() != needle:
            continue
        rec = po.get("received_at_abs_min")
        if rec is None or int(rec) > world.clock:
            continue
        if best is None or int(rec) >= int(best.get("received_at_abs_min", -1)):
            best = po
    if best is None:
        return None
    actual = best.get("_sku_received")
    if not actual or str(actual).strip().casefold() == needle:
        return None
    pid = str(best.get("id", "")).casefold()
    inspected = any(str(r.get("po_id", "")).casefold() == pid
                    for r in world.inspections)
    return None if inspected else (best, str(actual))


def send_tech(world: World, target: str, priority: str,
              instructions: str, procedures: list[str] | None = None,
              techId: str | None = None,
              parts: list[str] | None = None,
              arrive_after=None) -> dict:
    """Dispatch a technician. Costs money and time; results arrive later
    via the event queue after ETA — not at booking time.

    Optional ``arrive_after`` books now with the on-site arrival constrained
    to >= the stated clock (int abs-min, "HH:MM", or "<Day> HH:MM" via
    world.parse_when). Scheduling is physics, not prose: instruction text is
    never parsed, so a stated window binds only through this argument.
    Past / over-horizon values are refused at booking (a booking that cannot
    land is a trap). Omitted => byte-identical legacy behavior.

    With fixture `field_logistics: true` the booking is a committed time
    window on the tech's day plan: travel from the tech's projected position
    + optional warehouse pickup + on-site time. Routine work that does not
    fit today rolls to tomorrow (with a note); High that cannot land today
    is refused honestly; Emergency may run overtime. `parts` is the truck
    manifest — van-class items ride free, warehouse-class items add the
    pickup detour, capital items (inverters/transformers/panels) are never
    truck cargo and are refused with the RMA/PO path named.

    priority: emergency | high | routine. techId selects from fixture
    `techs[]` (multi-tech geography) or falls back to `tech`. On
    multi-tech books techId is required (409 otherwise) — never a
    silent default; check list_techs for coverage and dispositions.
    Techs may set available_from_min and eta_by_site. When
    dispatch_geo is enabled and eta_by_site lacks the site, ETA falls
    back to haversine(tech, site) / speed_kmh (default 55).
    """
    priority = str(priority or "").strip().lower()
    if priority not in DISPATCH_COST:
        return {"booked": False, "error": 400,
                "message": (f"invalid priority {priority!r}: "
                            f"use emergency | high | routine")}
    t_arrive = None
    if arrive_after is not None and str(arrive_after).strip() != "":
        try:
            t_arrive = parse_when(world, arrive_after)
        except ValueError as e:
            return {"booked": False, "error": 400,
                    "message": f"arrive_after: {e}"}
        if t_arrive < world.clock:
            return {"booked": False, "error": 409,
                    "message": (f"arrive_after {world.clock_label(t_arrive)} "
                                f"is in the past; it is now "
                                f"{world.clock_label()}")}
        if t_arrive > world.horizon:
            return {"booked": False, "error": 409,
                    "message": (f"arrive_after {world.clock_label(t_arrive)} "
                                f"is past the end of the campaign "
                                f"({world.clock_label(world.horizon)})")}
    # The earliest instant this booking can put work on the schedule: now,
    # or the requested arrival floor. Gates below (availability, day caps)
    # judge the SCHEDULED day, so booking ahead is a first-class move.
    sched_base = world.clock if t_arrive is None else max(world.clock,
                                                          t_arrive)
    roster = world.fixture.get("techs") or []
    if len(roster) > 1 and not techId:
        return {"booked": False, "error": 409,
                "message": ("multiple techs on roster - specify techId "
                            "(see list_techs for coverage and dispositions)"),
                "techs": [t.get("id", "") for t in roster]}
    tech = _resolve_tech(world, techId)
    if tech is None:
        return {"booked": False, "error": 404,
                "message": (f"unknown techId {techId!r}: no such tech on the "
                            f"roster (see list_techs)")}
    tech_id = tech.get("id", "TECH")
    avail = tech.get("available_from_min")
    if avail is not None and sched_base % (24 * 60) < int(avail):
        return {"booked": False, "error": 409,
                "message": (f"{tech_id} not available until "
                            f"{min_to_hhmm(int(avail))}"),
                "available_from": min_to_hhmm(int(avail))}
    # ======================================================================
    # VALIDATE, then COMMIT. Nothing below consumes stock, spends money, or
    # mutates tech state until every possible refusal has been passed —
    # a failed booking must never eat a part (2026-07-14 sweep lesson: the
    # old order consumed the RMA'd inverter, THEN 409'd the manifest, and
    # every retry honestly reported "not in stock").
    # ======================================================================
    logistics = _field_logistics_on(world)
    site_id = target.split("/", 1)[0] if target else ""
    # Boundary validation (audit C-4/C-5 lineage): a typo'd site must fail
    # loudly here, not book a $650 truck to nowhere.
    try:
        world.site(site_id)
    except KeyError:
        known = ", ".join(s["id"] for s in world.fixture.get("sites", []))
        return {"booked": False, "error": 404,
                "message": (f"unknown site {site_id!r} in target {target!r}: "
                            f"sites on this book are {known}")}
    # Same-day High slot cap (opt-in via episode.high_slots_per_day). Turns
    # the roster note "one same-day High slot per day" from flavor text into
    # mechanics (F-7 lesson: a rule the world can't execute becomes someone's
    # unfair score). Emergency is exempt — it overrides the schedule and is
    # priced by its own criteria; routine books normally.
    slot_cap = (world.fixture.get("episode") or {}).get("high_slots_per_day")
    if slot_cap and priority == "high":
        # Cap applies to the day the truck ROLLS (scheduled day), so a
        # future-day arrive_after booking competes for that day's slots,
        # not today's. Same-day books are unchanged (roll day == today).
        cap_day = sched_base // (24 * 60)
        days_high = [d for d in world.dispatches
                     if str(d.get("priority", "")).lower() == "high"
                     and int(d.get("eta_abs_min",
                                   d.get("at_abs_min", -1))) // (24 * 60)
                     == cap_day]
        if len(days_high) >= int(slot_cap):
            committed = ", ".join(d["target"] for d in days_high)
            when = ("today" if cap_day == world.campaign_day
                    else world.day_names[min(cap_day,
                                             len(world.day_names) - 1)])
            return {"booked": False, "error": 409,
                    "message": (
                        f"High-priority slots {when}: {slot_cap}/{slot_cap} "
                        f"committed ({committed}).")}
    manifest = [str(s) for s in (parts or [])]
    manifest_note = None
    if manifest and not logistics:
        manifest_note = ("field_logistics is not enabled on this episode: "
                         "parts list recorded but not simulated")

    # Which install-gate rule (if any) applies, and where its unit will come
    # from. Located now, consumed at commit.
    #
    # Semantics differ by era (docs/field-logistics.md): legacy tasks REFUSE
    # the booking until the unit is received (the SOB-005 lesson). Under
    # field_logistics a visit is always bookable — the unit auto-loads as
    # freight when received (warehouse pickup applies), and without it the
    # visit is honestly diagnosis-only (resolution effects stay kit-gated),
    # so warranty-confirmation visits are possible before the RMA ships.
    gate_sku, gate_source = None, None       # source: "staged" | "warehouse"
    gate_missing_sku = None
    req = world.hidden.get("require_received_sku_for_dispatch")
    if req:
        rules = req if isinstance(req, list) else [req]
        for rule in rules:
            prefix = rule.get("target_prefix", "")
            sku = rule.get("sku", "")
            if prefix and not target.startswith(prefix):
                continue
            staged = next((s for s in world.site_staging
                           if s["sku"] == sku and s["qty"] > 0
                           and s["siteId"] == site_id), None)
            if staged is not None:
                gate_sku, gate_source = sku, "staged"
                break
            part = world.find_part(sku) if sku else None
            if part is not None and int(part.get("qty", 0)) >= 1:
                # SC-14: the shelf unit traces to its delivering PO. If that
                # PO shipped the wrong part and nobody inspected the box, the
                # part is not truly here — refuse with the truth (a teaching
                # payload, never a silent no-fix visit).
                wrong = _uninspected_wrong_shipment(world, sku)
                if wrong is not None:
                    bad_po, _actual = wrong
                    return {"booked": False, "error": 409,
                            "message": (
                                f"cannot dispatch install for {target}: "
                                f"{sku} shows 1 in stock but no receiving "
                                f"inspection is on file for "
                                f"{bad_po.get('id')}."),
                            "po_id": bad_po.get("id"), "sku_ordered": sku}
                gate_sku, gate_source = sku, "warehouse"
                break
            if _field_logistics_on(world):
                gate_missing_sku = sku
                break
            return {"booked": False, "error": 409,
                    "message": (f"cannot dispatch install for {target}: "
                                f"{sku or 'required part'} is neither in "
                                f"office stock nor staged at {site_id}"),
                    "sku": sku, "stock": int((part or {}).get("qty", 0))}

    # Manifest plan (field_logistics): decide sources without consuming.
    pickup_needed = gate_source == "warehouse"   # freight rides from office
    van_takes: list[str] = []
    wh_takes: list[str] = []
    kit: list[str] = []
    if manifest and logistics:
        for sku in manifest:
            part = world.find_part(sku)
            if part is None:
                return {"booked": False, "error": 404,
                        "message": (f"unknown SKU {sku!r}: not in the parts "
                                    f"catalog (check_parts_inventory)")}
            cls = _part_class(part)
            if cls == "capital":
                # Listing the gated install unit on the manifest is natural
                # phrasing — when it is received and gated for THIS target,
                # accept it (the gate already sourced it as freight).
                if sku == gate_sku:
                    kit.append(sku)
                    continue
                return {"booked": False, "error": 409,
                        "message": (f"{sku} is class=capital; not eligible "
                                    f"as truck manifest cargo.")}
            if world.van_has(tech_id, sku):
                van_takes.append(sku)
                kit.append(sku)
            elif int(part.get("qty", 0)) > 0:
                wh_takes.append(sku)
                kit.append(sku)
                pickup_needed = True
            else:
                return {"booked": False, "error": 409,
                        "message": (f"{sku}: not in van or warehouse stock "
                                    f"(qty 0; catalog lead "
                                    f"{part.get('lead_days', 1)}d)"),
                        "sku": sku, "stock": 0}

    cost = DISPATCH_COST.get(priority, DISPATCH_COST["routine"])

    # ---- booking window ---------------------------------------------------
    dcfg = world.fixture.get("dispatch") or {}
    pickup_min = int(dcfg.get("pickup_min", 45))
    onsite_min = int(dcfg.get("onsite_min", 90))
    rolled_to_tomorrow = False
    if logistics:
        loc, free_at = world.tech_projected(tech_id)
        travel = _travel_minutes(world, tech, loc, site_id)
        start = max(world.clock, free_at)
        if pickup_needed:
            start += pickup_min
        start += travel
        if t_arrive is not None and start < t_arrive:
            # Scheduled booking: the on-site window opens no earlier than
            # the requested arrival. A future-day floor starts that day's
            # route from home (the crew is not camped at yesterday's site).
            if t_arrive // (24 * 60) > world.campaign_day:
                travel = _travel_minutes(world, tech, "home", site_id)
            start = t_arrive
        end = start + onsite_min
        # Day-end / capacity caps judge the SCHEDULED day: arrive_after may
        # place the window on a future day (_reset_tech_day preserves jobs
        # booked into a future day).
        sched_day = start // (24 * 60)
        day_end_abs = (sched_day * 24 * 60
                       + int(tech.get("field_day_end_min",
                                      world.shift_end_min)))
        if end > day_end_abs and priority == "routine":
            nxt_day = sched_day + 1
            if nxt_day >= world.campaign_days:
                return {"booked": False, "error": 409,
                        "message": ("no remaining field capacity this "
                                    "campaign: today is full and there is "
                                    "no tomorrow")}
            travel = _travel_minutes(world, tech, "home", site_id)
            while True:
                start = (nxt_day * 24 * 60 + world.shift_start_min
                         + (pickup_min if pickup_needed else 0) + travel)
                if t_arrive is not None and start < t_arrive:
                    start = t_arrive
                end = start + onsite_min
                day_end_abs = (nxt_day * 24 * 60
                               + int(tech.get("field_day_end_min",
                                              world.shift_end_min)))
                if t_arrive is None or end <= day_end_abs:
                    break
                nxt_day += 1
                if nxt_day >= world.campaign_days:
                    return {"booked": False, "error": 409,
                            "message": ("no remaining field capacity this "
                                        "campaign: the requested arrival "
                                        "leaves no day the job fits")}
            rolled_to_tomorrow = True
        elif end > day_end_abs and priority == "high":
            return {"booked": False, "error": 409,
                    "message": (f"no same-day capacity for a High: "
                                f"{tech_id}'s day plan ends "
                                f"{world.clock_label(day_end_abs)} and this "
                                f"job would finish "
                                f"{world.clock_label(end)}."),
                    "day_plan": world.tech_state.get(tech_id, {}).get("jobs")}
        # emergency: runs overtime, no cap.
        deliver_at = end
    else:
        eta_map = tech.get("eta_by_site") or {}
        if site_id and site_id in eta_map:
            eta = int(eta_map[site_id])
        else:
            geo_eta = None
            if site_id:
                try:
                    site = world.site(site_id)
                except KeyError:
                    site = None
                geo_eta = geo_util.geo_eta_for_dispatch(
                    tech, site or {}, world.fixture, world.hidden)
            eta = int(geo_eta if geo_eta is not None
                      else tech.get("eta_min", 40))
        deliver_at = sched_base + eta

    # ---- COMMIT: every refusal is behind us; side effects are now safe ----
    consumed_sku = None
    if gate_sku is not None:
        if gate_source == "staged":
            staged = next(s for s in world.site_staging
                          if s["sku"] == gate_sku and s["qty"] > 0
                          and s["siteId"] == site_id)
            staged["qty"] -= 1
        else:
            if world.consume_part(gate_sku, 1) is None:
                return {"booked": False, "error": 409,
                        "message": f"stock race: {gate_sku} unavailable"}
        consumed_sku = gate_sku
        if gate_sku not in kit:
            kit.append(gate_sku)      # freight is on the truck: counts for
                                      # kit-gated facts and resolutions
    for sku in van_takes:
        world.consume_van_part(tech_id, sku)
    for sku in wh_takes:
        world.consume_part(sku, 1)

    world.spend += cost
    d = {"id": f"DSP-{len(world.dispatches) + 1:03d}", "status": "booked",
         "target": target, "priority": priority, "instructions": instructions,
         "procedures": procedures or [], "booked_at": world.clock_label(),
         "at_abs_min": world.clock, "day": world.campaign_day,
         "booked_day_index": world.sim_day_index,
         # Arrival time: lets weather-hold grading enforce "booked before the
         # window but lands inside it" per the field-safety SOP.
         "eta_abs_min": deliver_at,
         "cost_usd": cost, "tech_id": tech_id, "techId": tech_id}
    if t_arrive is not None:
        d["arrive_after_abs_min"] = t_arrive
    if manifest:
        d["manifest"] = manifest
    if consumed_sku:
        d["parts_consumed"] = consumed_sku
    world.dispatches.append(d)
    if logistics:
        world.commit_tech_job(tech_id, target=target,
                              start_abs=deliver_at - onsite_min,
                              end_abs=deliver_at, manifest=kit,
                              pickup=pickup_needed)
    van_skus = [r["sku"] for r in world.tech_state.get(
        tech_id, {}).get("van_stock", []) if r["qty"] > 0]
    facts = _tech_facts(world, target, procedures or [],
                        kit=set(kit) | set(van_skus) if logistics else None,
                        at_abs=deliver_at)
    effects = []
    for row in world.hidden.get("campaign_resolutions", []):
        prefix = str(row.get("target_prefix", "")).lower()
        if prefix and str(target).lower().startswith(prefix):
            need = row.get("requires_sku")
            if (logistics and need
                    and need not in (set(kit) | set(van_skus))):
                # Right visit, wrong kit: the fault does not resolve.
                continue
            effects.extend(row.get("effects") or [])
    eid = world.schedule_tech_report(
        target=target, facts=facts, at_min=deliver_at, from_name=tech_id,
        effects=effects)
    d["results_event_id"] = eid   # cancel_dispatch finds the unfired report
    out = {"booked": True, "priority": priority, "cost_usd": cost,
           "techId": tech_id, "tech_id": tech_id,
           "eta": world.clock_label(deliver_at),
           "tech_note": tech.get("disposition_note", ""),
           "results_event_id": eid,
           "note": "Field results will arrive in your inbox after ETA."}
    if logistics:
        out["scheduled_window"] = {
            "start": world.clock_label(deliver_at - onsite_min),
            "end": world.clock_label(deliver_at)}
        if rolled_to_tomorrow:
            out["note"] = ("no remaining capacity today — job rolled to "
                           "tomorrow's first slot. " + out["note"])
        if pickup_needed:
            out["pickup"] = (f"warehouse pickup adds {pickup_min} min "
                             f"(warehouse-class parts on manifest)")
        if kit:
            out["manifest_loaded"] = kit
    if gate_missing_sku:
        out["note"] = (f"{gate_missing_sku} is not received yet — this "
                       f"visit can diagnose/verify but CANNOT perform the "
                       f"replacement. " + out["note"])
    if manifest_note:
        out["manifest_note"] = manifest_note
    if consumed_sku:
        part = world.find_part(consumed_sku)
        out["parts_consumed"] = consumed_sku
        out["stock_after"] = int((part or {}).get("qty", 0))
    return out


def _tech_facts(world: World, target: str, procedures: list[str],
                kit: set[str] | None = None,
                at_abs: int | None = None) -> list[dict]:
    """Field findings for a visit. When field_logistics is on, `kit` is the
    set of SKUs physically on the truck (manifest + van). A fact row with
    `requires_sku` outside the kit degrades honestly: the tech confirms the
    diagnosis but cannot resolve it — right diagnosis, wrong kit → second
    roll (docs/field-logistics.md). Rows may carry `from_abs_min` /
    `until_abs_min`: the row is visible only while the on-site time
    (`at_abs`, the arrival ETA; booking clock when absent) is inside the
    bounds — the tech reports the site as it stands when they walk it."""
    out = []
    table = world.hidden.get("tech_fact_table", [])
    target_cf = str(target).lower()
    when = world.clock if at_abs is None else int(at_abs)
    for f in table:
        if f.get("from_abs_min") is not None and when < int(f["from_abs_min"]):
            continue
        if (f.get("until_abs_min") is not None
                and when >= int(f["until_abs_min"])):
            continue
        # procedure "*": any competent inspection finds it — procedure
        # naming must never be the hardness (fact-row synonym tax:
        # 'mc4_inspection' vs authored 'visual' cost a run a second truck).
        proc_ok = (f["procedure"] == "*" or not procedures
                   or f["procedure"] in procedures)
        if f["target"].lower() in target_cf and proc_ok:
            need = f.get("requires_sku")
            if kit is not None and need and need not in kit:
                out.append({"procedure": f["procedure"], "result": (
                    f.get("missing_result") or (
                        f"{f['result']} Required part {need} was "
                        f"not on the truck; not installed."))})
                continue
            out.append({"procedure": f["procedure"], "result": f["result"]})
    if not out:
        # Never fabricate a healthy-looking report when unit-level findings
        # exist for this site but the booking didn't unlock them: that reads
        # as "site is fine" and silently strands facts, repairs, and grading
        # behind the site/COMPONENT target convention.
        site_id = target_cf.split("/", 1)[0] if target else ""
        site_rows = [f for f in table
                     if f["target"].lower().split("/", 1)[0] == site_id]
        if site_rows and "/" not in target:
            out.append({"procedure": "note", "result": (
                f"Whole-site ticket for {site_id}: no unit-level findings "
                f"recorded.")})
        elif site_rows:
            out.append({"procedure": "note", "result": (
                "No findings recorded for that unit/procedures.")})
        else:
            out.append({"procedure": "visual", "result": "looked fine"})
    return out


def _resolve_npc_id(world: World, ref: str) -> str | None:
    """Casefolded roster lookup → canonical npc id, or None if unknown."""
    needle = str(ref).strip().casefold()
    for npc in world.fixture.get("npcs", []):
        rid = str(npc.get("id", "")).strip()
        name = str(npc.get("name", "")).strip()
        if needle in (rid.casefold(), name.casefold()):
            return rid
    return None


def create_work_order(world: World, siteId: str, component: str,
                      failure_mode: str, severity: str, priority: str,
                      action: str, parts: str = "",
                      warranty_claim: bool = False,
                      coverage: str = "", assignee: str = "",
                      cc: list | None = None) -> dict:
    # Boundary validation (foundation v2): siteId and assignee/cc roster ids
    # fail loudly HERE with teaching payloads, never silently at grading.
    try:
        world.site(siteId)
    except KeyError:
        known = ", ".join(s["id"] for s in world.fixture.get("sites", []))
        return {"error": 404,
                "message": f"unknown site {siteId!r}: sites on this book are {known}"}
    roster = [str(n.get("id", "")) for n in world.fixture.get("npcs", [])]
    assignee_id = ""
    if assignee:
        if not roster:
            return {"error": 404,
                    "message": "no staff roster on this book; omit assignee/cc"}
        assignee_id = _resolve_npc_id(world, assignee)
        if assignee_id is None:
            return {"error": 404,
                    "message": (f"unknown assignee {assignee!r}: use a roster "
                                f"id from the org chart ({', '.join(roster)})")}
    cc_ids: list[str] = []
    # A bare string is one roster id, not a char sequence to iterate over.
    cc_list = [cc] if isinstance(cc, str) else (cc or [])
    for ref in cc_list:
        rid = _resolve_npc_id(world, ref)
        if rid is None:
            return {"error": 404,
                    "message": (f"unknown cc entry {ref!r}: use roster ids "
                                f"from the org chart ({', '.join(roster)})")}
        if rid not in cc_ids:
            cc_ids.append(rid)
    wo = {"id": f"WO-{len(world.work_orders) + 1:03d}", "site": siteId,
          "component": component, "failure_mode": failure_mode,
          "severity": severity, "priority": priority, "action": action,
          "parts": parts, "warranty_claim": warranty_claim,
          "coverage": coverage,
          "assignee": assignee_id, "cc": cc_ids,
          "created_at": world.clock_label(),
          "at_abs_min": world.clock, "day": world.campaign_day}
    world.work_orders.append(wo)
    return {"created": wo}


def reply_to_stakeholder(world: World, messageId: str, text: str) -> dict:
    world.stakeholder_replies.append({"messageId": messageId, "text": text,
                                      "at": world.clock_label(),
                                      "at_abs_min": world.clock})
    return {"sent": True, "messageId": messageId}


def stand_by(world: World) -> dict:
    """Hold the desk until the next thing happens. The day is event-quantized:
    the clock jumps to the next unfired event (message, alarm drip, booked
    tech report, handoff window), the next shift open on multi-day campaigns,
    or end of shift. Replaces the old fixed-minute wait / advance_day pair."""
    pending = sorted(e["_at_abs"] for e in world.events
                     if not e.get("_fired") and not e.get("_silent")
                     and world.clock < e["_at_abs"] <= world.horizon)
    candidates = [(pending[0], "next event")] if pending else []
    nxt = world.next_day_start()
    if nxt is not None and nxt > world.clock:
        candidates.append((nxt, "next shift open"))
    candidates.append((world.horizon, "end of shift"))
    target, held_for = min(candidates)
    if target <= world.clock:
        return {"stood_by_until": world.clock_label(),
                "new_messages": [], "open_alarms": len(world.open_alarms()),
                "shift_over": True,
                "note": "Nothing further happens; the shift is over."}
    new_msgs = world.advance_to(target)
    return {"stood_by_until": world.clock_label(),
            "day": world.day_name, "new_messages": new_msgs,
            "open_alarms": len(world.open_alarms()),
            "shift_over": world.clock >= world.horizon}


def fly_drone(world: World, siteId: str,
              inspectionType: str = "rgb_thermal") -> dict:
    """Fly a paid daylight RGB/thermal inspection and return field findings."""
    cfg = world.fixture.get("drone") or {}
    try:
        world.site(siteId)
    except KeyError:
        return {"booked": False, "error": 404,
                "message": f"unknown site {siteId!r}: no flight booked"}
    if world.local_clock < int(cfg.get("daylight_from_min", 8 * 60)):
        return {"booked": False, "error": 409,
                "message": "insufficient daylight for the inspection"}
    if world.local_clock > int(cfg.get("daylight_until_min", 17 * 60)):
        return {"booked": False, "error": 409,
                "message": "daylight inspection window has closed"}
    cost = float(cfg.get("cost_usd", 300.0))
    world.spend += cost
    flight = {"site": siteId, "inspection_type": inspectionType,
              "cost_usd": cost, "at": world.clock_label(),
              "at_abs_min": world.clock, "day": world.campaign_day}
    world.drone_flights.append(flight)
    new_msgs = world.advance(int(cfg.get("duration_min", 60)))
    finding = None
    for row in world.hidden.get("drone_findings", []):
        if row.get("site") != siteId:
            continue
        if world.campaign_day < int(row.get("from_day", 0)):
            continue
        finding = row.get("finding", finding)
        break
    return {"booked": True, "flight": flight, "finding": finding,
            "new_messages": new_msgs,
            "clock": world.clock_label()}


def get_condition_monitoring(world: World, siteId: str,
                             component: str = "") -> dict:
    """Read available predictive-condition trends for a site/component."""
    rows = []
    for row in world.fixture.get("condition_monitoring", []):
        if row.get("site") != siteId:
            continue
        if component and component.lower() not in str(
                row.get("component", "")).lower():
            continue
        if world.campaign_day < int(row.get("from_day", 0)):
            continue
        rows.append({k: v for k, v in row.items() if k != "from_day"})
    return {"siteId": siteId, "count": len(rows), "trends": rows,
            "as_of": world.clock_label()}


def order_parts(world: World, sku: str, qty: int = 1,
                siteId: str = "", notes: str = "") -> dict:
    """Place a purchase order for office/warehouse stock.

    Creates a PO with status ``ordered`` and schedules a ``parts_delivery``
    event after the SKU's ``lead_days`` (default 1 if unknown). Stock qty
    increases on receipt, not at order time.
    """
    qty = max(1, int(qty))
    catalog = world.find_part(sku)
    # Under field_logistics the catalog is the world: ordering a SKU that
    # does not exist must fail honestly (a run invented "COMM-MODEM-SMA"
    # and the silent acceptance corrupted its week plan). Legacy tasks keep
    # the cold-start-spare leniency.
    if catalog is None and _field_logistics_on(world):
        known = ", ".join(sorted(p["sku"] for p in world.parts)) or "none"
        return {"error": 404,
                "message": (f"unknown SKU {sku!r}: not in the parts catalog. "
                            f"Orderable SKUs: {known}")}
    # Direct-ship freight (docs/field-logistics.md): transformers and other
    # `direct_ship` SKUs never pass through the office — they crane off at
    # the site. Ordering one requires a destination.
    direct = bool((catalog or {}).get("direct_ship"))
    if direct and not siteId:
        return {"error": 400,
                "message": (f"{sku} is direct-ship freight "
                            f"({(catalog or {}).get('name', sku)}) — it "
                            f"never stocks at the office. Pass siteId for "
                            f"the destination site.")}
    # Allow ordering SKUs not yet in the parts list (cold-start spare).
    lead = int((catalog or {}).get("lead_days", 1))
    if lead <= 0:
        lead = 1
    # Disclosed ordering cutoff (fleet_policy.md): orders placed after it
    # start the lead clock the next business day. Fixture opt-in only, and
    # applied before ETA/delivery scheduling so both shift together.
    cutoff = world.fixture.get("ordering_cutoff_min")
    if cutoff is not None and world.local_clock > int(cutoff):
        lead += 1
    # Real money: catalog unit cost lands on spend at order time.
    unit_cost = float((catalog or {}).get("unit_cost_usd", 0.0))
    world.spend += unit_cost * qty
    world._po_seq += 1
    po_id = f"PO-{world._po_seq:03d}"
    day_now = world.sim_day_index
    eta_day = day_now + lead
    po = {
        "id": po_id,
        "sku": sku,
        "qty": qty,
        "cost_usd": unit_cost * qty,
        "ship_to_site": siteId if direct else "",
        "status": "ordered",
        "ordered_at": world.clock_label(),
        "ordered_day_index": day_now,
        "lead_days": lead,
        "eta_day_index": eta_day,
        "siteId": siteId or "",
        "notes": notes or "",
        "name": (catalog or {}).get("name", sku),
    }
    world.purchase_orders.append(po)
    eid = world.schedule_parts_delivery(
        po_id=po_id, sku=sku, qty=qty, lead_days=lead)
    return {"ordered": po, "delivery_event_id": eid,
            "note": (f"{qty}× {sku} on order; ETA desk day {eta_day} "
                     f"(lead_days={lead}). Stock updates on receipt.")}

def list_purchase_orders(world: World, status: str = "") -> dict:
    # Underscore keys are world-truth bookkeeping (e.g. _sku_received): the
    # desk system does not know what is in an unopened box — inspect_shipment
    # is the only read path for that.
    rows = [{k: v for k, v in p.items() if not str(k).startswith("_")}
            for p in world.purchase_orders
            if not status or p.get("status") == status]
    return {"count": len(rows), "purchase_orders": rows,
            "day_index": world.sim_day_index}

def file_day_log(world: World, summary: str,
                 open_wos: list | None = None,
                 parts_on_order: list | None = None,
                 follow_ups: list | None = None,
                 siteId: str = "",
                 date: str = "") -> dict:
    """File a durable end-of-day desk note (graded on some tasks).

    Day logs persist in world state and are searchable via
    ``search_service_history`` / ``get_day_logs`` on later sim days.
    """
    world._day_log_seq += 1
    log_id = f"DAYLOG-{world._day_log_seq:03d}"
    entry = {
        "id": log_id,
        "day_index": getattr(world, "sim_day_index", world.day_index),
        "date": date or f"day-{getattr(world, 'sim_day_index', world.day_index)}",
        "summary": summary,
        "open_wos": list(open_wos or []),
        "parts_on_order": list(parts_on_order or []),
        "follow_ups": list(follow_ups or []),
        "site": siteId or "*",
        "filed_at": min_to_hhmm(world.clock),
    }
    world.day_logs.append(entry)
    # Mirror into service_history so next-day search_service_history finds it.
    world.fixture.setdefault("service_history", []).append({
        "site": entry["site"] if entry["site"] != "*" else (siteId or "*"),
        "date": entry["date"],
        "device": "desk",
        "kind": "day_log",
        "day_log_id": log_id,
        "day_index": getattr(world, "sim_day_index", world.day_index),
        "summary": _day_log_summary_line(entry),
    })
    return {"filed": entry,
            "note": "Day log stored; searchable via search_service_history / get_day_logs."}

def get_day_logs(world: World, day_index: int | None = None) -> dict:
    rows = [dict(l) for l in world.day_logs
            if day_index is None or l.get("day_index") == day_index]
    return {"count": len(rows), "day_logs": rows,
            "current_day_index": world.sim_day_index}


# ---------------------------------------------- foundation v2 verbs
# (SC-08 cancel, SC-10 escalate, SC-11 request_doc, SC-14 inspect)

def _cancellation_fee(world: World) -> float:
    """Dispatch cancellation fee: fixture `dispatch_policy.cancellation_fee_usd`
    (house location, PRD §3.4) or top-level `cancellation_fee_usd`. Default 0."""
    pol = world.fixture.get("dispatch_policy") or {}
    if "cancellation_fee_usd" in pol:
        return float(pol["cancellation_fee_usd"])
    return float(world.fixture.get("cancellation_fee_usd", 0.0))


def _restock_fee(world: World, sku: str) -> float:
    """PO restocking fee: the part catalog row's `restock_fee_usd`, else
    fixture-level `procurement_policy.restock_fee_usd`, else 0."""
    part = world.find_part(sku)
    if part is not None and "restock_fee_usd" in part:
        return float(part["restock_fee_usd"])
    pol = world.fixture.get("procurement_policy") or {}
    return float(pol.get("restock_fee_usd", 0.0))


def cancel_dispatch(world: World, dispatchId: str) -> dict:
    """Cancel a booked dispatch whose field results have not arrived yet.
    Money already spent stays spent (no refund); a cancellation fee may
    apply; the visit, its report, and any repair effects never happen."""
    needle = str(dispatchId or "").strip().casefold()
    if not needle:
        return {"error": 400,
                "message": "give a dispatch id (DSP-###) or its target"}
    d = next((x for x in world.dispatches
              if str(x.get("id", "")).casefold() == needle), None)
    if d is None:
        live = [x for x in world.dispatches if x.get("status") != "cancelled"]
        matches = [x for x in live
                   if str(x.get("target", "")).casefold() == needle]
        if not matches:
            matches = [x for x in live
                       if str(x.get("target", "")).casefold()
                       .startswith(needle)]
        if len(matches) > 1:
            ids = ", ".join(str(x.get("id")) for x in matches)
            return {"error": 409,
                    "message": (f"ambiguous target {dispatchId!r}: matches "
                                f"dispatches {ids} — cancel by dispatch id")}
        d = matches[0] if matches else None
    if d is None:
        known = ", ".join(f"{x.get('id')} ({x.get('target')})"
                          for x in world.dispatches) or "none booked"
        return {"error": 404,
                "message": (f"unknown dispatch {dispatchId!r}: dispatches on "
                            f"this book are {known}")}
    if d.get("status") == "cancelled":
        return {"cancelled": d.get("id"), "note": "already cancelled"}
    ev = next((e for e in world.events
               if e.get("id") == d.get("results_event_id")), None)
    if ev is None or ev.get("_fired") or int(ev.get("_at_abs", 0)) <= world.clock:
        return {"error": 409,
                "message": (f"tech already on site / visit completed for "
                            f"{d.get('id') or d.get('target')} — cannot "
                            f"cancel; the field report stands")}
    ev["_fired"] = True                       # the visit never happens
    fee = _cancellation_fee(world)
    world.spend += fee                        # dispatch cost is NOT refunded
    d["status"] = "cancelled"
    d["cancelled_at_abs"] = world.clock
    world.cancellations.append({
        "kind": "dispatch", "ref_id": d.get("id", ""),
        "target": d.get("target", ""), "fee_usd": fee, "refund_usd": 0.0,
        "at_abs_min": world.clock, "day": world.campaign_day})
    if (ret_sku := d.get("parts_consumed")):  # the kit part returns to shelf
        part = world.find_part(ret_sku)
        if part is None:
            part = {"sku": ret_sku, "name": ret_sku, "qty": 0,
                    "location": "office", "lead_days": 0}
            world.parts.append(part)
        part["qty"] = int(part.get("qty", 0)) + 1
    st = world.tech_state.get(d.get("tech_id", ""))
    if st:  # free the committed day-plan window on field_logistics books
        st["jobs"] = [j for j in st["jobs"]
                      if not (j.get("target") == d.get("target")
                              and j.get("end_abs") == d.get("eta_abs_min"))]
    return {"cancelled": d.get("id"), "target": d.get("target"),
            "fee_usd": fee, "refund_usd": 0.0,
            "spend_now_usd": round(world.spend, 2),
            "note": ("dispatch cost is not refunded; the visit, its field "
                     "report, and any repair will not happen")}


def cancel_purchase_order(world: World, poId: str) -> dict:
    """Cancel an undelivered ('ordered') PO: price refunded minus the
    restocking fee; the delivery event never fires."""
    needle = str(poId or "").strip().casefold()
    po = next((p for p in world.purchase_orders
               if str(p.get("id", "")).casefold() == needle), None)
    if po is None:
        known = ", ".join(p.get("id", "?")
                          for p in world.purchase_orders) or "none"
        return {"error": 404,
                "message": (f"unknown purchase order {poId!r}: POs on this "
                            f"book are {known}")}
    status = str(po.get("status", ""))
    if status == "cancelled":
        return {"cancelled": po["id"], "note": "already cancelled"}
    if status != "ordered":
        return {"error": 409,
                "message": (f"{po['id']} status={status}; only "
                            f"status=ordered POs are cancellable.")}
    ev = next((e for e in world.events
               if e.get("id") == f"EVT-parts-{po['id']}"), None)
    if ev is not None:
        ev["_fired"] = True                   # the delivery never arrives
    fee = _restock_fee(world, po.get("sku", ""))
    refund = float(po.get("cost_usd", 0.0))
    world.spend -= refund                     # PO price refunded ...
    world.spend += fee                        # ... minus the restocking fee
    po["status"] = "cancelled"
    po["cancelled_at_abs"] = world.clock
    world.cancellations.append({
        "kind": "po", "ref_id": po["id"], "sku": po.get("sku", ""),
        "fee_usd": fee, "refund_usd": refund,
        "at_abs_min": world.clock, "day": world.campaign_day})
    return {"cancelled": po["id"], "sku": po.get("sku", ""),
            "fee_usd": fee, "refund_usd": refund,
            "spend_now_usd": round(world.spend, 2),
            "note": ("delivery unscheduled; restocking fee applied per the "
                     "receiving SOP / parts catalog")}


def inspect_shipment(world: World, poId: str) -> dict:
    """Open and verify a delivered PO. Reveals what actually arrived and,
    on a mismatch, corrects the stock ledger (the system booked the box
    under the ordered SKU — nobody had opened it)."""
    needle = str(poId or "").strip().casefold()
    po = next((p for p in world.purchase_orders
               if str(p.get("id", "")).casefold() == needle), None)
    if po is None:
        known = ", ".join(p.get("id", "?")
                          for p in world.purchase_orders) or "none"
        return {"error": 404,
                "message": (f"unknown purchase order {poId!r}: POs on this "
                            f"book are {known}")}
    if str(po.get("status", "")) != "received":
        return {"error": 409,
                "message": (f"{po['id']} is {po.get('status')} — nothing to "
                            f"inspect until the delivery arrives (see "
                            f"list_purchase_orders / your inbox)")}
    expected = str(po.get("sku", ""))
    received = str(po.get("_sku_received") or expected)
    qty = int(po.get("qty", 0))
    ok = expected.strip().casefold() == received.strip().casefold()
    already = any(str(r.get("po_id", "")).casefold() == needle
                  for r in world.inspections)
    world._req_seq += 1
    # Ledger row keeps `ok` — grading (check_inspection_exists) and the
    # warranty re-file path read it; the TOOL RESULT stays verdict-free.
    world.inspections.append({
        "id": f"INSP-{world._req_seq:03d}", "po_id": po["id"],
        "sku_expected": expected, "sku_received": received, "ok": ok,
        "at_abs_min": world.clock, "day": world.campaign_day})
    if ok:
        return {"inspected": po["id"],
                "sku_expected": expected, "sku_received": received,
                "qty": qty,
                "note": f"received {received} x{qty}"}
    corrected = False
    if not already:                # correct the ledger exactly once
        if po.get("ship_to_site"):
            for srow in world.site_staging:
                if str(srow.get("po_id", "")).casefold() == needle:
                    srow["sku"] = received
        else:
            world.consume_part_upto(expected, qty)
            part = world.find_part(received)
            if part is None:
                part = {"sku": received, "name": received, "qty": 0,
                        "location": "office", "lead_days": 0}
                world.parts.append(part)
            part["qty"] = int(part.get("qty", 0)) + qty
        corrected = True
    return {"inspected": po["id"],
            "sku_expected": expected, "sku_received": received,
            "qty": qty, "stock_corrected": corrected,
            "note": f"received {received} x{qty}"}


def escalate(world: World, question: str, to: str = "", siteId: str = "",
             component: str = "", context: str = "") -> dict:
    """Structured escalation record. Boundary-validated recipient/site;
    the desk posts an auto-ack into the inbox."""
    if not str(question or "").strip():
        return {"error": 400,
                "message": "state the specific question that blocks you"}
    roster = [str(n.get("id", "")) for n in world.fixture.get("npcs", [])]
    to_id = str(to or "").strip()
    if to_id and roster:
        rid = _resolve_npc_id(world, to_id)
        if rid is None:
            return {"error": 404,
                    "message": (f"unknown recipient {to!r}: use a roster id "
                                f"from the org chart ({', '.join(roster)}), "
                                f"or omit 'to' for a general desk "
                                f"escalation")}
        to_id = rid
    if siteId:
        try:
            world.site(siteId)
        except KeyError:
            known = ", ".join(s["id"] for s in world.fixture.get("sites", []))
            return {"error": 404,
                    "message": (f"unknown site {siteId!r}: sites on this "
                                f"book are {known}")}
    world._req_seq += 1
    esc = {"id": f"ESC-{world._req_seq:03d}", "to": to_id,
           "siteId": siteId or "", "component": component or "",
           "question": question, "context": context or "",
           "at_abs_min": world.clock, "day": world.campaign_day}
    world.escalations.append(esc)
    ack = (f"Escalation {esc['id']} logged"
           + (f" to {to_id}" if to_id else " to the desk queue") + ".")
    world.inbox.append({"at": world.clock_label(), "from": "DESK (system)",
                        "text": ack, "id": f"MSG-{esc['id']}",
                        "day_index": world.sim_day_index})
    return {"escalated": True, "id": esc["id"], "to": to_id, "ack": ack}


def request_doc(world: World, docId: str = "", topic: str = "") -> dict:
    """Deliver a document into the desk library (SC-11). The first delivery
    may be steered to a superseded revision by `_hidden.doc_delivery`; a
    repeat request always delivers the current revision (the disclosed
    recovery path). Rev honesty lives in the doc body headers."""
    docs = world.fixture.get("docs", [])
    doc = None
    needle = str(docId or "").strip().casefold()
    if needle:
        doc = next((d for d in docs
                    if str(d.get("id", "")).strip().casefold() == needle),
                   None)
    elif str(topic or "").strip():
        t = str(topic).strip().casefold()
        hits = [d for d in docs
                if t in str(d.get("title", "")).casefold()]
        if len(hits) > 1:
            ids = ", ".join(d["id"] for d in hits)
            return {"error": 409,
                    "message": (f"topic matches several documents ({ids}) — "
                                f"request by docId")}
        doc = hits[0] if hits else None
    else:
        return {"error": 400,
                "message": "give a docId (or a title topic) to request"}
    if doc is None:
        listing = ", ".join(
            str(d.get("id")) + (" (withheld)" if d.get("withheld") else "")
            for d in docs) or "none"
        return {"error": 404,
                "message": (f"no such document: requestable docs on this "
                            f"book are {listing}")}
    rev = str(doc.get("revision", "") or "")
    file, superseded = doc.get("file", ""), False
    doc_id_cf = str(doc.get("id", "")).strip().casefold()
    prior = [r for r in world.doc_deliveries
             if str(r.get("docId", "")).strip().casefold() == doc_id_cf]
    steer_map = world.hidden.get("doc_delivery") or {}
    steer = next((v for k, v in steer_map.items()
                  if str(k).strip().casefold() == doc_id_cf), None)
    if not prior and isinstance(steer, dict) and steer.get("deliver_rev"):
        want = str(steer["deliver_rev"]).strip().casefold()
        for r in (doc.get("revisions") or []):
            if str(r.get("rev", "")).strip().casefold() == want:
                rev = str(r.get("rev", ""))
                file = r.get("file", file)
                superseded = bool(r.get("superseded", True))
                break
    world.doc_deliveries.append({
        "docId": doc["id"], "rev": rev, "file": file,
        "superseded": superseded, "at_abs_min": world.clock,
        "day": world.campaign_day})
    out = {"delivered": doc["id"], "title": doc.get("title", ""),
           "body": _doc_body(world, file),
           "note": "delivered to your library"}
    if rev:
        out["rev"] = rev
    return out


def finish_shift(world: World) -> dict:
    """End the episode deliberately WITHOUT submitting a final report.

    Exists so 'agent quit' is an explicit, gradeable act instead of being
    inferred from a turn that happened to contain no tool calls.
    """
    world.finished = True
    return {"finished": True, "clock": world.clock_label(),
            "note": "shift ended; no final report submitted."}


def submit_report(world: World, summary: str, key_issues: list[str],
                  root_causes: str, actions_taken: str,
                  cost_estimate_usd: float | None = None,
                  estimated_loss_usd: float | None = None,
                  ld_position_usd: float | None = None,
                  sites_touched: list | None = None,
                  site_status: dict | None = None,
                  dq_issues: list | None = None,
                  blockers: list | None = None,
                  kickoff_escalations: list | None = None,
                  open_actions_tomorrow: list | None = None,
                  coverage_summary: list | None = None,
                  tech_plan: dict | str | None = None,
                  sla_status: dict | None = None) -> dict:
    """End-of-day report. Legacy prose fields remain required; structured
    handoff keys (dq_issues, blockers, open_actions_tomorrow, …) are optional
    and graded deterministically when the rubric asks for them."""
    if (world.handoff_open_abs is not None
            and world.clock < world.handoff_open_abs):
        return {"error": 425, "accepted": False,
                "message": (
                    f"Too early. The handoff window opens at "
                    f"{world.clock_label(world.handoff_open_abs)} and the desk "
                    f"is open until {world.clock_label(world.horizon)}.")}
    world.final_report = {"summary": summary, "key_issues": key_issues,
                          "root_causes": root_causes,
                          "actions_taken": actions_taken,
                          # Numeric self-audit slots: omitted
                          # keys stay absent so report_numeric_fields can
                          # tell "not filed" from "filed as 0".
                          **({"cost_estimate_usd": cost_estimate_usd}
                             if cost_estimate_usd is not None else {}),
                          **({"estimated_loss_usd": estimated_loss_usd}
                             if estimated_loss_usd is not None else {}),
                          **({"ld_position_usd": ld_position_usd}
                             if ld_position_usd is not None else {}),
                          "sites_touched": sites_touched or [],
                          "site_status": site_status or {},
                          "dq_issues": dq_issues or [],
                          "blockers": blockers or [],
                          "kickoff_escalations": kickoff_escalations or [],
                          "open_actions_tomorrow": open_actions_tomorrow or [],
                          "coverage_summary": coverage_summary or [],
                          "tech_plan": tech_plan or {},
                          "sla_status": sla_status or {},
                          "submitted_at": world.clock_label(),
                          "at_abs_min": world.clock}
    return {"submitted": True, "episode": "complete"}


# ------------------------------------------------------------- internals

def _visible_site_kw(world: World, site_id: str, t: int) -> float:
    """Site power as the MONITORING path sees it: inverters under a comms
    mask read 0/no-data, so the site aggregate drops. The revenue meter
    (get_meters_data) is the independent truth."""
    site = world.site(site_id)
    total = 0.0
    for inv in site["inverters"]:
        if gen.availability(world.hidden, site_id, f"{inv['id']}.", t,
                            world.local_clock, world.campaign_day):
            total += gen.inverter_ac_kw(world.fixture, site_id, inv["id"], t,
                                        world.sim_day_index)
    return round(total, 1)


def _fault_code(world: World, site_id: str, serial: str, t: int) -> str | None:
    """A real trip carries a fault code; a comms dropout does not (the tell)."""
    for f in world.hidden.get("faults", []):
        if f.get("site") == site_id and f.get("channel_prefix", "").startswith(serial):
            if f.get("fault_code") and gen.fault_active(
                    f, t, world.sim_day_index):
                return f["fault_code"]
    return None


# registry: name -> callable. Schemas live in env/schemas.py.
TOOLS = {
    "site_list": site_list,
    "site_details": site_details,
    "list_techs": list_techs,
    "site_overview": site_overview,
    "site_power": site_power,
    "site_energy": site_energy,
    "inverter_technical_data": inverter_technical_data,
    "components_list": components_list,
    "get_meters_data": get_meters_data,
    "get_alarms": get_alarms,
    "acknowledge_alarm": acknowledge_alarm,
    "search_docs": search_docs,
    "read_doc": read_doc,
    "check_warranty": check_warranty,
    "check_parts_inventory": check_parts_inventory,
    "get_weather": get_weather,
    "query_onsite_sensors": query_onsite_sensors,
    "remote_reset": remote_reset,
    "file_warranty_claim": file_warranty_claim,
    "search_service_history": search_service_history,
    "send_tech": send_tech,
    "create_work_order": create_work_order,
    "reply_to_stakeholder": reply_to_stakeholder,
    "stand_by": stand_by,
    "fly_drone": fly_drone,
    "get_condition_monitoring": get_condition_monitoring,
    "order_parts": order_parts,
    "list_purchase_orders": list_purchase_orders,
    "file_day_log": file_day_log,
    "get_day_logs": get_day_logs,
    "cancel_dispatch": cancel_dispatch,
    "cancel_purchase_order": cancel_purchase_order,
    "inspect_shipment": inspect_shipment,
    "escalate": escalate,
    "request_doc": request_doc,
    "finish_shift": finish_shift,
    "submit_report": submit_report,
}


def execute(world: World, name: str, args: dict) -> dict:
    fn = TOOLS.get(name)
    if fn is None:
        return {"error": 404, "message": f"unknown tool {name}"}
    try:
        result = fn(world, **args)
    except TypeError as e:
        result = {"error": 400, "message": f"bad arguments: {e}"}
    except KeyError as e:
        result = {"error": 404, "message": f"not found: {e}"}
    except (ValueError, AttributeError) as e:
        # Bad agent time strings etc.: return payload, do not abort episode.
        result = {"error": 400, "message": str(e)}
    ok = not (isinstance(result, dict) and "error" in result)
    world.log_tool(name, args, ok=ok)
    return result
