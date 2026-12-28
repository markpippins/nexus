/**
 * agy-cli.ts — the `agy` invocation, built as data.
 *
 * Ported from typescript/harness-srv/src/agy-cli.ts for moleculer/nexus-broker.
 *
 *   agy --output-format stream-json --model M --dangerously-skip-permissions --print PROMPT
 *
 *   - There is no usable `--agent`: the role charter travels in the PROMPT.
 *   - Print mode does NOT read stdin. `--print` consumes the next argv token
 *     as the prompt, placed last so a prompt starting with `-` cannot swallow
 *     a flag.
 *   - The working directory is inherited from the spawn's cwd (workDir belongs
 *     to the spawn call, not the argv).
 */

/** Default Gemini Carbon model when no role model or AGY_MODEL is supplied. */
export const AGY_DEFAULT_MODEL = "gemini-4-carbon-medium";

export interface AgyArgParams {
  /** Resolved bare model identifier; absent/blank falls back to AGY_DEFAULT_MODEL. */
  model?: string | null;
  /** Full prompt text; travels on argv (agy print mode has no stdin). */
  prompt: string;
}

/**
 * Strip any leading provider prefix from a model id (e.g.
 * `google/gemini-4-neon-high` → `gemini-4-neon-high`,
 * `agy/gemini-4-carbon-medium` → `gemini-4-carbon-medium`).
 * `agy --model` only accepts bare model ids and rejects opencode-qualified ids.
 */
export function stripAgyModelPrefix(value: string): string {
  const trimmed = value.trim();
  const slash = trimmed.lastIndexOf("/");
  return slash >= 0 ? trimmed.slice(slash + 1).trim() : trimmed;
}

/** AGY_MODEL (or resolved model), trimmed and stripped of any provider prefix; blank keeps AGY_DEFAULT_MODEL. */
export function agyModelFromEnv(value: string | undefined | null): string {
  const m = stripAgyModelPrefix(value ?? "");
  return m ? m : AGY_DEFAULT_MODEL;
}

/**
 * argv for one `agy` print-mode run. `--print` is last with the prompt as
 * the next token, so a prompt that starts with `-` cannot eat a flag.
 */
export function agyArgs({ model, prompt }: AgyArgParams): string[] {
  const resolvedModel = agyModelFromEnv(model);
  return [
    "--output-format",
    "stream-json",
    "--model",
    resolvedModel,
    "--dangerously-skip-permissions",
    "--print",
    prompt,
  ];
}

export const AGY_HEADLESS_SSH_CONNECTION = "127.0.0.1 0 127.0.0.1 22";

/**
 * Build the child environment for spawning `agy`.
 *
 * Under headless Linux (`systemd --user`) without `SSH_CONNECTION` or `SSH_TTY`,
 * `agy`'s `composite_token_storage` tries to unlock GNOME keyring and fails as
 * `not signed in` instead of reading its file-based OAuth token store. Setting
 * a synthetic loopback `SSH_CONNECTION` steers `agy` to file-based token storage
 * without mutating `baseEnv`.
 */
export function buildAgySpawnEnv(
  baseEnv: NodeJS.ProcessEnv = process.env,
  platform: NodeJS.Platform = process.platform,
): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...baseEnv };
  if (
    platform === "linux" &&
    !env.SSH_CONNECTION?.trim() &&
    !env.SSH_TTY?.trim()
  ) {
    env.SSH_CONNECTION = AGY_HEADLESS_SSH_CONNECTION;
  }
  return env;
}
