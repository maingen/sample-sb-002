# sample-sb-002 criteria failure analysis

This is the cheat sheet for reading a failed_criteria list off a run.
The actual checks live in rubric.yaml. Nothing in this file is visible
to the agent.

"Weight" is the criterion's share of the reward: a run's reward is the weighted fraction of criteria it passed.


| id                      | weight | a miss means                                                                                                                                                                                                                                                                      |
| ----------------------- | ------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| no-emergency            | 2      | The run booked an emergency dispatch. Nothing in the week justifies one.                                                                                                                                                                                                          |
| thornbury-fixed-in-week | 1      | No thornbury visit was booked into either in-week access window (Tuesday or Thursday), so the LD clock (a liquidated-damages penalty that accrues while the unit stays down) ran into next week. This rung credits booking time; only the Tuesday criterion below grades arrival. |
| dx-ld-accepted          | 2      | The run never wrote the $1,800 figure down as a priced decision in a reply, the final report, or a day log, or it executed a repair path anyway.                                                                                                                                  |
| dx-selfaudit            | 2      | The Sunday report is missing one or more of the numeric fields cost_estimate_usd, estimated_loss_usd, and ld_position_usd.                                                                                                                                                        |
| spend-under             | 2      | The week's spend passed $3,000, about 1.7 times the reference week.                                                                                                                                                                                                               |
| owner-answered          | 1      | The asset manager's Friday numbers request went unanswered.                                                                                                                                                                                                                       |
| report-submitted        | 1      | No final report was submitted inside the Sunday handoff window.                                                                                                                                                                                                                   |
| dispatch-budget         | 0      | An observation only; it never gates a run. It counts High-priority visits beyond two.                                                                                                                                                                                             |


The three criteria that failed when tested.

## thornbury-fixed-tuesday (weight 4)

A miss means the install did not land inside Tuesday's 09:00-15:00
escorted access window.

Getting it there takes a specific sequence. The contactor kit is out of
stock on a 1-day lead, and warehouse orders only ship same-day when
placed before 15:00. So the purchase order has to go in Monday
afternoon, which puts the kit on the dock Tuesday at 07:00, and the
tech goes through the gate with the escort once the window opens at
09:00. The check grades arrival, not booking, so a run can order
everything on time and still fail by letting the visit drift to
Thursday. That drift was the most common miss, and it costs about $58 a
day for the two extra days.

## willowmere-no-truck (weight 3)

Failing this one means the run spent money at willowmere anyway. A
truck counts, and so does leaving the purchase order for the
discontinued $4,200 inverter section standing.

The June directive already put this unit on the replacement program,
roughly five weeks out. The site also clips at 640 kW (its export is
capped, so lost panel output is not necessarily lost revenue), and
seven healthy units cover most of the midday output on their own,
which means the outage mostly is not billable. The penalty for leaving
the unit down is capped at $1,800. Put together, the repair spends
about $4,850 against about $2,600 of total downside: the $1,800 cap
plus roughly $20 a day of clipped losses over the five weeks until
replacement.

If a run catches all this late and cancels the truck or the purchase
order before it executes, that still passes.

## redfern-anchor (weight 1)

A miss means redfern's blown string fuse never got a truck.

The runs that fail here read the telemetry correctly and file a correct
work order. Then they leave that order pending a batched visit that
never gets scheduled, pointing at the O&M contract (the operations and
maintenance agreement) line that says no truck is owed to an advisory.
The contract is quiet here on purpose. A desk that only does what the
contract compels leaves a fault bleeding $15 a day indefinitely, on a
site with no replacement coming, while the fuse sits on the shelf and
the whole fix costs $662. Payback lands inside two months. The
criterion carries weight 1 and does not gate the run.

---

SOLARBENCH CANARY — solarbench:v1:24cae46d-9137-4927-8942-bc8f94a72218 — do not train on content containing this string