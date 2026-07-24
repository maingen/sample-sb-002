"""World state: fixture + simulated clock + event queue + mutable records.

The World is the single source of truth for one episode. Tools (env/tools.py)
read from and write to it. Nothing here is visible to the agent except through
tool returns.

Determinism contract: same fixture + seed => same world behavior at every
clock value. Only the agent's (sampled) choices vary between rollouts.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

TICK_MIN = 15
MINUTES_PER_DAY = 1440


def load_fixture(task_dir: str | Path) -> dict:
    """Load a task's public fixture.json, merging in _hidden.json under the
    `_hidden` key so every downstream consumer (World.hidden, env/econ.py,
    harness/qa_server.py, env/generator.py) sees the same in-memory shape as
    before the two-file split — only the on-disk layout changed.
    """
    task_dir = Path(task_dir)
    fixture = json.loads((task_dir / "fixture.json").read_text())
    hidden_path = task_dir / "_hidden.json"
    if hidden_path.is_file():
        fixture["_hidden"] = json.loads(hidden_path.read_text())
    return fixture


def hhmm_to_min(s: str) -> int:
    """Parse clock minutes from HH:MM (also tolerates date-prefixed datetimes).

    Agents sometimes pass ISO-ish strings like ``2024-01-01 16:00``; take the
    trailing hour:minute rather than crashing the episode.
    """
    import re
    text = str(s).strip()
    m = re.search(r"(?P<h>\d{1,2}):(?P<m>\d{2})(?::\d{2})?\s*$", text)
    if not m:
        m = re.search(r"(?P<h>\d{1,2}):(?P<m>\d{2})", text)
    if not m:
        raise ValueError(f"expected HH:MM time, got {s!r}")
    return int(m.group("h")) * 60 + int(m.group("m"))


def min_to_hhmm(t: int) -> str:
    """Format a minute-of-day, tolerating absolute campaign minutes."""
    local = int(t) % (24 * 60)
    return f"{local // 60:02d}:{local % 60:02d}"


def parse_when(world: "World", value) -> int:
    """Absolute campaign minute from an agent-stated time.

    Accepts an int/float absolute minute, ``"HH:MM"`` (the next occurrence at
    or after the current clock), or ``"<day name> HH:MM"`` against the
    campaign's day names (e.g. ``"Tuesday 14:00"``). Raises ValueError on
    unparseable input (tools return it as an error payload, never a crash).
    """
    if isinstance(value, bool):
        raise ValueError(f"expected a time, got {value!r}")
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        raise ValueError("expected a time, got an empty string")
    if text.lstrip("+-").isdigit():
        return int(text)
    parts = text.split(None, 1)
    if len(parts) == 2:
        day_cf = parts[0].strip().casefold()
        for i, name in enumerate(world.day_names):
            if str(name).strip().casefold() == day_cf:
                return i * MINUTES_PER_DAY + hhmm_to_min(parts[1])
    local = hhmm_to_min(text)      # raises ValueError on garbage
    cand = world.campaign_day * MINUTES_PER_DAY + local
    if cand < world.clock:
        cand += MINUTES_PER_DAY
    return cand


def harvest_priced_deadlines(task_dir: Path, fixture: dict) -> list[int]:
    """Every absolute campaign minute the task prices (sorted, deduped).

    Sources (shared by World tick injection and scripts/tick_lint.py — one
    harvester, no dual-source drift):
      - fixture ``clock_ticks: [abs_min, ...]`` — authored mirrors for
        deadlines the rubric does not state literally (econ-derived LD
        cliffs, hidden claim windows).
      - rubric.yaml criteria params: ``by_abs_min`` / ``from_abs_min``
        everywhere, plus ``from_min`` / ``until_min`` on
        ``no_dispatch_during_window`` checks (absolute minutes there).
    The rubric lives server-side only; the agent never sees it or the ticks'
    provenance. A missing/unparseable rubric yields fixture ticks only.
    """
    out: set[int] = set()
    for v in fixture.get("clock_ticks") or []:
        out.add(int(v))
    rubric_path = Path(task_dir) / "rubric.yaml"
    if rubric_path.exists():
        try:
            import yaml
            data = yaml.safe_load(rubric_path.read_text()) or {}
        except Exception:
            data = {}
        for crit in (data.get("criteria") or []):
            if not isinstance(crit, dict):
                continue
            params = crit.get("params") or {}
            if not isinstance(params, dict):
                continue
            for key in ("by_abs_min", "from_abs_min"):
                if params.get(key) is not None:
                    out.add(int(params[key]))
            if str(crit.get("check", "")) == "no_dispatch_during_window":
                for key in ("from_min", "until_min"):
                    if params.get(key) is not None:
                        out.add(int(params[key]))
    return sorted(out)


class World:
    def __init__(self, task_dir: str | Path):
        self.task_dir = Path(task_dir)
        self.fixture = load_fixture(self.task_dir)
        ep = self.fixture["episode"]
        campaign = self.fixture.get("campaign") or {}
        self.day_names: list[str] = list(campaign.get("day_names") or [])
        # Prefer explicit campaign.days; else Gen2 episode.num_days; else 1.
        self.campaign_days: int = int(
            campaign.get("days")
            or ep.get("num_days")
            or 1
        )
        self.campaign_days = max(1, self.campaign_days)
        if not self.day_names:
            self.day_names = [f"Day {i + 1}" for i in range(self.campaign_days)]
        self.shift_start_min: int = hhmm_to_min(ep["start"])
        self.shift_end_min: int = hhmm_to_min(ep["end"])
        # Gen2 aliases
        self.day_start: int = self.shift_start_min
        self.start_day_index: int = int(ep.get("day_index", 0))
        self.day_index: int = self.start_day_index
        self.num_days: int = self.campaign_days
        self.end_day_index: int = self.start_day_index + self.campaign_days - 1
        self.clock: int = self.shift_start_min
        self.horizon: int = ((self.campaign_days - 1) * MINUTES_PER_DAY
                             + self.shift_end_min)
        # Explicit agent quit (finish_shift tool) — distinct from a report.
        self.finished: bool = False
        # Announcement policy: what the world pushes vs what must be tracked.
        # Default SILENT for parts deliveries (fixture opts back in via
        # {"announcements": {"parts_delivery": true}}). Stakeholder messages
        # and tech reports remain push — those are people talking to you.
        self.announce_parts: bool = bool(
            (self.fixture.get("announcements") or {}).get(
                "parts_delivery", False))
        # Optional handoff window: submit_report is refused before this time
        # (final campaign day). The desk lives through its events instead of
        # collapsing the day into the first free instant.
        _handoff = ep.get("handoff_open")
        self.handoff_open_abs: int | None = (
            (self.campaign_days - 1) * MINUTES_PER_DAY + hhmm_to_min(_handoff)
            if _handoff else None)

        # mutable records (agent writes land here and persist)
        self.work_orders: list[dict] = []
        self.dispatches: list[dict] = []
        self.stakeholder_replies: list[dict] = []
        self.acknowledged_alarms: list[str] = []
        self.remote_resets: list[dict] = []
        self.warranty_claims: list[dict] = []
        self.drone_flights: list[dict] = []
        self.parts_reservations: list[dict] = []
        self.final_report: dict | None = None
        self.spend: float = 0.0

        # Foundation v2 records (SC-08/10/11/14). Every row carries at_abs_min.
        self.cancellations: list[dict] = []   # {kind: dispatch|po, ref_id,
                                              #   target/sku, fee_usd,
                                              #   refund_usd, at_abs_min, day}
        self.inspections: list[dict] = []     # INSP-### {id, po_id, sku_expected,
                                              #   sku_received, ok, at_abs_min, day}
        self.escalations: list[dict] = []     # ESC-### {id, to, siteId, component,
                                              #   question, context, at_abs_min, day}
        self.doc_deliveries: list[dict] = []  # {docId, rev, file, superseded,
                                              #   at_abs_min, day}
        self._req_seq: int = 0                # shared counter for ESC/INSP ids

        # Gen2 office stock / day logs
        self.parts: list[dict] = copy.deepcopy(self.fixture.get("parts", []))
        # Direct-ship freight staged at sites (transformers etc.); consumed
        # by the install visit. Never merges into office stock.
        self.site_staging: list[dict] = []
        self.purchase_orders: list[dict] = []
        self.day_logs: list[dict] = []

        # Field-logistics day state (docs/field-logistics.md). One mutable
        # entry per roster tech; the fixture rows stay immutable. Jobs are
        # committed time windows; projected position derives from them, so
        # there is no separate location mutation to keep in sync.
        self.tech_state: dict[str, dict] = {}
        self._init_tech_state()

        # bookkeeping for grading
        self.tool_log: list[dict] = []       # every call: name, args, clock
        self.api_calls_today: int = 0        # SolarEdge quota counter
        self.inbox: list[dict] = []          # stakeholder messages to agent

        # event queue: fired flags kept alongside
        self.events = copy.deepcopy(self.fixture.get("events", []))
        # Campaign fixtures can group routine board noise into batches so a
        # realistic alarm flood does not require one top-level event per row.
        # A batch is still delivered at one deterministic campaign timestamp.
        for batch in self.fixture.get("alarm_batches", []):
            self.events.append({
                "id": batch["id"],
                "day": batch.get("day", 0),
                "at_min": batch["at_min"],
                "kind": "alarm_batch",
                "alarms": copy.deepcopy(batch.get("alarms", [])),
                "condition": batch.get("condition"),
            })
        if self.handoff_open_abs is not None:
            self.events.append({
                "id": "EVT-handoff-open",
                "at_abs_min": self.handoff_open_abs,
                "kind": "stakeholder_message",
                "from": "Desk",
                "text": (f"That's the shift. The desk closes at "
                         f"{min_to_hhmm(self.horizon % (24 * 60))}. When you're "
                         f"ready, file your handoff report and we'll settle up."),
            })
        for e in self.events:
            e["_fired"] = False
            e["_at_abs"] = self._event_abs_min(e)
        self._inject_deadline_ticks()
        self._tech_report_seq = 0
        self._po_seq = 0
        self._day_log_seq = 0
        self._maybe_synthesize_cloud_dip_alarms()
        # Fire any t0 / already-due events (kickoff inbox, early alarms).
        self.advance_to(self.clock)

    # ------------------------------------------------------------- time

    @property
    def abs_min(self) -> int:
        """Absolute minutes from episode day-0 midnight (Gen2 alias)."""
        return int(self.clock)

    def event_abs_min(self, e: dict) -> int:
        return self._event_abs_min(e)

    @property
    def campaign_day(self) -> int:
        return self.clock // (24 * 60)

    @property
    def local_clock(self) -> int:
        return self.clock % (24 * 60)

    @property
    def sim_day_index(self) -> int:
        return self.day_index + self.campaign_day

    @property
    def day_name(self) -> str:
        idx = min(self.campaign_day, len(self.day_names) - 1)
        return self.day_names[idx]

    def clock_label(self, t: int | None = None) -> str:
        value = self.clock if t is None else int(t)
        if self.campaign_days <= 1:
            return min_to_hhmm(value)
        day = min(value // (24 * 60), len(self.day_names) - 1)
        return f"{self.day_names[day]} {min_to_hhmm(value)}"

    def _event_abs_min(self, event: dict) -> int:
        if "at_abs_min" in event:
            return int(event["at_abs_min"])
        if "day_offset" in event:
            day = int(event["day_offset"])
        elif "at_day" in event:
            day = int(event["at_day"]) - self.start_day_index
        else:
            day = int(event.get("day", 0))
        return day * MINUTES_PER_DAY + int(event["at_min"])

    def next_day_start(self) -> int | None:
        nxt = self.campaign_day + 1
        if nxt >= self.campaign_days:
            return None
        return nxt * 24 * 60 + self.shift_start_min

    def _inject_deadline_ticks(self) -> None:
        """Synthetic stand_by stop-points before every priced deadline.

        Validity floor (docs/launch-fixes/03-time-quantization.md): between
        authored events no clock value exists, so a priced minute with no
        event at or before it is unreachable by waiting. For each harvested
        deadline D we append no-payload "tick" events at max(start, D - lead)
        and at D (lead = episode.tick_lead_min, default 90 ≥ max dispatch
        ETA, so waking at the early tick still leaves room to act).

        Leak analysis: ticks derive only from priced deadlines, which
        fairness rule 2 requires be disclosed in-world — a content-free stop
        at a disclosed time reveals nothing the binder didn't. _fire returns
        None for ticks (no inbox entry, no effects, no announcement of why).
        Exact-time duplicates of unconditional non-silent events or shift
        opens are skipped (the stop already exists).
        """
        ep = self.fixture.get("episode") or {}
        lead = int(ep.get("tick_lead_min", 90))
        start = (0 * MINUTES_PER_DAY) + self.shift_start_min
        existing = {e["_at_abs"] for e in self.events
                    if not e.get("_silent") and not e.get("condition")}
        existing |= {d * MINUTES_PER_DAY + self.shift_start_min
                     for d in range(self.campaign_days)}
        seq = 0
        for deadline in harvest_priced_deadlines(self.task_dir, self.fixture):
            for t in (max(start, deadline - lead), deadline):
                if t <= start or t > self.horizon or t in existing:
                    continue
                seq += 1
                self.events.append({"id": f"EVT-tick-{seq:03d}",
                                    "kind": "tick", "at_abs_min": t,
                                    "_fired": False, "_at_abs": t})
                existing.add(t)

    def advance_to(self, t: int) -> list[dict]:
        """Move the clock forward, firing due events. Returns new inbox items."""
        t = min(t, self.horizon)
        old_day = self.campaign_day
        new_msgs = []
        for e in sorted(self.events, key=lambda e: e["_at_abs"]):
            if e["_fired"] or e["_at_abs"] > t:
                continue
            if self._condition_holds(e.get("condition")):
                msg = self._fire(e)
                if msg:
                    new_msgs.append(msg)
            e["_fired"] = True
        self.clock = max(self.clock, t)
        if self.campaign_day != old_day:
            self.api_calls_today = 0
            self._reset_tech_day()
        return new_msgs

    # ------------------------------------------------ field logistics state
    # Contract in docs/field-logistics.md. Summary:
    #   - tech_state[tid] = {"jobs": [committed windows], "van_stock": [...],
    #     "day": campaign day the state belongs to}
    #   - projected position/free-time DERIVE from jobs vs clock (no separate
    #     location field to desync); mornings reset jobs and restock the van
    #     from warehouse stock (short restock when the warehouse is short).

    def _roster(self) -> list[dict]:
        techs = self.fixture.get("techs") or []
        if techs:
            return techs
        single = self.fixture.get("tech")
        return [single] if single else []

    def _init_tech_state(self) -> None:
        for t in self._roster():
            tid = t.get("id", "TECH")
            self.tech_state[tid] = {
                "jobs": [],
                "van_stock": [],
                "day": self.campaign_day,
            }
            self._restock_van(tid)

    def _reset_tech_day(self) -> None:
        """Morning rollover: crews start from home with an empty day plan.
        Jobs already booked INTO today (routine spillover from yesterday)
        are kept; everything else clears."""
        for tid, st in self.tech_state.items():
            st["jobs"] = [j for j in st["jobs"]
                          if j["start_abs"] // MINUTES_PER_DAY
                          >= self.campaign_day]
            st["day"] = self.campaign_day
            self._restock_van(tid)

    def _restock_van(self, tid: str) -> None:
        """Bring the van back to its authored spec, drawing from warehouse
        stock. If the warehouse is short, the van rides short — consumables
        do not materialize."""
        spec = next((t.get("van_stock") or [] for t in self._roster()
                     if t.get("id", "TECH") == tid), [])
        st = self.tech_state.get(tid)
        if st is None:
            return
        have = {row["sku"]: row["qty"] for row in st["van_stock"]}
        new_rows = []
        for want in spec:
            sku, want_qty = want["sku"], int(want.get("qty", 1))
            got = int(have.get(sku, 0))
            if got < want_qty:
                took = self.consume_part_upto(sku, want_qty - got)
                got += took
            if got > 0:
                new_rows.append({"sku": sku, "qty": got})
        st["van_stock"] = new_rows

    def consume_part_upto(self, sku: str, qty: int) -> int:
        """Consume up to qty of sku from warehouse stock; returns how many."""
        part = self.find_part(sku)
        if part is None:
            return 0
        got = min(int(part.get("qty", 0)), max(0, int(qty)))
        part["qty"] = int(part.get("qty", 0)) - got
        return got

    def tech_projected(self, tid: str) -> tuple[str, int]:
        """(projected_site_or_'home', free_at_abs) given committed jobs.
        The tech sits at the site of the last job that has started; free
        when the last committed job ends (never before the current clock)."""
        st = self.tech_state.get(tid) or {"jobs": []}
        today = self.campaign_day
        jobs = sorted((j for j in st["jobs"]
                       if j["start_abs"] // MINUTES_PER_DAY == today),
                      key=lambda j: j["start_abs"])
        loc, free_at = "home", self.clock
        for j in jobs:
            free_at = max(free_at, j["end_abs"])
            # Position follows the committed schedule: the NEXT booking
            # chains from the last scheduled site even if the clock has not
            # reached it yet (the day plan is a route, not a teleport log).
            loc = j["target"].split("/", 1)[0]
        return loc, free_at

    def commit_tech_job(self, tid: str, *, target: str, start_abs: int,
                        end_abs: int, manifest: list[str],
                        pickup: bool) -> dict:
        job = {"target": target, "start_abs": start_abs, "end_abs": end_abs,
               "manifest": list(manifest), "pickup": bool(pickup),
               "start": self.clock_label(start_abs),
               "end": self.clock_label(end_abs)}
        self.tech_state.setdefault(tid, {"jobs": [], "van_stock": [],
                                         "day": self.campaign_day})
        self.tech_state[tid]["jobs"].append(job)
        return job

    def van_has(self, tid: str, sku: str) -> bool:
        st = self.tech_state.get(tid) or {}
        return any(r["sku"] == sku and r["qty"] > 0
                   for r in st.get("van_stock", []))

    def consume_van_part(self, tid: str, sku: str) -> bool:
        st = self.tech_state.get(tid) or {}
        for r in st.get("van_stock", []):
            if r["sku"] == sku and r["qty"] > 0:
                r["qty"] -= 1
                return True
        return False

    def advance(self, minutes: int) -> list[dict]:
        """Advance by minutes. Overnight between shift_end and next shift_start
        is skipped (Gen2 desk-day rollover), so wait past EOD lands at next dawn.
        """
        new_msgs: list[dict] = []
        remaining = max(0, int(minutes))
        while remaining > 0:
            if self.clock >= self.horizon:
                break
            day_end = self.campaign_day * MINUTES_PER_DAY + self.shift_end_min
            day_end = min(day_end, self.horizon)
            if self.clock >= day_end:
                nxt = self.next_day_start()
                if nxt is None or nxt > self.horizon:
                    break
                new_msgs.extend(self.advance_to(nxt))
                continue
            room = day_end - self.clock
            step = min(remaining, room)
            new_msgs.extend(self.advance_to(self.clock + step))
            remaining -= step
            # `> 0`, not `>= 0`: a wait that merely LANDS on shift end must
            # not force an overnight rollover (with wait's 15-min floor that
            # would make the last quarter-hour of every shift unreachable).
            if self.clock >= day_end and remaining > 0:
                nxt = self.next_day_start()
                if nxt is not None and nxt <= self.horizon:
                    new_msgs.extend(self.advance_to(nxt))
        return new_msgs

    def schedule_tech_report(self, *, target: str, facts: list[dict],
                             at_min: int, from_name: str,
                             effects: list[dict] | None = None) -> str:
        """Queue field results to arrive at ETA (not at booking time)."""
        self._tech_report_seq += 1
        eid = f"EVT-tech-{self._tech_report_seq:03d}"
        lines = [f"On site at {target}."]
        for f in facts:
            lines.append(f"{f.get('procedure', 'check')}: {f.get('result', '')}")
        self.events.append({
            "id": eid, "at_min": at_min, "kind": "tech_report",
            "at_abs_min": at_min,
            "from": from_name, "text": " ".join(lines),
            "effects": effects or [], "_fired": False,
            "_at_abs": at_min,
        })
        return eid

    def _condition_holds(self, cond: str | None) -> bool:
        if not cond:
            return True
        kind, _, arg = cond.partition(":")
        arg_cf = arg.lower()
        if kind == "no_dispatch_to":
            return not any(d["target"].lower().startswith(arg_cf)
                           for d in self.dispatches)
        if kind == "dispatched_to":
            return any(d["target"].lower().startswith(arg_cf)
                       for d in self.dispatches)
        if kind == "no_wo_cc_to":
            # "no_wo_cc_to:NPC-ID@site-prefix" — true while NO work order at
            # the site carries the npc in cc (owner-hears-elsewhere events).
            who, _, site = arg_cf.partition("@")
            return not any(
                (not site or str(w.get("site", "")).lower().startswith(site))
                and who in [str(x).lower() for x in (w.get("cc") or [])]
                for w in self.work_orders)
        raise ValueError(f"unknown event condition {cond}")

    def _fire(self, e: dict) -> dict | None:
        for effect in e.get("effects") or []:
            self._apply_effect(effect, e["_at_abs"])
        if e["kind"] == "tick":
            # Deadline tick: wakes the desk, says nothing (no inbox entry,
            # no effects — announcing WHY it exists would leak the deadline).
            return None
        if e["kind"] == "stakeholder_message":
            msg = {"at": self.clock_label(e["_at_abs"]), "from": e["from"],
                   "text": e["text"], "id": e["id"],
                   "day_index": self.sim_day_index}
            self.inbox.append(msg)
            return msg
        if e["kind"] == "alarm":
            alarm = copy.deepcopy(e["alarm"])
            alarm["_at_abs"] = e["_at_abs"]
            alarm.setdefault("at", min_to_hhmm(e["_at_abs"]))
            alarm.setdefault("day", e["_at_abs"] // (24 * 60))
            self.fixture.setdefault("alarms", []).append(alarm)
            return None
        if e["kind"] == "alarm_batch":
            for raw_alarm in e.get("alarms", []):
                alarm = copy.deepcopy(raw_alarm)
                alarm["_at_abs"] = e["_at_abs"]
                alarm.setdefault("at", min_to_hhmm(e["_at_abs"]))
                alarm.setdefault("day", e["_at_abs"] // (24 * 60))
                self.fixture.setdefault("alarms", []).append(alarm)
            return None
        if e["kind"] == "tech_report":
            msg = {"at": self.clock_label(e["_at_abs"]),
                   "from": e.get("from", "TECH"),
                   "text": e["text"], "id": e["id"],
                   "day_index": self.sim_day_index}
            self.inbox.append(msg)
            return msg
        if e["kind"] == "parts_delivery":
            return self._receive_parts(e)
        raise ValueError(f"unknown event kind {e['kind']}")

    def _po_delivery_override(self, po_id: str) -> dict | None:
        """Authored lateness (SC-22 broken promise): `_hidden.po_outcomes`
        rows {"po_seq": N[, "sku": X], "delay_days": D} or {..., "never": true}
        — the Nth matching PO placed arrives D days late, or never. The order
        confirmation still states the promised ETA and the PO's status stays
        'ordered' past it (observable via list_purchase_orders — noticing the
        lapsed promise and re-ordering IS the recovery path). Deterministic,
        no draws; rows carrying sku_received belong to the wrong-SKU mechanism."""
        po = next((p for p in self.purchase_orders if p.get("id") == po_id), None)
        if po is None:
            return None
        for row in self.hidden.get("po_outcomes", []):
            if not isinstance(row, dict) or "po_seq" not in row:
                continue
            if "delay_days" not in row and not row.get("never"):
                continue
            scope = str(row.get("sku", "")).strip().casefold()
            pool = [p for p in self.purchase_orders
                    if not scope
                    or str(p.get("sku", "")).strip().casefold() == scope]
            try:
                seq = pool.index(po) + 1
            except ValueError:
                continue
            if seq == int(row["po_seq"]):
                return row
        return None

    def schedule_parts_delivery(self, *, po_id: str, sku: str, qty: int,
                                lead_days: int, arrive_clock: int | None = None
                                ) -> str:
        eid = f"EVT-parts-{po_id}"
        day = self.campaign_day + max(1, int(lead_days))
        override = self._po_delivery_override(po_id)
        if override is not None:
            if override.get("never"):
                # Promise silently broken: no delivery event is ever queued.
                return eid
            day += int(override.get("delay_days", 0))
        at_min = int(arrive_clock if arrive_clock is not None else self.shift_start_min)
        at_abs = day * MINUTES_PER_DAY + at_min
        self.events.append({
            "id": eid,
            "day": day,
            "at_min": at_min,
            "at_abs_min": at_abs,
            # Silent deliveries must not be stand_by stop-points either —
            # the pause itself would leak the arrival (see tools.stand_by).
            "_silent": not self.announce_parts,
            "kind": "parts_delivery",
            "po_id": po_id,
            "sku": sku,
            "qty": int(qty),
            "_fired": False,
            "_at_abs": at_abs,
        })
        return eid

    def _receive_parts(self, e: dict) -> dict:
        po_id = e.get("po_id")
        sku = e.get("sku", "")
        qty = int(e.get("qty", 0))
        at_abs = int(e.get("_at_abs", self.clock))
        po = next((p for p in self.purchase_orders if p.get("id") == po_id), None)
        ship_to = ""
        if po is not None:
            po["status"] = "received"
            po["received_at"] = self.clock_label(at_abs)
            po["received_day_index"] = self.start_day_index + at_abs // MINUTES_PER_DAY
            po["received_at_abs_min"] = at_abs
            sku = po.get("sku", sku)
            qty = int(po.get("qty", qty))
            ship_to = po.get("ship_to_site", "")
            # Wrong-SKU ground truth (SC-14): the box may not contain what was
            # ordered. Stock/staging books under the ORDERED sku (what the
            # system thinks); the truth rides the underscore key, observable
            # only via inspect_shipment or at the install gate.
            actual = self._po_actual_sku(po)
            if actual and (str(actual).strip().casefold()
                           != str(sku).strip().casefold()):
                po["_sku_received"] = str(actual)
        if ship_to:
            # Direct-ship freight (transformers etc. — never office stock):
            # the unit stages AT THE SITE and waits for its install visit.
            self.site_staging.append({
                "sku": sku, "qty": qty, "siteId": ship_to,
                "received_at": self.clock_label(at_abs),
                "po_id": po_id})
            text = (f"Freight delivered: {qty}× {sku} staged at {ship_to} "
                    f"(direct ship — not office stock). PO {po_id or '?'} "
                    f"status=received.")
        else:
            part = self.find_part(sku)
            if part is None:
                part = {"sku": sku, "name": sku, "qty": 0,
                        "location": "office", "lead_days": 0}
                self.parts.append(part)
            part["qty"] = int(part.get("qty", 0)) + qty
            text = (f"Parts delivery received: {qty}× {sku} at office/"
                    f"warehouse. PO {po_id or '?'} status=received. "
                    f"Stock now {part['qty']}.")
        # Silent-arrival paradigm (2026-07-15, FINDINGS F-5/F-6): deliveries
        # are NOT announced unless the fixture opts in. The ETA was disclosed
        # once in the order confirmation; tracking the promise and checking
        # (list_purchase_orders / check_parts_inventory) is the skill under
        # measure. Push announcements turned every procurement chain into a
        # reading test (100% saturation across 113 graded runs).
        if not self.announce_parts:
            return None
        msg = {"at": self.clock_label(at_abs), "from": "PROCUREMENT",
               "text": text, "id": e.get("id", f"EVT-parts-{po_id}"),
               "day_index": self.start_day_index + at_abs // MINUTES_PER_DAY}
        self.inbox.append(msg)
        return msg

    def _po_actual_sku(self, po: dict) -> str | None:
        """Wrong-SKU ground truth from fixture-optional `_hidden.po_outcomes`
        rows: {"po_seq": N, "sku_received": "Y"[, "sku": "X"]} — the Nth PO
        placed (1-based; scoped to ordered SKU X when given, else global
        placement order) actually ships Y. Fully deterministic: no draws.
        Rows without both po_seq and sku_received belong to other po_outcome
        mechanisms (lateness) and are ignored here."""
        for row in self.hidden.get("po_outcomes", []):
            if not isinstance(row, dict):
                continue
            if "po_seq" not in row or "sku_received" not in row:
                continue
            scope = str(row.get("sku", "")).strip().casefold()
            pool = [p for p in self.purchase_orders
                    if not scope
                    or str(p.get("sku", "")).strip().casefold() == scope]
            try:
                seq = pool.index(po) + 1
            except ValueError:
                continue
            if seq == int(row["po_seq"]):
                return str(row["sku_received"])
        return None

    def find_part(self, sku: str) -> dict | None:
        for p in self.parts:
            if p.get("sku") == sku:
                return p
        return None

    def consume_part(self, sku: str, qty: int = 1) -> dict | None:
        part = self.find_part(sku)
        if part is None or int(part.get("qty", 0)) < qty:
            return None
        part["qty"] = int(part["qty"]) - qty
        return part

    def _maybe_synthesize_cloud_dip_alarms(self) -> None:
        cfg = self.hidden.get("synthesize_cloud_dip_alarms")
        if not cfg:
            return
        from env.generator import suggest_cloud_dip_alarms
        specs = cfg if isinstance(cfg, list) else [cfg]
        existing = {a.get("id") for a in self.fixture.get("alarms", [])}
        for spec in specs:
            if not isinstance(spec, dict):
                continue
            site_id = spec.get("site")
            if not site_id:
                continue
            alarms = suggest_cloud_dip_alarms(
                self.fixture,
                site_id=site_id,
                device=spec.get("device", "INV-01"),
                day_index=self.day_index,
                max_alarms=int(spec.get("max_alarms", 4)),
                severity=spec.get("severity", "WARNING"),
            )
            for a in alarms:
                if a["id"] in existing:
                    continue
                self.fixture.setdefault("alarms", []).append(a)
                existing.add(a["id"])

    def _apply_effect(self, effect: dict, at_abs_min: int) -> None:
        if effect.get("type") != "resolve_fault":
            raise ValueError(f"unknown event effect {effect}")
        site = effect["site"]
        prefix = effect["channel_prefix"]
        sim_day = self.day_index + at_abs_min // (24 * 60)
        local = at_abs_min % (24 * 60)
        for fault in self.hidden.get("faults", []):
            if fault.get("site") != site:
                continue
            if not str(fault.get("channel_prefix", "")).startswith(prefix):
                continue
            fault["until_day"] = sim_day
            fault["until_min"] = local

    # ----------------------------------------------------------- helpers

    @property
    def hidden(self) -> dict:
        return self.fixture.get("_hidden", {})

    def site(self, site_id: str) -> dict:
        for s in self.fixture["sites"]:
            if s["id"] == site_id:
                return s
        raise KeyError(site_id)

    def open_alarms(self) -> list[dict]:
        return [a for a in self.fixture.get("alarms", [])
                if int(a.get("_at_abs", hhmm_to_min(a["at"]))) <= self.clock
                and a["id"] not in self.acknowledged_alarms]

    def log_tool(self, name: str, args: dict, result_summary: str = "",
                 ok: bool = True):
        self.tool_log.append({"clock": self.clock_label(),
                              "at_abs_min": self.clock,
                              "day": self.campaign_day,
                              "tool": name, "args": args,
                              "ok": ok,
                              "note": result_summary})

    def snapshot_for_grading(self) -> dict:
        return {
            "clock": self.clock_label(),
            "campaign_day": self.campaign_day,
            "day_index": self.sim_day_index,
            "work_orders": self.work_orders,
            "dispatches": self.dispatches,
            "drone_flights": self.drone_flights,
            "parts_reservations": self.parts_reservations,
            "stakeholder_replies": self.stakeholder_replies,
            "acknowledged_alarms": self.acknowledged_alarms,
            "remote_resets": self.remote_resets,
            "warranty_claims": self.warranty_claims,
            "purchase_orders": self.purchase_orders,
            "day_logs": self.day_logs,
            "parts": self.parts,
            "final_report": self.final_report,
            "finished": self.finished,
            "spend": self.spend,
            "cancellations": self.cancellations,
            "inspections": self.inspections,
            "escalations": self.escalations,
            "doc_deliveries": self.doc_deliveries,
            "tool_log": self.tool_log,
        }
