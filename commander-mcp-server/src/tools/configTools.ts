import { z } from "zod";
import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { getConfig, setAllowedDirectories, addBlockedPattern, getAllowedRoot, getWriteRoots } from "../security.js";
import type { Capabilities } from "../profile.js";

export function registerConfigTools(server: McpServer, caps: Capabilities): void {
  server.registerTool(
    "config_get",
    {
      title: "Get Server Config",
      description: `View this server's current security configuration: which directories are accessible, which command patterns are blocked, and the default shell.

Returns: { profile, allowedRoot, writeRoots, allowedDirectories, blockedCommandPatterns, defaultShell }. profile is inspect, write or exec; writeRoots lists the only directories file writes are allowed in (empty when read-only).
allowedRoot is a hard ceiling set at server startup (ALLOWED_ROOT env var) and can never be widened at runtime.`,
      inputSchema: {},
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
    },
    async () => {
      const cfg = getConfig();
      const output = { profile: caps.profile, allowedRoot: getAllowedRoot(), writeRoots: getWriteRoots(), ...cfg };
      return { content: [{ type: "text", text: JSON.stringify(output, null, 2) }], structuredContent: output };
    }
  );

  server.registerTool(
    "config_set_allowed_directories",
    {
      title: "Set Allowed Directories",
      description: `Narrow (or reset) which directories filesystem/process tools can touch. Every directory must already be inside the hard ALLOWED_ROOT ceiling set at server startup — this tool can restrict access further, never widen it beyond that root.

Args:
  - directories (string[]): Absolute paths, all must resolve inside ALLOWED_ROOT.

Returns: { accepted: string[], rejected: string[] } — rejected entries were outside ALLOWED_ROOT and were ignored.`,
      inputSchema: { directories: z.array(z.string()).min(1).describe("Absolute directory paths") },
      annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false },
    },
    async ({ directories }) => {
      const result = setAllowedDirectories(directories);
      return { content: [{ type: "text", text: JSON.stringify(result, null, 2) }], structuredContent: result };
    }
  );

  // The blocklist only guards proc_start, so it exists only when processes can run.
  if (caps.exec) {
    server.registerTool(
      "config_add_blocked_command_pattern",
      {
        title: "Add Blocked Command Pattern",
        description: `Add a regex pattern to the command blocklist checked by proc_start. Patterns are additive and case-insensitive; there's no tool to remove the built-in defaults, by design.

  Args:
    - pattern (string): A valid regular expression (JavaScript syntax) to block.

  Returns: { added: true, pattern } or an error if the pattern doesn't compile.`,
        inputSchema: { pattern: z.string().min(1).describe("Regex pattern to add to the blocklist") },
        annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false },
      },
      async ({ pattern }) => {
        try {
          addBlockedPattern(pattern);
          return { content: [{ type: "text", text: JSON.stringify({ added: true, pattern }) }] };
        } catch (err) {
          return { content: [{ type: "text", text: `Invalid regex: ${(err as Error).message}` }], isError: true };
        }
      }
    );
  }
}
