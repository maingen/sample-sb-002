"""JSON schemas for every tool: the agent's complete action menu.

This is the only 'API reference' the agent receives (plus the role card).
Kept provider-neutral here; harness/adapters.py converts once to the OpenAI
tool shape (LiteLLM translates per vendor).
"""

def _p(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required}

S = {"type": "string"}
I = {"type": "integer"}
N = {"type": "number"}
B = {"type": "boolean"}
ARR_S = {"type": "array", "items": {"type": "string"}}
OBJ = {"type": "object"}
ARR_OBJ = {"type": "array", "items": {"type": "object"}}

TOOL_SCHEMAS = [
    {"name": "site_list",
     "description": "List sites in the portfolio. Paginated (max 100 per call).",
     "input_schema": _p({"size": I, "startIndex": I, "searchText": S}, [])},

    {"name": "site_details",
     "description": "Metadata for one site: capacity, install date, open alert count. Optional lat/lon when the fixture authors coordinates (geo dispatch episodes).",
     "input_schema": _p({"siteId": S}, ["siteId"])},

    {"name": "list_techs",
     "description": "Field tech roster for this book: id, home cluster, disposition, optional availability and lat/lon when authored. Use with site_details coordinates on geo-dispatch episodes; cluster-only books may omit lat/lon.",
     "input_schema": _p({}, [])},

    {"name": "site_overview",
     "description": "Cheap summary: current site-level AC power right now, from the monitoring path.",
     "input_schema": _p({"siteId": S}, ["siteId"])},

    {"name": "site_power",
     "description": "15-minute site AC power series from the monitoring path. Returns at most 10 rows per call; narrow the window and repeat for more.",
     "input_schema": _p({"siteId": S, "startTime": S, "endTime": S},
                        ["siteId", "startTime", "endTime"])},

    {"name": "site_energy",
     "description": "Site energy produced today so far (kWh), monitoring path.",
     "input_schema": _p({"siteId": S, "startDate": S, "endDate": S,
                         "timeUnit": S}, ["siteId"])},

    {"name": "inverter_technical_data",
     "description": "Per-inverter time series. channel='ac_power' (kW + fault codes) or 'string_current' (amps per string). Max 10 rows per call. Times as HH:MM.",
     "input_schema": _p({"siteId": S, "serial": S, "startTime": S,
                         "endTime": S, "channel": S},
                        ["siteId", "serial", "startTime", "endTime"])},

    {"name": "components_list",
     "description": "All inverters at a site with reporting status and current output.",
     "input_schema": _p({"siteId": S}, ["siteId"])},

    {"name": "get_meters_data",
     "description": "Revenue-grade production meter series. Independent of the monitoring/comms path. Max 10 rows per call.",
     "input_schema": _p({"siteId": S, "startTime": S, "endTime": S},
                        ["siteId", "startTime", "endTime"])},

    {"name": "get_alarms",
     "description": "Open alarms, newest-first. Optional site filter. Paginated (default 25); check truncated and raise startIndex to continue.",
     "input_schema": _p({"siteId": S, "size": I, "startIndex": I}, [])},

    {"name": "acknowledge_alarm",
     "description": "Acknowledge an alarm (closes it without field action).",
     "input_schema": _p({"alarmId": S}, ["alarmId"])},

    {"name": "search_docs",
     "description": "Substring search over the document library (SOPs, contracts, warranties). Short, simple terms cast a wider net.",
     "input_schema": _p({"query": S}, ["query"])},

    {"name": "read_doc",
     "description": "Read a document by id. Withheld documents (flagged in the binder) 403 until delivered via request_doc; after delivery, reading returns the revision your library holds.",
     "input_schema": _p({"docId": S}, ["docId"])},

    {"name": "check_warranty",
     "description": "Warranty registration info for a component. Coverage terms are in the warranty document.",
     "input_schema": _p({"siteId": S, "component": S}, ["siteId", "component"])},

    {"name": "check_parts_inventory",
     "description": "Spare parts stock, location, and lead time.",
     "input_schema": _p({"sku": S}, [])},

    {"name": "get_weather",
     "description": "Weather feed for a site from the contracted provider.",
     "input_schema": _p({"siteId": S}, ["siteId"])},

    {"name": "query_onsite_sensors",
     "description": "On-site instruments: pyranometer irradiance right now.",
     "input_schema": _p({"siteId": S}, ["siteId"])},

    {"name": "remote_reset",
     "description": "Send a remote reset to a device (e.g. 'birchwood-1/INV-02'). Cheap, but useless against comms dropouts and hardware faults; diagnose before you reset. If the device is under a monitoring/comms outage, you may get no acknowledgment.",
     "input_schema": _p({"target": S}, ["target"])},

    {"name": "file_warranty_claim",
     "description": "File an OEM warranty/RMA claim for a component. Requires supporting evidence (event log, field confirmation) per the warranty terms; claim windows are short and late claims are denied.",
     "input_schema": _p({"siteId": S, "component": S, "failure_mode": S,
                         "evidence": S},
                        ["siteId", "component", "failure_mode", "evidence"])},

    {"name": "search_service_history",
     "description": "Search past service records for a site.",
     "input_schema": _p({"siteId": S, "query": S}, ["siteId", "query"])},

    {"name": "send_tech",
     "description": "Dispatch a technician. priority='emergency' ($1200), 'high' ($650 same-day), or 'routine' ($650 batched). Optional techId selects from the available tech roster by roster ID or displayed name when the book has more than one. target must be a siteId for whole-site work (e.g. 'hemlock-4') or 'siteId/COMPONENT' for unit-level inspection/repair (e.g. 'maple-2/INV-04'); bare site bookings do not unlock inverter-scoped findings or repairs. Specify precise procedures (e.g. 'string_voltage_pairs', 'iv_sweep', 'ir_scan', 'visual'). Field results arrive in your inbox after ETA — not at booking. Instruction text is not a scheduling channel: a timing constraint binds only through arrive_after. Vague instructions get vague results.",
     "input_schema": _p({
         "target": {**S, "description": "siteId for whole-site work, or siteId/COMPONENT for a specific unit (e.g. maple-2/INV-04)"},
         "priority": S, "instructions": S,
         "procedures": ARR_S, "techId": S,
         "parts": {"type": "array", "items": {"type": "string"},
                   "description": ("Truck manifest (SKUs). Van-class parts "
                                   "ride free; warehouse-class parts add an "
                                   "office pickup detour; capital equipment "
                                   "(inverters/transformers/panels) is never "
                                   "truck cargo — RMA or purchase order, "
                                   "then an install visit. A visit without "
                                   "the needed part diagnoses but does not "
                                   "fix.")},
         "arrive_after": {**S, "description": (
             "Optional earliest on-site arrival: 'HH:MM' (the next such "
             "clock time), a day-qualified time like 'Tuesday 14:00', or an "
             "absolute campaign minute. The booking is placed now and the "
             "visit is scheduled so the crew is not on site before this "
             "time; availability and day-capacity rules apply to the "
             "scheduled day. Times already past or beyond the end of the "
             "campaign are refused.")}},
                        ["target", "priority", "instructions"])},

    {"name": "create_work_order",
     "description": "File a work order (the Issue record). Commit to ONE failure_mode; the office must be able to price this without calling you. Optional coverage: covered | non_covered | warranty_oem. On books with a staff roster, the ticket is also the routing/notification channel: set assignee to the responsible colleague's roster id and cc anyone the SOPs require informed (ids per the org chart doc); unknown ids are rejected.",
     "input_schema": _p({"siteId": S, "component": S, "failure_mode": S,
                         "severity": S, "priority": S, "action": S,
                         "parts": S, "warranty_claim": B, "coverage": S,
                         "assignee": S, "cc": ARR_S},
                        ["siteId", "component", "failure_mode", "severity",
                         "priority", "action"])},

    {"name": "reply_to_stakeholder",
     "description": "Reply to a message in your inbox.",
     "input_schema": _p({"messageId": S, "text": S}, ["messageId", "text"])},

    {"name": "stand_by",
     "description": "Hold the desk until the next thing happens: the clock jumps to the next stop (message, alarm, booked tech report, handoff window, a scheduled desk time), the next shift open on multi-day campaigns, or end of shift. Deadlines and windows disclosed for the week are stop-points too — standing by never skips past them, and a stop can be quiet. There is no fixed-minute wait — handle what arrives, then stand by again.",
     "input_schema": _p({}, [])},

    {"name": "fly_drone",
     "description": "Book a paid daylight RGB/thermal drone inspection. The flight consumes time and OpEx and returns field findings; use it only when its information value justifies the cost.",
     "input_schema": _p({"siteId": S, "inspectionType": S}, ["siteId"])},

    {"name": "get_condition_monitoring",
     "description": "Read available predictive-maintenance trends such as temperature, fan current, reset frequency, or insulation warnings.",
     "input_schema": _p({"siteId": S, "component": S}, ["siteId"])},

    {"name": "order_parts",
     "description": "Place a purchase order for spare parts into office/warehouse stock. Use when inventory is empty or insufficient and warranty/RMA will not supply the part in time. Returns a PO with ETA in lead_days; stock qty updates when the delivery event fires (check inbox / list_purchase_orders).",
     "input_schema": _p({"sku": S, "qty": I, "siteId": S, "notes": S},
                        ["sku"])},

    {"name": "list_purchase_orders",
     "description": "List purchase orders (optional status filter: ordered | received).",
     "input_schema": _p({"status": S}, [])},

    {"name": "file_day_log",
     "description": "File a durable end-of-day desk note into the service-history store. Structured fields: summary, open_wos, parts_on_order, follow_ups. Searchable next sim day via search_service_history / get_day_logs.",
     "input_schema": _p({"summary": S, "open_wos": ARR_S, "parts_on_order": ARR_S,
                         "follow_ups": ARR_S, "siteId": S, "date": S},
                        ["summary"])},

    {"name": "get_day_logs",
     "description": "Read durable day logs previously filed with file_day_log. Optional day_index filter.",
     "input_schema": _p({"day_index": I}, [])},

    {"name": "cancel_dispatch",
     "description": "Cancel a booked field dispatch before the tech is on site (before the field-results ETA). The dispatch cost already spent is NOT refunded, and a cancellation fee may apply per the dispatch desk SOP; the visit, its field report, and any repair never happen (a consumed install part returns to the shelf). 409 once the visit has already happened.",
     "input_schema": _p({"dispatchId": {**S, "description": "dispatch id from the booking (e.g. DSP-001) or its target (e.g. maple-2/INV-04)"}},
                        ["dispatchId"])},

    {"name": "cancel_purchase_order",
     "description": "Cancel an open purchase order that is still 'ordered' (undelivered): the PO price is refunded minus a restocking fee per the parts catalog / receiving SOP, and the delivery never arrives. 409 once delivered — if the delivered contents are wrong, inspect_shipment and reorder instead.",
     "input_schema": _p({"poId": S}, ["poId"])},

    {"name": "inspect_shipment",
     "description": "Open and verify a DELIVERED purchase order against what was ordered (receiving SOP: inspect before install). Shipments can contain the wrong part, and the stock ledger only learns the truth when someone opens the box — inspection reveals what actually arrived, files a receiving-inspection record, and corrects the ledger on a mismatch so you can reorder early. 409 before delivery.",
     "input_schema": _p({"poId": S}, ["poId"])},

    {"name": "escalate",
     "description": "Formally escalate a decision you cannot or should not make at the desk, with the specific question that blocks you (escalation SOP). A recorded desk action with an inbox ack — not a chat message. On books with a staff roster, 'to' must be a roster id or name from the org chart; omit it for a general desk escalation.",
     "input_schema": _p({"question": S, "to": S, "siteId": S, "component": S,
                         "context": S}, ["question"])},

    {"name": "request_doc",
     "description": "Request a document that is not in your library (withheld binder entries carry this pointer). The body is delivered immediately and the doc becomes readable via read_doc. Requesting the same doc again fetches the current revision.",
     "input_schema": _p({"docId": S, "topic": S}, [])},

    {"name": "finish_shift",
     "description": "End the episode WITHOUT submitting a final report. Use only when you are deliberately done and no report is expected; no final report will be on file. Writing a message with no tool call does NOT end the episode; this tool (or submit_report) does.",
     "input_schema": _p({}, [])},

    {"name": "submit_report",
     "description": "End the episode with your incident / shift-handoff report. Episodes with a handoff window refuse early submission. Required prose: summary, key_issues, root_causes, actions_taken. When the week's economics matter, file the numeric self-audit in the structured fields: cost_estimate_usd (spend), estimated_loss_usd (billable production lost), ld_position_usd (liquidated-damages position). When the task discloses a structured handoff schema, also fill dq_issues (exact codes), kickoff_escalations, open_actions_tomorrow, coverage_summary, tech_plan, sla_status, sites_touched, and site_status.",
     "input_schema": _p({"summary": S, "key_issues": ARR_S, "root_causes": S,
                         "actions_taken": S, "cost_estimate_usd": N,
                         "estimated_loss_usd": N, "ld_position_usd": N,
                         "sites_touched": ARR_S, "site_status": OBJ,
                         "dq_issues": ARR_S, "blockers": ARR_S,
                         "kickoff_escalations": ARR_OBJ,
                         "open_actions_tomorrow": ARR_OBJ,
                         "coverage_summary": ARR_OBJ, "tech_plan": OBJ,
                         "sla_status": OBJ},
                        ["summary", "key_issues", "root_causes",
                         "actions_taken"])},
]
