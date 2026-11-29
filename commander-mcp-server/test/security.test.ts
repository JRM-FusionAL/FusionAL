import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createGuard, PathAccessError, realPathLoose } from "../src/security.js";

let tmp: string;
let root: string;
let scratch: string;
let outside: string;

before(() => {
  tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "commander-sec-")));
  root = path.join(tmp, "root");
  scratch = path.join(root, "scratch");
  outside = path.join(tmp, "outside");
  fs.mkdirSync(scratch, { recursive: true });
  fs.mkdirSync(path.join(root, "readonly"), { recursive: true });
  fs.mkdirSync(outside, { recursive: true });
  fs.writeFileSync(path.join(root, "readonly", "a.txt"), "a");
  fs.writeFileSync(path.join(outside, "secret.txt"), "s");
  fs.symlinkSync(outside, path.join(root, "link-out")); // dir symlink to outside
  fs.symlinkSync(outside, path.join(scratch, "link-out"));
  fs.symlinkSync(path.join(outside, "not-yet.txt"), path.join(scratch, "dangling")); // dangling file symlink
  fs.symlinkSync(path.join(root, "readonly"), path.join(scratch, "link-ro")); // inside root but outside write roots
  fs.symlinkSync(path.join(scratch, "loop-b"), path.join(scratch, "loop-a"));
  fs.symlinkSync(path.join(scratch, "loop-a"), path.join(scratch, "loop-b"));
});

after(() => fs.rmSync(tmp, { recursive: true, force: true }));

const guard = () => createGuard({ allowedRoot: root, writeRoots: [scratch] });

test("reads inside the root are allowed, relative and absolute", () => {
  const g = guard();
  assert.equal(g.resolveSafePath("readonly/a.txt"), path.join(root, "readonly", "a.txt"));
  assert.equal(g.resolveSafePath(path.join(root, "readonly")), path.join(root, "readonly"));
});

test("paths outside the root are denied, including .. traversal", () => {
  const g = guard();
  for (const p of ["/etc/passwd", "../outside/secret.txt", path.join(outside, "secret.txt"), "scratch/../../outside"]) {
    assert.throws(() => g.resolveSafePath(p), PathAccessError, p);
  }
});

test("a sibling whose name merely starts with the root name is outside", () => {
  fs.mkdirSync(root + "-sibling", { recursive: true });
  assert.throws(() => guard().resolveSafePath(root + "-sibling/x"), PathAccessError);
});

test("a name starting with two dots inside the root is not mistaken for traversal", () => {
  assert.equal(guard().resolveSafePath("scratch/..hidden"), path.join(scratch, "..hidden"));
});

test("read through a symlink that points outside the root is denied", () => {
  assert.throws(() => guard().resolveSafePath("link-out/secret.txt"), PathAccessError);
});

test("creation under a symlinked ancestor (new file) is denied in write mode", () => {
  const g = guard();
  assert.throws(() => g.resolveSafePath("scratch/link-out/new.txt", "write"), PathAccessError);
  assert.throws(() => g.resolveSafePath("scratch/link-out/deep/er/new.txt", "write"), PathAccessError);
  assert.throws(() => g.resolveSafePath("link-out/new.txt", "write"), PathAccessError);
});

test("a dangling symlink as the final component is followed and denied", () => {
  assert.throws(() => guard().resolveSafePath("scratch/dangling", "write"), PathAccessError);
  assert.throws(() => guard().resolveSafePath("scratch/dangling"), PathAccessError);
});

test("symlink loops are denied", () => {
  assert.throws(() => guard().resolveSafePath("scratch/loop-a/x", "write"));
});

test("writes are allowed inside a write root, for new and existing paths", () => {
  const g = guard();
  assert.equal(g.resolveSafePath("scratch/new/dir/file.txt", "write"), path.join(scratch, "new", "dir", "file.txt"));
  assert.equal(g.resolveSafePath("scratch", "write"), scratch);
});

test("writes outside the write roots are denied even though reads are allowed", () => {
  const g = guard();
  assert.doesNotThrow(() => g.resolveSafePath("readonly/a.txt"));
  assert.throws(() => g.resolveSafePath("readonly/a.txt", "write"), PathAccessError);
  assert.throws(() => g.resolveSafePath("readonly/new.txt", "write"), PathAccessError);
  assert.throws(() => g.resolveSafePath("new-top-level.txt", "write"), PathAccessError);
});

test("a symlink inside the write root that points at a read-only area cannot be written through", () => {
  const g = guard();
  assert.doesNotThrow(() => g.resolveSafePath("scratch/link-ro/a.txt")); // readable: real path is inside the root
  assert.throws(() => g.resolveSafePath("scratch/link-ro/a.txt", "write"), PathAccessError);
  assert.throws(() => g.resolveSafePath("scratch/link-ro/new.txt", "write"), PathAccessError);
});

test("a guard with no write roots denies every write", () => {
  const g = createGuard({ allowedRoot: root, writeRoots: [] });
  assert.throws(() => g.resolveSafePath("scratch/x.txt", "write"), /read-only profile/);
  assert.doesNotThrow(() => g.resolveSafePath("scratch/x.txt"));
});

test("write roots must sit inside the allowed root", () => {
  assert.throws(() => createGuard({ allowedRoot: root, writeRoots: [outside] }), PathAccessError);
});

test("narrowing allowed directories cannot widen past the root", () => {
  const g = guard();
  const r = g.setAllowedDirectories([scratch, outside]);
  assert.deepEqual(r.accepted, [scratch]);
  assert.deepEqual(r.rejected, [outside]);
  assert.throws(() => g.resolveSafePath("readonly/a.txt"), PathAccessError);
  assert.doesNotThrow(() => g.resolveSafePath("scratch/x"));
});

test("an allowed root that is itself reached through a symlink still works", () => {
  const alias = path.join(tmp, "root-alias");
  fs.symlinkSync(root, alias);
  const g = createGuard({ allowedRoot: alias, writeRoots: [path.join(alias, "scratch")] });
  assert.doesNotThrow(() => g.resolveSafePath("readonly/a.txt"));
  assert.doesNotThrow(() => g.resolveSafePath("scratch/new.txt", "write"));
  assert.throws(() => g.resolveSafePath("link-out/secret.txt"), PathAccessError);
});

test("realPathLoose resolves the existing prefix and appends the rest", () => {
  assert.equal(realPathLoose(path.join(scratch, "a", "b")), path.join(scratch, "a", "b"));
  assert.equal(realPathLoose(path.join(root, "link-out", "x", "y")), path.join(outside, "x", "y"));
});

test("command blocklist still blocks dangerous commands", () => {
  const g = guard();
  assert.throws(() => g.assertCommandAllowed("rm -rf /"), /blocked by security policy/);
  assert.doesNotThrow(() => g.assertCommandAllowed("ls -la"));
  g.addBlockedPattern("\\bforbidden\\b");
  assert.throws(() => g.assertCommandAllowed("run forbidden thing"));
});
