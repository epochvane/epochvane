import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { checkpointOf, currentBranch, followBranch, runGit, syncWorktree } from "../server/worktree";

const IDENTITY = ["-c", "user.name=t", "-c", "user.email=t@t"];

function git(cwd: string, ...args: string[]): string {
  return execFileSync("git", ["-C", cwd, ...IDENTITY, ...args], { encoding: "utf8" }).trim();
}

/** An origin, a run's clone with a checkpoint ref beside it, and a chat worktree. */
function repos() {
  const root = mkdtempSync(join(tmpdir(), "epv-sync-"));
  const origin = join(root, "origin");
  execFileSync("git", ["init", "-q", "-b", "main", origin]);
  writeFileSync(join(origin, "a.txt"), "a\n");
  git(origin, "add", ".");
  git(origin, "commit", "-q", "-m", "base");

  const run = join(root, "run");
  const gitDir = join(root, "run.git");
  execFileSync("git", ["clone", "-q", "--separate-git-dir", gitDir, origin, run]);
  const chat = join(root, "chat");
  execFileSync("git", ["clone", "-q", origin, chat]);
  git(chat, "checkout", "-q", "-b", "chat-branch");

  const checkpoint = (file: string) => {
    writeFileSync(join(run, file), `${file}\n`);
    git(run, "add", "--all");
    const tree = git(run, "write-tree");
    let parent: string;
    try {
      parent = git(run, "rev-parse", "--verify", "-q", "refs/epochvane/checkpoint");
    } catch {
      parent = git(run, "rev-parse", "HEAD");
    }
    const commit = git(run, "commit-tree", "-p", parent, "-m", file, tree);
    git(run, "update-ref", "refs/epochvane/checkpoint", commit);
    return { commit, ref: "refs/epochvane/checkpoint", gitDir };
  };
  const push = (commit: string) =>
    git(run, "push", "-q", "origin", `${commit}:refs/heads/chat-branch`);
  return { chat, checkpoint, push };
}

test("a clean chat worktree follows each checkpoint", async () => {
  const { chat, checkpoint } = repos();
  const first = checkpoint("b.txt");
  assert.deepEqual(await syncWorktree(runGit, chat, first), { synced: true });
  assert.equal(git(chat, "rev-parse", "HEAD"), first.commit);
  assert.equal(git(chat, "rev-parse", "--abbrev-ref", "HEAD"), "chat-branch");

  const second = checkpoint("c.txt");
  assert.deepEqual(await syncWorktree(runGit, chat, second), { synced: true });
  assert.equal(git(chat, "rev-parse", "HEAD"), second.commit);
  assert.equal(git(chat, "diff", "--name-only", "main", "HEAD"), "b.txt\nc.txt");
  assert.deepEqual(await syncWorktree(runGit, chat, second), { synced: true });
});

test("uncommitted edits in the chat worktree are never touched", async () => {
  const { chat, checkpoint } = repos();
  writeFileSync(join(chat, "mine.txt"), "mine\n");
  const result = await syncWorktree(runGit, chat, checkpoint("b.txt"));
  assert.deepEqual(result, {
    synced: false,
    reason: "this chat's worktree has uncommitted changes",
  });
  assert.equal(git(chat, "log", "-1", "--format=%s"), "base");
});

test("a chat branch with its own commits is left alone", async () => {
  const { chat, checkpoint } = repos();
  writeFileSync(join(chat, "mine.txt"), "mine\n");
  git(chat, "add", ".");
  git(chat, "commit", "-q", "-m", "mine");
  const result = await syncWorktree(runGit, chat, checkpoint("b.txt"));
  assert.equal(result.synced, false);
  assert.equal(git(chat, "log", "-1", "--format=%s"), "mine");
});

test("a pushed branch fast-forwards a clean worktree on that branch", async () => {
  const { chat, checkpoint, push } = repos();
  const first = checkpoint("b.txt");
  push(first.commit);
  assert.deepEqual(await followBranch(runGit, chat, "chat-branch"), { synced: true });
  assert.equal(git(chat, "rev-parse", "HEAD"), first.commit);
  assert.equal(git(chat, "rev-parse", "--abbrev-ref", "HEAD"), "chat-branch");
});

test("followBranch fast-forwards after syncWorktree to a first checkpoint", async () => {
  const { chat, checkpoint, push } = repos();
  assert.deepEqual(await syncWorktree(runGit, chat, checkpoint("b.txt")), { synced: true });
  const second = checkpoint("c.txt");
  push(second.commit);
  assert.deepEqual(await followBranch(runGit, chat, "chat-branch"), { synced: true });
  assert.equal(git(chat, "rev-parse", "HEAD"), second.commit);
});

test("followBranch leaves an untracked file's worktree alone", async () => {
  const { chat, checkpoint, push } = repos();
  writeFileSync(join(chat, "mine.txt"), "mine\n");
  push(checkpoint("b.txt").commit);
  assert.deepEqual(await followBranch(runGit, chat, "chat-branch"), {
    synced: false,
    reason: "this chat's worktree has uncommitted changes",
  });
  assert.equal(git(chat, "log", "-1", "--format=%s"), "base");
});

test("followBranch refuses a worktree on another branch", async () => {
  const { chat, checkpoint, push } = repos();
  git(chat, "checkout", "-q", "-b", "other");
  push(checkpoint("b.txt").commit);
  assert.deepEqual(await followBranch(runGit, chat, "chat-branch"), {
    synced: false,
    reason: "this chat's worktree is on `other`, not `chat-branch`",
  });
  assert.equal(git(chat, "log", "-1", "--format=%s"), "base");
});

test("followBranch refuses a local commit the pushed branch lacks", async () => {
  const { chat, checkpoint, push } = repos();
  writeFileSync(join(chat, "mine.txt"), "mine\n");
  git(chat, "add", ".");
  git(chat, "commit", "-q", "-m", "mine");
  push(checkpoint("b.txt").commit);
  const result = await followBranch(runGit, chat, "chat-branch");
  assert.equal(result.synced, false);
  assert.equal(git(chat, "log", "-1", "--format=%s"), "mine");
});

test("currentBranch reports the checked-out branch or undefined", async () => {
  const { chat } = repos();
  assert.equal(await currentBranch(runGit, chat), "chat-branch");
  git(chat, "checkout", "--detach", "-q", "HEAD");
  assert.equal(await currentBranch(runGit, chat), undefined);
  assert.equal(await currentBranch(runGit, mkdtempSync(join(tmpdir(), "epv-nongit-"))), undefined);
});

test("only well-formed checkpoint data is used", () => {
  const good = { commit: "a".repeat(40), ref: "refs/epochvane/checkpoint", gitDir: "/w.git" };
  assert.deepEqual(checkpointOf(good), good);
  assert.equal(checkpointOf({ ...good, commit: "HEAD" }), undefined);
  assert.equal(checkpointOf({ ...good, ref: "refs/heads/main" }), undefined);
  assert.equal(checkpointOf({ ...good, ref: "refs/epochvane/x y" }), undefined);
  assert.equal(checkpointOf({ ...good, gitDir: "relative.git" }), undefined);
  assert.equal(checkpointOf({ ...good, gitDir: "--upload-pack=x" }), undefined);
});
