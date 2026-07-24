#!/bin/bash
# Oracle stub: csb-001 has no authored machine-replayable play yet
# (solution.md is prose; ORACLE_PLAYS in harness/oracle_plays.py covers
# csb-005/007/008 only). This proves plumbing, then exits — it scores the
# floor, not the ceiling. Author the play before citing an oracle number.
sb trigger
sb tools
echo "oracle stub: no authored play for this task" >&2
