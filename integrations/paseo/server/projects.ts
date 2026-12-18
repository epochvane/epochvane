import { execCommand } from "@getpaseo/plugin/server";
import type { Project } from "../shared/epochvane";

export async function originOf(cwd: string): Promise<string | undefined> {
  try {
    const { stdout } = await execCommand("git", ["-C", cwd, "remote", "get-url", "origin"], {
      timeout: 5000,
    });
    return stdout.trim() || undefined;
  } catch {
    return undefined;
  }
}

export function matchProject(projects: readonly Project[], origin?: string): string | undefined {
  if (origin) {
    const wanted = repositoryKey(origin);
    const found = projects.find((project) => repositoryKey(project.repository) === wanted);
    if (found) return found.name;
  }
  return projects.length === 1 ? projects[0].name : undefined;
}

export function repositoryKey(url: string): string {
  return url
    .trim()
    .replace(/^[a-z+]+:\/\//i, "")
    .replace(/^[^@/]+@/, "")
    .replace(/^([^/:]+):(?!\d+\/)/, "$1/")
    .replace(/\.git$/i, "")
    .replace(/\/+$/, "")
    .toLowerCase();
}
