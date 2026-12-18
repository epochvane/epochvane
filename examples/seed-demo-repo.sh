#!/usr/bin/env sh
set -eu
origin="${1:-/tmp/epochvane-demo.git}"
work="$(mktemp -d)"
rm -rf "$origin"
git init --quiet --bare --initial-branch=main "$origin"
git init --quiet --initial-branch=main "$work"
mkdir -p "$work/src" "$work/test"
cat > "$work/src/slugify.js" <<'JS'
export function slugify(text) {
  return text
    .toLowerCase()
    .trim()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
}
JS
cat > "$work/test/slugify.test.js" <<'JS'
import { test } from "node:test";
import assert from "node:assert/strict";
import { slugify } from "../src/slugify.js";

test("slugifies words", () => {
  assert.equal(slugify("  Hello, World! "), "hello-world");
});
JS
cat > "$work/package.json" <<'JSON'
{ "name": "epochvane-demo", "type": "module", "scripts": { "test": "node --test" } }
JSON
printf '# Demo\n\nSmall library used to exercise Epochvane. Run tests with `node --test`.\n' > "$work/AGENTS.md"
git -C "$work" add --all
git -C "$work" -c user.name=seed -c user.email=seed@localhost commit --quiet -m "Initial commit"
git -C "$work" push --quiet "$origin" main
rm -rf "$work"
echo "$origin"
