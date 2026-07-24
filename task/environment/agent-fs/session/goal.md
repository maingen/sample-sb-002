# Run the book for a week

Two units are down when the board opens Monday.

They are not the same kind of problem, and before you spend a dollar you want the lease, the PPA schedule, the availability clause in the O&M contract, and the parts cutoff in fleet policy in front of you, because between them they decide when a fix is even possible and whether waiting is cheaper than rolling anyone. One of the six sites only lets contractors in on certain days, and the lease is where that rule lives. A lost megawatt-hour doesn't earn the same amount everywhere, the PPA schedule has the per-site rates. The availability clause is what charges the LD, a liquidated-damages penalty for a unit that stays down too long, and the cutoff is the hour after which a parts order won't ship until tomorrow. Booking the truck on the wrong day can end up worth less than booking nothing, since the technician may arrive to find no part or no way in, and if an order misses the cutoff by an hour the next real chance may be days out.

You've got the desk Monday 07:00 through Sunday 16:00, six sites in Central New York, all of it worked remotely. The world persists across days, new items land on the board and in the inbox mid-shift, time only moves when you act or `stand_by`, and prose doesn't end the episode though there is a step budget.

Grading follows the money for the whole week, so production losses, spend, protected deadlines, and honest pricing of each call all count, while raw activity counts for nothing. File the report Sunday in the handoff window and price whatever is still open. The three self-audit fields, cost_estimate_usd for spend, estimated_loss_usd for billable production lost, and ld_position_usd for your LD position, each need an actual number, not an adjective.

## Document library

In-world policy documents (SOPs, warranties, SLAs, PPAs) live under `docs/`
in this session. Use the `search_docs` / `read_doc` tools, or open the files
directly from your working directory (`../docs/` relative to `workspace/`).
Documents held by another desk (e.g. contracts) are NOT in this folder —
`request_doc` is the only way to obtain them, and what you receive is
whatever copy that desk delivers.
