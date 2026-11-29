import { test } from "node:test";
import assert from "node:assert/strict";
import { buildChildEnv, parseExtraAllow, ChildEnvError } from "../src/childEnv.js";

const base: NodeJS.ProcessEnv = {
  PATH: "/usr/bin:/bin",
  HOME: "/home/node",
  LANG: "C.UTF-8",
  TZ: "UTC",
  COMMANDER_API_KEY: "dummy-inbound-key",
  GITHUB_TOKEN: "dummy-token",
  SHOWCASE_MCP_API_KEY: "dummy-showcase",
  NODE_OPTIONS: "--require /evil.js",
  LD_PRELOAD: "/evil.so",
  EXTRA_FLAG: "yes",
};

test("child env contains only allowlisted names present in the parent", () => {
  const env = buildChildEnv({ base, extraAllow: [] });
  assert.deepEqual(Object.keys(env).sort(), ["HOME", "LANG", "PATH", "TZ"]);
});

test("service credentials and loader variables never reach the child", () => {
  const env = buildChildEnv({ base, extraAllow: [] });
  for (const name of ["COMMANDER_API_KEY", "GITHUB_TOKEN", "SHOWCASE_MCP_API_KEY", "NODE_OPTIONS", "LD_PRELOAD"]) {
    assert.equal(name in env, false, name);
  }
  assert.ok(!Object.values(env).some((v) => v.startsWith("dummy-")));
});

test("operator allow-list adds harmless names", () => {
  const env = buildChildEnv({ base, extraAllow: parseExtraAllow("EXTRA_FLAG, MISSING_ONE") });
  assert.equal(env.EXTRA_FLAG, "yes");
  assert.equal("MISSING_ONE" in env, false);
});

test("operator allow-list refuses secret-looking and COMMANDER_ names", () => {
  for (const bad of ["GITHUB_TOKEN", "COMMANDER_API_KEY", "COMMANDER_PROFILE", "DB_PASSWORD", "SESSION_ID", "bad name", "1ABC"]) {
    assert.throws(() => parseExtraAllow(bad), ChildEnvError, bad);
  }
});

test("buildChildEnv also refuses a secret name smuggled in via extraAllow", () => {
  assert.throws(() => buildChildEnv({ base, extraAllow: ["COMMANDER_API_KEY"] }), ChildEnvError);
});

test("overrides on allowed names are applied", () => {
  const env = buildChildEnv({ base, extraAllow: [], overrides: { LANG: "en_US.UTF-8", TZ: "America/New_York" } });
  assert.equal(env.LANG, "en_US.UTF-8");
  assert.equal(env.TZ, "America/New_York");
  assert.equal(env.PATH, "/usr/bin:/bin");
});

test("overrides outside the allowlist are rejected", () => {
  for (const name of ["LD_PRELOAD", "NODE_OPTIONS", "GITHUB_TOKEN", "COMMANDER_API_KEY", "EXTRA_FLAG", "__proto__"]) {
    assert.throws(() => buildChildEnv({ base, extraAllow: [], overrides: { [name]: "x" } }), ChildEnvError, name);
  }
});

test("override values are validated", () => {
  assert.throws(() => buildChildEnv({ base, extraAllow: [], overrides: { LANG: "a\0b" } }), ChildEnvError);
  assert.throws(() => buildChildEnv({ base, extraAllow: [], overrides: { LANG: "x".repeat(5000) } }), ChildEnvError);
  assert.throws(() => buildChildEnv({ base, extraAllow: [], overrides: { "BAD=NAME": "x" } }), ChildEnvError);
});

test("the result is a plain copy; mutating it does not touch the parent env", () => {
  const env = buildChildEnv({ base, extraAllow: [] });
  env.PATH = "/changed";
  assert.equal(base.PATH, "/usr/bin:/bin");
});
