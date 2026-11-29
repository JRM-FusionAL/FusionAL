// End-to-end checks through the real HTTP entry point (dist-test/src/index.js),
// one server process per profile, with harmless fixtures in a temp dir.
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import net from "node:net";
import { spawn, type ChildProcess } from "node:child_process";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const entry = path.join(here, "..", "src", "index.js");
const KEY = "dummy-inbound-key-for-tests";

let tmp: string;
let root: string;
let scratch: string;
const servers: ChildProcess[] = [];

before(() => {
  tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "commander-e2e-")));
  root = path.join(tmp, "data");
  scratch = path.join(root, "scratch");
  fs.mkdirSync(scratch, { recursive: true });
  fs.mkdirSync(path.join(root, "read"), { recursive: true });
  fs.writeFileSync(path.join(root, "read", "hello.txt"), "hello from read area");
  fs.mkdirSync(path.join(tmp, "outside"));
  fs.symlinkSync(path.join(tmp, "outside"), path.join(scratch, "escape"));
});

after(() => {
  for (const s of servers) s.kill("SIGKILL");
  fs.rmSync(tmp, { recursive: true, force: true });
});

async function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address() as net.AddressInfo;
      srv.close(() => resolve(port));
    });
    srv.on("error", reject);
  });
}

async function start(env: Record<string, string>): Promise<string> {
  const port = await freePort();
  const child = spawn(process.execPath, [entry], {
    env: {
      PATH: process.env.PATH ?? "",
      TRANSPORT: "http",
      HOST: "127.0.0.1",
      PORT: String(port),
      COMMANDER_API_KEY: KEY,
      DUMMY_SECRET_TOKEN: "dummy-secret-value",
      ALLOWED_ROOT: root,
      ...env,
    },
    stdio: ["ignore", "ignore", "pipe"],
  });
  servers.push(child);
  const base = `http://127.0.0.1:${port}`;
  for (let i = 0; i < 100; i++) {
    try {
      const r = await fetch(`${base}/health`);
      if (r.ok) return base;
    } catch {
      /* not up yet */
    }
    await new Promise((r) => setTimeout(r, 50));
  }
  throw new Error("server did not start");
}

let nextId = 1;
async function rpc(base: string, method: string, params: unknown, key: string | null = KEY) {
  const headers: Record<string, string> = { "content-type": "application/json", accept: "application/json, text/event-stream" };
  if (key !== null) headers["x-api-key"] = key;
  const res = await fetch(`${base}/mcp`, { method: "POST", headers, body: JSON.stringify({ jsonrpc: "2.0", id: nextId++, method, params }) });
  return { status: res.status, body: (await res.json()) as any };
}
async function toolNames(base: string): Promise<string[]> {
  const r = await rpc(base, "tools/list", {});
  return r.body.result.tools.map((t: { name: string }) => t.name).sort();
}
async function call(base: string, name: string, args: unknown) {
  const r = await rpc(base, "tools/call", { name, arguments: args });
  return r.body;
}
const text = (r: any): string => r.result?.content?.[0]?.text ?? JSON.stringify(r);

const READ_TOOLS = ["config_get", "config_set_allowed_directories", "fs_get_file_info", "fs_list_directory", "fs_read_file", "fs_read_multiple_files", "fs_search_code", "fs_search_files"];

test("inspect profile (the HTTP default): read tools only, no write, no process", async () => {
  const base = await start({});
  assert.equal((await (await fetch(`${base}/health`)).json()).profile, "inspect");
  const names = await toolNames(base);
  assert.deepEqual(names, READ_TOOLS);
  assert.ok(!names.some((n) => n.startsWith("proc_") || n === "fs_write_file"));

  assert.match(text(await call(base, "fs_read_file", { path: "read/hello.txt" })), /hello from read area/);

  // Calling tools that are not registered fails and has no effect.
  const w = await call(base, "fs_write_file", { path: "scratch/x.txt", content: "x" });
  assert.ok(w.error || w.result?.isError, JSON.stringify(w));
  assert.equal(fs.existsSync(path.join(scratch, "x.txt")), false);
  const p = await call(base, "proc_start", { command: "touch " + path.join(scratch, "spawned") });
  assert.ok(p.error || p.result?.isError, JSON.stringify(p));
  await new Promise((r) => setTimeout(r, 300));
  assert.equal(fs.existsSync(path.join(scratch, "spawned")), false);
});

