import path from "node:path";
import { realpathSync, lstatSync, readlinkSync } from "node:fs";
import { DEFAULT_SHELL } from "./constants.js";
import { getCapabilities, currentTransport } from "./profile.js";
import type { SecurityConfig } from "./types.js";

export class PathAccessError extends Error {
  override name = "PathAccessError";
}

const DEFAULT_BLOCKED_COMMAND_PATTERNS: string[] = [
  "rm\\s+-rf\\s+/(\\s|$)",
  "rm\\s+-rf\\s+/\\*",
  ":\\(\\)\\s*\\{.*\\|.*&.*\\};?:", // fork bomb
  "mkfs(\\.|\\s)",
  "dd\\s+if=.*of=/dev/(sd|nvme|hd)",
  "\\bshutdown\\b",
  "\\breboot\\b",
  "\\bpoweroff\\b",
  "chmod\\s+-R\\s+000\\s+/",
  "chown\\s+-R\\s+.*\\s+/(\\s|$)",
  ">\\s*/dev/sd[a-z]",
  "curl.*\\|\\s*sh",
  "wget.*\\|\\s*sh",
];

export type AccessMode = "read" | "write";

function isInside(dir: string, candidate: string): boolean {
  const rel = path.relative(dir, candidate);
  return rel === "" || (rel !== ".." && !rel.startsWith(".." + path.sep) && !path.isAbsolute(rel));
}

/**
 * Resolves symlinks for a path that may not exist yet, or may be a dangling
 * symlink. Existing prefixes are resolved with realpath; a dangling link is
 * followed to its target; components that do not exist are appended as-is
 * (they cannot be symlinks). Throws on symlink loops.
 */
export function realPathLoose(p: string, depth = 0): string {
  if (depth > 40) throw new PathAccessError("Access denied: too many levels of symbolic links.");
  try {
    return realpathSync(p);
  } catch (err) {
    const code = (err as NodeJS.ErrnoException).code;
    if (code !== "ENOENT" && code !== "ENOTDIR") throw err;
  }
  let st;
  try {
    st = lstatSync(p);
  } catch {
    st = null;
  }
  if (st?.isSymbolicLink()) {
    // Dangling symlink: the OS would create/write the link *target*.
    return realPathLoose(path.resolve(path.dirname(p), readlinkSync(p)), depth + 1);
  }
  const parent = path.dirname(p);
  if (parent === p) return p;
  return path.join(realPathLoose(parent, depth + 1), path.basename(p));
}

export interface GuardOptions {
  /** Hard ceiling for every path. Absolute. */
  allowedRoot: string;
  /** Directories (inside allowedRoot) where write-mode access is allowed. */
  writeRoots: string[];
  blockedCommandPatterns?: string[];
  defaultShell?: string;
}

export interface Guard {
  allowedRoot: string;
  writeRoots: string[];
  getConfig(): SecurityConfig;
  setAllowedDirectories(dirs: string[]): { accepted: string[]; rejected: string[] };
  resolveSafePath(inputPath: string, mode?: AccessMode): string;
  assertCommandAllowed(command: string): void;
  addBlockedPattern(pattern: string): void;
}

