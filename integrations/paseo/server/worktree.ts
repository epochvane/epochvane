import { execCommand } from "@getpaseo/plugin/server";

/** Runs git in a directory and resolves stdout, or rejects with git's message. */
export type Git = (cwd: string, args: string[]) => Promise<string>;

export const runGit: Git = async (cwd, args) => {
  try {
    const { stdout } = await execCommand("git", ["-C", cwd, ...args], {
      timeout: 120_000,
      maxBuffer: 16 * 1024 * 1024,
    });
    return stdout;
  } catch (error) {
    const stderr = (error as { stderr?: unknown }).stderr;
    const text = typeof stderr === "string" && stderr.trim() ? stderr.trim() : String(error);
    throw new Error(text.split("\n").at(-1) ?? text);
  }
};

/** What a run's `checkpoint` event says about where its work so far can be fetched. */
export interface Checkpoint {
  commit: string;
  ref: string;
  gitDir: string;
}

export function checkpointOf(data: Record<string, unknown>): Checkpoint | undefined {
  const { commit, ref, gitDir } = data;
  if (typeof commit !== "string" || !/^[0-9a-f]{40}([0-9a-f]{24})?$/.test(commit)) return;
  if (typeof ref !== "string" || !/^refs\/epochvane\/[A-Za-z0-9._/-]+$/.test(ref)) return;
  if (typeof gitDir !== "string" || !gitDir.startsWith("/")) return;
  return { commit, ref, gitDir };
}

export type SyncResult = { synced: true } | { synced: false; reason: string };

/**
 * Fast-forward the chat's worktree to a run's checkpoint, so Paseo's change counts, file list
 * and diff show the run's work. Never overwrites anything: it only moves a clean worktree whose
 * branch the checkpoint already contains.
 */
export async function syncWorktree(git: Git, cwd: string, checkpoint: Checkpoint): Promise<SyncResult> {
  const refused = (reason: string): SyncResult => ({ synced: false, reason });
  try {
    await git(cwd, ["rev-parse", "--show-toplevel"]);
  } catch {
    return refused("this chat's folder is not a git worktree");
  }
  if ((await git(cwd, ["status", "--porcelain"])).trim())
    return refused("this chat's worktree has uncommitted changes");
  try {
    await git(cwd, ["fetch", "--no-tags", "--quiet", "--", checkpoint.gitDir, checkpoint.ref]);
    await git(cwd, ["cat-file", "-e", `${checkpoint.commit}^{commit}`]);
  } catch (error) {
    return refused(`the run's changes could not be fetched (${message(error)})`);
  }
  const head = (await git(cwd, ["rev-parse", "HEAD"])).trim();
  if (head === checkpoint.commit) return { synced: true };
  try {
    await git(cwd, ["merge-base", "--is-ancestor", head, checkpoint.commit]);
  } catch {
    return refused("this chat's branch has commits the run does not");
  }
  await git(cwd, ["merge", "--ff-only", "--quiet", checkpoint.commit]);
  return { synced: true };
}

/** The branch a folder has checked out; undefined when detached or not a git worktree. */
export async function currentBranch(git: Git, cwd: string): Promise<string | undefined> {
  try {
    return (await git(cwd, ["branch", "--show-current"])).trim() || undefined;
  } catch {
    return undefined;
  }
}

/**
 * Fast-forward the chat's worktree to the branch a run pushed. Only a clean worktree on that
 * branch is moved, and only forward.
 */
export async function followBranch(git: Git, cwd: string, branch: string): Promise<SyncResult> {
  const refused = (reason: string): SyncResult => ({ synced: false, reason });
  try {
    await git(cwd, ["rev-parse", "--show-toplevel"]);
  } catch {
    return refused("this chat's folder is not a git worktree");
  }
  const current = await currentBranch(git, cwd);
  if (current !== branch)
    return refused(
      current
        ? `this chat's worktree is on \`${current}\`, not \`${branch}\``
        : `this chat's worktree is not on \`${branch}\``,
    );
  if ((await git(cwd, ["status", "--porcelain"])).trim())
    return refused("this chat's worktree has uncommitted changes");
  const tracking = `refs/remotes/origin/${branch}`;
  try {
    await git(cwd, ["fetch", "--no-tags", "--quiet", "origin", `+refs/heads/${branch}:${tracking}`]);
  } catch (error) {
    return refused(`the pushed branch could not be fetched (${message(error)})`);
  }
  try {
    await git(cwd, ["merge", "--ff-only", "--quiet", tracking]);
  } catch (error) {
    return refused(`it could not be fast-forwarded (${message(error)})`);
  }
  return { synced: true };
}

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}
