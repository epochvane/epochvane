from epochvane.resources.base import Model


class PlannedTask(Model):
    id: str
    title: str
    instructions: str


class Plan(Model):
    summary: str
    tasks: tuple[PlannedTask, ...]

    def describe(self) -> str:
        return "\n".join([self.summary, *(f"- {task.title}" for task in self.tasks)])


class TaskResult(Model):
    task_id: str
    summary: str


class Validation(Model):
    passed: bool
    report: str


class Review(Model):
    approved: bool
    summary: str
    issues: tuple[str, ...] = ()
