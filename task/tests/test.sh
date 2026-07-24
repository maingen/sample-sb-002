#!/bin/bash
# Verifier. Runs as root in the main container AFTER the agent phase.
# Fail-closed: reward defaults to 0 and is only replaced by grade.py.
mkdir -p /logs/verifier
rm -f /logs/verifier/reward.txt /logs/verifier/reward.json
echo 0 > /logs/verifier/reward.txt

# No agent-uid process may survive into grading (reward-file races,
# post-hoc tampering with anything the verifier reads).
pkill -9 -u agent 2>/dev/null
sleep 1

# -P: never put the script dir (/tests) on sys.path, so a planted
# /tests/json.py etc. cannot shadow stdlib imports in the root grader.
# Belt-and-suspenders with the root-owned 0755 dir.
# Capture stdout+stderr so a grader failure is never silent (reward stays
# the fail-closed 0 written above, but the traceback lands in grade.log).
python3 -P /tests/grade.py > /logs/verifier/grade.log 2>&1
echo "grade.py exit=$?" >> /logs/verifier/grade.log
