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

/** AGY_MODEL (or resolved model), trimmed; anything blank keeps AGY_DEFAULT_MODEL. */
export function agyModelFromEnv(value: string | undefined | null): string {
  const m = (value ?? "").trim();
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
