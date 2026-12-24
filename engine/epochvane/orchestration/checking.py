from dataclasses import dataclass

from epochvane.agents import TaskCheck, Validation
from epochvane.resources.profile import ProfileLimits


@dataclass(frozen=True)
class Progress:
    fixes: int = 0
    taken_over: bool = False
    revisions: int = 0


def unreviewed(test: Validation | None, loop: str) -> TaskCheck:
    if not loop and (test is None or test.passed):
        summary = "the task has no test" if test is None else "the task test passed"
        return TaskCheck(decision="accept", summary=summary)
    issues: list[str] = []
    if test is not None and not test.passed:
        issues.append("the task's test fails")
    if loop:
        issues.append(loop)
    return TaskCheck(decision="fix", summary="the task is not finished", issues=tuple(issues))


def carried_out(
    check: TaskCheck,
    test: Validation | None,
    progress: Progress,
    limits: ProfileLimits,
    can_take_over: bool,
) -> TaskCheck:
    result = check
    if result.decision == "accept" and test is not None and not test.passed:
        issues = (
            result.issues
            if "the task's test fails" in result.issues
            else (
                *result.issues,
                "the task's test fails",
            )
        )
        result = result.model_copy(update={"decision": "fix", "issues": issues})
    if result.decision == "revise" and progress.revisions >= limits.max_plan_revisions:
        result = result.model_copy(update={"decision": "ask"})
    if result.decision == "fix" and progress.taken_over:
        result = result.model_copy(update={"decision": "ask"})
    if result.decision == "fix" and progress.fixes >= limits.max_repair_rounds:
        result = result.model_copy(update={"decision": "take_over"})
    if result.decision == "take_over" and (not can_take_over or progress.taken_over):
        result = result.model_copy(update={"decision": "ask"})
    return result


STATES = {
    "accept": "accepted",
    "fix": "fixing",
    "revise": "revised",
    "take_over": "taken_over",
    "ask": "asked",
}
