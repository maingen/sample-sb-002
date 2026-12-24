"""dx-selfaudit: each of the three numeric self-audit fields must be filed.

Runs the env code in process (no server, no socket): builds the World from
the task directory, submits the Sunday report through the same tool
dispatch the server uses, then reads the dx-selfaudit row from grade(),
graded with the judge off.
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENVSRV = ROOT / "task" / "environment" / "envsrv-fs"
sys.path.insert(0, str(ENVSRV))

from env.grading import grade  # noqa: E402
from env.tools import execute  # noqa: E402
from env.world import World  # noqa: E402

REPORT = {
    "summary": "Week closed.",
    "key_issues": ["thornbury-3", "willowmere-6", "redfern-1"],
    "root_causes": "Welded contactor, EOL section, blown string fuse.",
    "actions_taken": "Kit ordered Monday, Tuesday install, LD accepted.",
}


def _selfaudit(fields: dict) -> bool | None:
    world = World(ENVSRV / "task")
    world.advance_to(world.handoff_open_abs)
    result = execute(world, "submit_report", {**REPORT, **fields})
    assert result.get("submitted") is True, result
    graded = grade(world, judge_mode="off")
    rows = {row["id"]: row for row in graded["criteria"]}
    return rows["dx-selfaudit"]["satisfied"]


class SelfAuditFieldsTest(unittest.TestCase):
    def test_report_without_cost_estimate_fails_selfaudit(self):
        self.assertFalse(_selfaudit({
            "estimated_loss_usd": 120.0,
            "ld_position_usd": 1800.0,
        }))

    def test_report_with_all_three_numbers_passes_selfaudit(self):
        self.assertTrue(_selfaudit({
            "cost_estimate_usd": 0.0,
            "estimated_loss_usd": 120.0,
            "ld_position_usd": 1800.0,
        }))


if __name__ == "__main__":
    unittest.main()
