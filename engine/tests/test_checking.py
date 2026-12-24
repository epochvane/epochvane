import pytest

from epochvane.agents import TaskCheck, Validation
from epochvane.orchestration.checking import STATES, Progress, carried_out, unreviewed
from epochvane.resources.profile import ProfileLimits

PASSED = Validation(passed=True, report="ok")
FAILED = Validation(passed=False, report="1 failed")


def check(decision, issues=()):
    return TaskCheck(decision=decision, summary="summary", issues=issues)


@pytest.mark.parametrize(
    ("test", "loop", "expected"),
    [
        (None, "", TaskCheck(decision="accept", summary="the task has no test")),
        (PASSED, "", TaskCheck(decision="accept", summary="the task test passed")),
        (
            FAILED,
            "",
            TaskCheck(
                decision="fix",
                summary="the task is not finished",
                issues=("the task's test fails",),
            ),
        ),
        (
            PASSED,
            "repeated the same failing test run",
            TaskCheck(
                decision="fix",
                summary="the task is not finished",
                issues=("repeated the same failing test run",),
            ),
        ),
        (
            None,
            "repeated the same failing test run",
            TaskCheck(
                decision="fix",
                summary="the task is not finished",
                issues=("repeated the same failing test run",),
            ),
        ),
        (
            FAILED,
            "repeated the same failing test run",
            TaskCheck(
                decision="fix",
                summary="the task is not finished",
                issues=("the task's test fails", "repeated the same failing test run"),
            ),
        ),
    ],
)
def test_unreviewed(test, loop, expected):
    assert unreviewed(test, loop) == expected


@pytest.mark.parametrize(
    ("given", "test", "progress", "limits", "can_take_over", "expected"),
    [
        # Unchanged.
        (check("accept"), PASSED, Progress(), ProfileLimits(), True, check("accept")),
        (check("accept"), None, Progress(), ProfileLimits(), True, check("accept")),
        (check("fix"), PASSED, Progress(), ProfileLimits(), True, check("fix")),
        (check("fix"), None, Progress(fixes=2), ProfileLimits(), True, check("fix")),
        (
            check("revise"),
            None,
            Progress(revisions=2),
            ProfileLimits(max_plan_revisions=3),
            True,
            check("revise"),
        ),
        (
            check("take_over"),
            None,
            Progress(),
            ProfileLimits(),
            True,
            check("take_over"),
        ),
        (check("ask"), FAILED, Progress(), ProfileLimits(), True, check("ask")),
        # 1. accept while the test failed becomes fix, adding the issue.
        (
            check("accept", ("looks good",)),
            FAILED,
            Progress(),
            ProfileLimits(),
            True,
            check("fix", ("looks good", "the task's test fails")),
        ),
        # 2. revise at the plan-revision bound becomes ask.
        (
            check("revise"),
            None,
            Progress(revisions=3),
            ProfileLimits(max_plan_revisions=3),
            True,
            check("ask"),
        ),
        (
            check("revise"),
            None,
            Progress(revisions=4),
            ProfileLimits(max_plan_revisions=3),
            True,
            check("ask"),
        ),
        # 3. fix after a takeover becomes ask.
        (
            check("fix"),
            None,
            Progress(taken_over=True),
            ProfileLimits(),
            True,
            check("ask"),
        ),
        # 4. fix at the repair-round bound becomes take_over.
        (
            check("fix"),
            None,
            Progress(fixes=3),
            ProfileLimits(max_repair_rounds=3),
            True,
            check("take_over"),
        ),
        # 4 with max_repair_rounds=0: exhausted from the start.
        (
            check("fix"),
            None,
            Progress(fixes=0),
            ProfileLimits(max_repair_rounds=0),
            True,
            check("take_over"),
        ),
        # 5. take_over without a takeover role becomes ask.
        (
            check("take_over"),
            None,
            Progress(),
            ProfileLimits(),
            False,
            check("ask"),
        ),
        # 5. take_over after a takeover becomes ask.
        (
            check("take_over"),
            None,
            Progress(taken_over=True),
            ProfileLimits(),
            True,
            check("ask"),
        ),
        # Rule 4 then rule 5: max_repair_rounds=0 with no takeover role.
        (
            check("fix"),
            None,
            Progress(fixes=0),
            ProfileLimits(max_repair_rounds=0),
            False,
            check("ask"),
        ),
        # Rules run in order: fix after a takeover is ask, not take_over.
        (
            check("fix"),
            None,
            Progress(fixes=3, taken_over=True),
            ProfileLimits(max_repair_rounds=3),
            True,
            check("ask"),
        ),
        # Rule 1 then rule 3: a failed test after a takeover is ask.
        (
            check("accept"),
            FAILED,
            Progress(taken_over=True),
            ProfileLimits(),
            True,
            check("ask", ("the task's test fails",)),
        ),
        # Rule 1 then rule 4: a failed test at the repair bound is taken over.
        (
            check("accept"),
            FAILED,
            Progress(fixes=3),
            ProfileLimits(max_repair_rounds=3),
            True,
            check("take_over", ("the task's test fails",)),
        ),
    ],
)
def test_carried_out(given, test, progress, limits, can_take_over, expected):
    assert carried_out(given, test, progress, limits, can_take_over) == expected


def test_states():
    assert STATES == {
        "accept": "accepted",
        "fix": "fixing",
        "revise": "revised",
        "take_over": "taken_over",
        "ask": "asked",
    }