test("inspect profile ignores COMMANDER_WRITE_ROOTS", async () => {
  const base = await start({ COMMANDER_PROFILE: "inspect", COMMANDER_WRITE_ROOTS: scratch });
  assert.deepEqual(await toolNames(base), READ_TOOLS);
  const cfg = await call(base, "config_get", {});
  assert.deepEqual(cfg.result.structuredContent.writeRoots, []);
});

test("HTTP key check still applies", async () => {
  const base = await start({});
  assert.equal((await rpc(base, "tools/list", {}, null)).status, 401);
  assert.equal((await rpc(base, "tools/list", {}, "wrong")).status, 401);
});

test("write profile: writes only inside write roots, still no process tools", async () => {
  const base = await start({ COMMANDER_PROFILE: "write", COMMANDER_WRITE_ROOTS: scratch });
  const names = await toolNames(base);
  assert.ok(names.includes("fs_write_file") && names.includes("fs_edit_block"));
  assert.ok(!names.some((n) => n.startsWith("proc_")));

  assert.match(text(await call(base, "fs_write_file", { path: "scratch/ok.txt", content: "fine" })), /bytesWritten/);
  assert.equal(fs.readFileSync(path.join(scratch, "ok.txt"), "utf8"), "fine");

  const ro = await call(base, "fs_write_file", { path: "read/nope.txt", content: "x" });
  assert.match(text(ro), /outside the writable directories/);
  assert.equal(fs.existsSync(path.join(root, "read", "nope.txt")), false);

  const mv = await call(base, "fs_move_file", { source: "read/hello.txt", destination: "scratch/hello.txt" });
  assert.match(text(mv), /outside the writable directories/);
  assert.equal(fs.existsSync(path.join(root, "read", "hello.txt")), true);

  const esc = await call(base, "fs_write_file", { path: "scratch/escape/new.txt", content: "x" });
  assert.match(text(esc), /symlink|outside/);
  assert.equal(fs.existsSync(path.join(tmp, "outside", "new.txt")), false);
});

test("write/exec profiles refuse to start in HTTP mode without write roots", async () => {
  const port = await freePort();
  const child = spawn(process.execPath, [entry], {
    env: { PATH: process.env.PATH ?? "", TRANSPORT: "http", PORT: String(port), COMMANDER_API_KEY: KEY, ALLOWED_ROOT: root, COMMANDER_PROFILE: "exec" },
    stdio: ["ignore", "ignore", "pipe"],
  });
  servers.push(child);
  const code: number | null = await new Promise((resolve) => child.on("exit", resolve));
  assert.equal(code, 1);
});

test("exec profile: processes run, with an allowlisted environment only", async () => {
  const base = await start({ COMMANDER_PROFILE: "exec", COMMANDER_WRITE_ROOTS: scratch, LANG: "C.UTF-8" });
  const names = await toolNames(base);
  assert.ok(names.includes("proc_start") && names.includes("config_add_blocked_command_pattern"));

  const r = await call(base, "proc_start", { command: "env", cwd: "scratch", timeout_ms: 800 });
  const out: string = r.result.structuredContent.stdout;
  assert.match(out, /^PATH=/m);
  assert.doesNotMatch(out, /COMMANDER_API_KEY|DUMMY_SECRET_TOKEN|dummy-inbound|dummy-secret|COMMANDER_PROFILE|ALLOWED_ROOT/);
  assert.equal(r.result.structuredContent.cwd, scratch);

  // default cwd is the first write root, not the whole read area
  const d = await call(base, "proc_start", { command: "pwd", timeout_ms: 500 });
  assert.equal(d.result.structuredContent.stdout.trim(), scratch);

  // blocklist and path checks still apply
  assert.match(text(await call(base, "proc_start", { command: "rm -rf /" })), /blocked by security policy/);
  assert.match(text(await call(base, "proc_start", { command: "ls", cwd: "/etc" })), /Access denied/);
});
