# Epochvane Bridge

Adds Epochvane as an agent provider, so durable, governed Epochvane runs are ordinary Paseo chats.

## How it works

Epochvane runs plan, implement, validate, review and publish work as Temporal workflows on an Epochvane worker, inside isolated sandboxes. This plugin connects Paseo to the Epochvane API (`epochvane serve`); it never runs agents itself.

- **Start**: choose Epochvane as the agent in a workspace. The Epochvane project is matched from the workspace's git remote, or chosen with the Project control in the composer. Your first message becomes the run's request.
- **Choose a profile**: Paseo's model picker lists Project default and every Epochvane profile, with the model each role uses. The choice applies to the next run the chat starts. The Planner, Implementer and Reviewer selectors in the composer mix models per role, from the models the profile permits for that role.
- **Follow**: agent messages, tool use, validation results and the review stream into the chat. Edits expand to their diff and commands show their output. The plan appears as a task list that advances as the run works, and each finished task lists the files it changed. When the profile checks each task, the task's row shows the result: accepted, fixing, revised, taken over, or looping: checking. After each task the chat's worktree is fast-forwarded to the run's checkpoint, so the change counts and diff show what the run changed; a worktree with your own uncommitted edits or commits is never touched. The chat's overview shows where the run is: its status, whether the plan and publish were accepted, lines and files changed, validation and the review verdict.
- **Decide**: plan and publish approvals appear as permission prompts with Approve and Reject when the profile requires them. With `push: OnRequest` a run asks nothing: it finishes without publishing, and publishing happens only when you ask for it afterwards. A task the checks cannot settle appears as a prompt to go on or end the run, and a chat message has it fixed instead.
- **Recover**: a failed step never ends the chat. Automatic retries show as notes, and a failure that needs you appears as a prompt with the classification and a short diagnostic, offering Retry, Retry with each permitted model, and Abandon. A used-up run budget asks to Continue or Abandon. You can keep steering while it waits.
- **Steer**: a message while the run works interrupts the current step, which continues its session with your guidance; the guidance also applies to every later step. A message while a decision is pending revises it: the plan is redrawn, or the feedback is applied before publishing is asked again.
- **Stop**: stopping the agent stops the run. Typing a message while the run works never stops it; it interrupts the current step, which continues its session with your message.
- **Follow up**: a message after a run finishes gets a short reply first. The planner then decides what it means: a question about the work is answered with no new run, a request to push or open a change request publishes the run, a small clear change starts a continuing run with planning skipped, and anything larger starts a continuing run with a plan. A continuing run keeps the previous run's work on the same branch and base, from the files of its latest checkpoint, so the result is one cumulative diff. When the run publishes, an open change request is updated instead of duplicated; with `push: OnRequest` the continuing run pushes nothing, so an open change request is only updated when you ask to push. If routing fails, the message is treated as new work and the chat says so. A run closes with a short summary in plain sentences, not raw plan or review JSON. A new chat starts fresh, and switching projects starts fresh in that project.
- **Resume**: reopening a chat replays its runs and resumes one that is still going.

## Setup

Run `epochvane serve` where the daemon can reach it, then set the API URL and namespace under the plugin's Connection settings (defaults `http://127.0.0.1:8787` and `epochvane`). Paseo 0.21.4 or later.

## Data

The plugin sends your messages, decisions and the workspace's git remote URL (to match a project) to the configured Epochvane API, and receives run status and events from it. Messages after a run are sent with the run's summary, plan and changed file names. Nothing is sent anywhere else. Runs work on the Epochvane worker's own clone of the project; the plugin fetches each checkpoint from that clone into the chat's worktree with git, which needs the daemon to read the worker's workspaces (for example, both on one host).
