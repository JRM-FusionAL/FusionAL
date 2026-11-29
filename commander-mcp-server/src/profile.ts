/**
 * Capability profiles. A profile decides which tools are *registered* and
 * which filesystem operations the path guard will permit; it is chosen once
 * at process start from COMMANDER_PROFILE and never changes at runtime.
 *
 *   inspect  read-only filesystem tools. No file writes, no process tools.
 *   write    inspect + file write tools, limited to COMMANDER_WRITE_ROOTS.
 *   exec     write + process/shell tools. Children get an allowlisted env.
 *
 * HTTP mode defaults to `inspect`, so command execution is always an
 * explicit operator decision. Local stdio keeps its historical behavior
 * (`exec`, writable everywhere under ALLOWED_ROOT) because there the caller
 * is the user who launched the process.
 */
export type ProfileName = "inspect" | "write" | "exec";

export interface Capabilities {
  profile: ProfileName;
  write: boolean;
  exec: boolean;
}

export class ProfileError extends Error {}

export function capabilitiesFor(profile: ProfileName): Capabilities {
  return {
    profile,
    write: profile === "write" || profile === "exec",
    exec: profile === "exec",
  };
}

export function parseProfile(raw: string | undefined, transport: "http" | "stdio"): Capabilities {
  const value = (raw ?? "").trim().toLowerCase();
  if (value === "") return capabilitiesFor(transport === "stdio" ? "exec" : "inspect");
  if (value === "inspect" || value === "write" || value === "exec") return capabilitiesFor(value);
  throw new ProfileError(`Unknown COMMANDER_PROFILE '${raw}'. Expected one of: inspect, write, exec.`);
}

export function currentTransport(): "http" | "stdio" {
  return process.env.TRANSPORT === "http" ? "http" : "stdio";
}

const capabilities = parseProfile(process.env.COMMANDER_PROFILE, currentTransport());

export function getCapabilities(): Capabilities {
  return capabilities;
}

export function assertExecEnabled(caps: Capabilities = capabilities): void {
  if (!caps.exec) {
    throw new ProfileError(`Process execution is disabled in the '${caps.profile}' profile.`);
  }
}
