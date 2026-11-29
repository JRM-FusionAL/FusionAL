/**
 * Environment for child processes, built from an allowlist.
 *
 * Commander's own environment holds its inbound key (COMMANDER_API_KEY) and
 * whatever else the container was started with. None of that is inherited:
 * a child sees only the names below (copied from Commander's environment
 * when present), any extra names the operator lists in
 * COMMANDER_CHILD_ENV_ALLOW, and caller overrides that name an allowed
 * variable. Secret-looking names are refused even when listed.
 */

export const BASE_CHILD_ENV_ALLOW: readonly string[] = [
  "PATH",
  "HOME",
  "LANG",
  "LANGUAGE",
  "LC_ALL",
  "LC_CTYPE",
  "TZ",
  "TERM",
];

export class ChildEnvError extends Error {}

const NAME_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;
const SECRET_NAME_RE = /(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE|SESSION)/i;
const MAX_VALUE_LENGTH = 4096;

function assertNotSecretName(name: string): void {
  if (name.toUpperCase().startsWith("COMMANDER_") || SECRET_NAME_RE.test(name)) {
    throw new ChildEnvError(`Environment variable '${name}' cannot be passed to child processes.`);
  }
}

/** Parses COMMANDER_CHILD_ENV_ALLOW (comma-separated names) and validates each. */
export function parseExtraAllow(raw: string | undefined): string[] {
  if (!raw) return [];
  const names = raw
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  for (const name of names) {
    if (!NAME_RE.test(name)) throw new ChildEnvError(`COMMANDER_CHILD_ENV_ALLOW: invalid name '${name}'.`);
    assertNotSecretName(name);
  }
  return names;
}

export interface ChildEnvOptions {
  base?: NodeJS.ProcessEnv;
  extraAllow?: readonly string[];
  overrides?: Record<string, string>;
}

/**
 * Returns the environment object to hand to spawn()/exec(). Throws
 * ChildEnvError if an override names a variable outside the allowlist, is
 * not a valid name, is secret-looking, or has a malformed value.
 */
export function buildChildEnv(opts: ChildEnvOptions = {}): Record<string, string> {
  const base = opts.base ?? process.env;
  const extra = opts.extraAllow ?? parseExtraAllow(process.env.COMMANDER_CHILD_ENV_ALLOW);
  for (const name of extra) assertNotSecretName(name);
  const allowed = new Set<string>([...BASE_CHILD_ENV_ALLOW, ...extra]);

  const env: Record<string, string> = Object.create(null);
  for (const name of allowed) {
    const value = base[name];
    if (typeof value === "string") env[name] = value;
  }

  for (const [name, value] of Object.entries(opts.overrides ?? {})) {
    if (!NAME_RE.test(name)) throw new ChildEnvError(`Invalid environment variable name '${name}'.`);
    assertNotSecretName(name);
    if (!allowed.has(name)) {
      throw new ChildEnvError(
        `Environment variable '${name}' is not in the child allowlist (${[...allowed].join(", ")}).`
      );
    }
    if (typeof value !== "string" || value.includes("\0") || value.length > MAX_VALUE_LENGTH) {
      throw new ChildEnvError(`Invalid value for environment variable '${name}'.`);
    }
    env[name] = value;
  }

  return { ...env };
}
