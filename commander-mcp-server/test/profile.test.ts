import { test } from "node:test";
import assert from "node:assert/strict";
import { parseProfile, ProfileError } from "../src/profile.js";

test("HTTP mode defaults to the read-only inspect profile", () => {
  const c = parseProfile(undefined, "http");
  assert.deepEqual(c, { profile: "inspect", write: false, exec: false });
  assert.equal(parseProfile("", "http").profile, "inspect");
});

test("stdio keeps its historical full behavior by default", () => {
  assert.deepEqual(parseProfile(undefined, "stdio"), { profile: "exec", write: true, exec: true });
});

test("explicit profiles map to capabilities", () => {
  assert.deepEqual(parseProfile("inspect", "stdio"), { profile: "inspect", write: false, exec: false });
  assert.deepEqual(parseProfile("WRITE", "http"), { profile: "write", write: true, exec: false });
  assert.deepEqual(parseProfile(" exec ", "http"), { profile: "exec", write: true, exec: true });
});

test("unknown profile names fail instead of falling back", () => {
  assert.throws(() => parseProfile("admin", "http"), ProfileError);
});