export function createGuard(opts: GuardOptions): Guard {
  const allowedRoot = path.resolve(opts.allowedRoot);
  const writeRoots = opts.writeRoots.map((d) => path.resolve(d));
  for (const wr of writeRoots) {
    if (!isInside(allowedRoot, wr)) {
      throw new PathAccessError(`Write root '${wr}' is not inside ALLOWED_ROOT '${allowedRoot}'.`);
    }
  }
  const config: SecurityConfig = {
    allowedDirectories: [allowedRoot],
    blockedCommandPatterns: [...(opts.blockedCommandPatterns ?? DEFAULT_BLOCKED_COMMAND_PATTERNS)],
    defaultShell: opts.defaultShell ?? DEFAULT_SHELL,
  };

  const realDirOf = (dir: string): string => {
    try {
      return realpathSync(dir);
    } catch {
      return dir;
    }
  };
  // A directory grants access to a candidate if the candidate is inside it
  // either lexically or after symlink resolution of both sides.
  const insideAny = (dirs: string[], lexical: string, real: string): boolean =>
    dirs.some((d) => isInside(d, lexical) && isInside(realDirOf(d), real));

  function resolveSafePath(inputPath: string, mode: AccessMode = "read"): string {
    const resolved = path.isAbsolute(inputPath) ? path.resolve(inputPath) : path.resolve(allowedRoot, inputPath);

    if (!config.allowedDirectories.some((d) => isInside(d, resolved))) {
      throw new PathAccessError(
        `Access denied: '${inputPath}' resolves to '${resolved}', which is outside the allowed directories (${config.allowedDirectories.join(", ")}). ` +
          `Use fs_list_directory or config_get to see what's accessible.`
      );
    }

    // Also check the *real* (symlink-resolved) path so a symlink inside an
    // allowed dir can't point outside it. This has to hold when `resolved`
    // does not exist yet (fs_write_file to a new file under a symlinked
    // ancestor such as allowedRoot/foo -> /etc) and when its last component
    // is a dangling symlink, so existence is never used to skip the check.
    const real = realPathLoose(resolved);
    const allowedByReal = config.allowedDirectories.some((d) => isInside(realDirOf(d), real));
    if (!allowedByReal) {
      throw new PathAccessError(
        `Access denied: '${inputPath}' resolves through a symlink to '${real}', which is outside the allowed directories.`
      );
    }

    if (mode === "write" && !insideAny(writeRoots, resolved, real)) {
      throw new PathAccessError(
        writeRoots.length === 0
          ? `Access denied: this server has no writable directories (read-only profile).`
          : `Access denied: '${inputPath}' is outside the writable directories (${writeRoots.join(", ")}).`
      );
    }

    return resolved;
  }

  return {
    allowedRoot,
    writeRoots,
    getConfig: () => ({
      allowedDirectories: [...config.allowedDirectories],
      blockedCommandPatterns: [...config.blockedCommandPatterns],
      defaultShell: config.defaultShell,
    }),
    setAllowedDirectories(dirs) {
      const accepted: string[] = [];
      const rejected: string[] = [];
      for (const dir of dirs) {
        const resolved = path.resolve(dir);
        if (isInside(allowedRoot, resolved)) accepted.push(resolved);
        else rejected.push(dir);
      }
      if (accepted.length > 0) config.allowedDirectories = accepted;
      return { accepted, rejected };
    },
    resolveSafePath,
    assertCommandAllowed(command) {
      for (const pattern of config.blockedCommandPatterns) {
        if (new RegExp(pattern, "i").test(command)) {
          throw new CommandBlockedError(
            `Command blocked by security policy (matched pattern: ${pattern}). ` +
              `If this is a false positive, adjust blockedCommandPatterns via config, but understand what you're removing first.`
          );
        }
      }
    },
    addBlockedPattern(pattern) {
      new RegExp(pattern); // validate it compiles before storing it
      if (!config.blockedCommandPatterns.includes(pattern)) config.blockedCommandPatterns.push(pattern);
    },
  };
}

/** Parses COMMANDER_WRITE_ROOTS: comma-separated absolute paths. */
export function parseWriteRoots(raw: string | undefined): string[] {
  if (!raw) return [];
  return raw
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean)
    .map((s) => {
      if (!path.isAbsolute(s)) throw new PathAccessError(`COMMANDER_WRITE_ROOTS entries must be absolute paths: '${s}'.`);
      return path.resolve(s);
    });
}

function defaultWriteRoots(allowedRoot: string): string[] {
  const caps = getCapabilities();
  if (!caps.write) return []; // inspect profile: nothing is writable, whatever the env says
  const configured = parseWriteRoots(process.env.COMMANDER_WRITE_ROOTS);
  if (configured.length > 0) return configured;
  // Local stdio keeps its historical behavior: the whole root is writable.
  return currentTransport() === "stdio" ? [allowedRoot] : [];
}

const ALLOWED_ROOT = path.resolve(process.env.ALLOWED_ROOT || "/data");
const guard = createGuard({ allowedRoot: ALLOWED_ROOT, writeRoots: defaultWriteRoots(ALLOWED_ROOT) });

export function getConfig(): SecurityConfig {
  return guard.getConfig();
}

export function getAllowedRoot(): string {
  return guard.allowedRoot;
}

export function getWriteRoots(): string[] {
  return [...guard.writeRoots];
}

/**
 * Narrow (or reset) the working set of allowed directories. Every entry
 * must already resolve inside ALLOWED_ROOT or it's rejected outright.
 */
export function setAllowedDirectories(dirs: string[]): { accepted: string[]; rejected: string[] } {
  return guard.setAllowedDirectories(dirs);
}

/**
 * Resolves a user-supplied path (relative or absolute) against the allowed
 * directories, following symlinks, and throws PathAccessError if the final
 * real path lands outside every allowed directory (or, for mode "write",
 * outside every writable directory). Use the returned path, never the raw
 * input, for every fs operation.
 */
export function resolveSafePath(inputPath: string, mode: AccessMode = "read"): string {
  return guard.resolveSafePath(inputPath, mode);
}

export class CommandBlockedError extends Error {
  override name = "CommandBlockedError";
}

/**
 * Checks a shell command string against the blocked-pattern list.
 * Throws CommandBlockedError with the matched pattern if blocked.
 */
export function assertCommandAllowed(command: string): void {
  guard.assertCommandAllowed(command);
}

export function addBlockedPattern(pattern: string): void {
  guard.addBlockedPattern(pattern);
}
