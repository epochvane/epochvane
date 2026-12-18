from typing import Literal

from .base import Model, RefField, Resource


class Repository(Model):
    provider: Literal["GitLab", "GitHub", "Git"]
    url: str
    default_branch: str = "main"
    credentials_ref: RefField | None = None


class ProjectTools(Model):
    access_policy_refs: list[RefField] = []


class ProjectContext(Model):
    instruction_files: list[str] = []
    include: list[str] = []
    exclude: list[str] = []


class Validation(Model):
    commands: list[str] = []


class Publishing(Model):
    branch_prefix: str = "epochvane/"
    draft_merge_request: bool = True
    require_approval: bool = True


class Deployment(Model):
    strategy: Literal["GitOpsOnly", "None"] = "GitOpsOnly"
    direct_cluster_changes: Literal["Denied", "Allowed"] = "Denied"


class AgentProjectSpec(Model):
    repository: Repository
    default_profile_ref: RefField
    tools: ProjectTools = ProjectTools()
    context: ProjectContext = ProjectContext()
    validation: Validation = Validation()
    publishing: Publishing = Publishing()
    deployment: Deployment = Deployment()


class AgentProject(Resource):
    kind: Literal["AgentProject"] = "AgentProject"
    spec: AgentProjectSpec
