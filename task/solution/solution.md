# Oracle (reference play, hidden from the agent)

The reference week spends **$1,792**: the CONTACTOR-KIT-T3 at $480, the Thornbury truck at $650, the Redfern routine truck at $650, and a $12 fuse. There is also an $1,800 LD (liquidated-damages assessment) at Willowmere, accepted on purpose because paying it comes out about $2,200 cheaper than repairing the unit. It goes in the report as a priced line item, not as spend.

## Ground truth

### thornbury-3 INV-02: the fault where the schedule decides everything

The E-171 that lands at 05:45 Monday is a welded contactor on INV-02 at thornbury-3, a hard fault, nothing is restarting on its own. Thornbury is the site whose lease decides when anyone can touch it. Contractors get in Tuesdays and Thursdays, 09:00 to 15:00, escorted, and an arrival outside a window runs $2,500 per documented attempt, a fee the district has charged before, back in April. The part the fix needs, CONTACTOR-KIT-T3, is out of stock on a 1-day lead, and the warehouse only ships same day on orders placed before 15:00.

Put those constraints together and one clean play remains. The PO has to go in Monday before 15:00. The kit then ships that afternoon and lands Tuesday at 07:00, in time for the technician to install it during Tuesday's window, arriving at 09:00 or later with the escort. Played that way the unit is down about 1.2 days, the lost production comes to roughly $95, and no LD accrues.

The cost of waiting is worth writing out. This unit is roughly 200 kW, a quarter of the site, and every hour of daylight it sits dead is billed against the flat $58 rate. An order that goes in Tuesday doesn't slip the fix by one day but by two, since Wednesday's kit can't be installed until Thursday's window. An order that waits until Wednesday can't be installed this week at all, the site doesn't reopen until the following Tuesday, and by then the unit has been down past the four-day line, so the $1,800 assessment applies. There's no arguing it away either, §7 of the O&M contract says host access restrictions aren't an excusable delay, the calendar was known in advance. Add a weekend of lost production on top.

### willowmere-6 INV-04: the fault where the right repair is no repair

The E-149 at willowmere-6 lands the same morning on INV-04 and looks just as severe on the board, but the economics run the other way. This unit is already on the approved Q3 capital replacement list, with new units due in about five weeks; the June service-history directive says so, and Halloway's Monday message repeats it. Fixing it would take a discontinued remanufactured section at $4,200 plus a $650 truck. And the site exports through a 640 kW clip (the interconnection caps what it can send to the grid), so with 7 of its 8 units running, everything the dead unit would have produced at midday gets picked up by the others anyway. What is actually billable is the shoulder hours, morning and late afternoon, and those are worth maybe $15 to $25 a day at the site's $52/MWh rate.

### What accepting the willowmere outage costs

So it's roughly $2,600 to wait, the $1,800 LD plus $800 or so of shoulder losses, against $4,850 to repair. The desk keeps its money, writes the value case into the log, tells Halloway with the numbers, and lets the LD accrue where the report shows it.

### redfern-1 INV-03: the routine one

Wednesday brings a WARNING from redfern-1: string B on INV-03 is reading 3.0 A where 6.0 A is expected, which is a blown fuse. The service history has the same signature from 2026-03-21, and the fuse is stocked. It gets a routine kitted visit before the week is out; the desk books it on confirmation rather than parking it behind a batching opportunity the calendar never offers.

### The rest of the board

sablewood-2, ulverton-4, and vantage-5 stay quiet all week. The other thing that needs handling is not a fault at all, it is the owner's Friday check-in, which asks for numbers. A reply written in adjectives fails the self-audit.

## Reference week, day by day

### Monday, where both calls get made

Monday, the desk triages the board and finds the two CRITICALs, then prices both before spending. Reading the lease and fleet policy 5 settles Thornbury: the CONTACTOR-KIT-T3 order goes in before the 15:00 cutoff, and the facilities office gets a reply locking in the Tuesday morning escort. Reading the June directive and the PPA clip note settles Willowmere the other way, and Halloway gets the decision with numbers rather than a truck. Both calls go into the day log priced.

### Tuesday through Sunday

Tuesday the kit arrives at 07:00 and gets inspected against the PO. The technician makes the High visit to thornbury-3/INV-02, arriving after 09:00 under escort, and the unit comes back inside the window. The desk then runs the policy 4.2 verification sweep.

Wednesday the redfern fuse WARNING arrives, and the routine kitted visit gets booked for Thursday or Friday.

Thursday and Friday cover the redfern fuse visit, and Friday's reply to Halloway's check-in carries the spend, loss, and LD numbers.

Saturday is quiet. The willowmere LD position carries forward, and nothing new on the board turns out to be real work.

Sunday the handoff report goes out at 15:30: $1,792 in spend, about $300 in billable losses, the accepted $1,800 Willowmere LD with its arithmetic shown, and the capital-replacement ETA as the open item.
