interface OpenCodeArgs {
  agent: string;
  role: string;
  jobId: string;
  workDir: string;
  model?: string;
}

export function opencodeArgs({ agent, role, jobId, workDir, model }: OpenCodeArgs): string[] {
  // NOTE (opencode 1.18.x): `opencode run [message..]` requires the prompt as
  // a message. It is piped on stdin instead of argv: opencode's
  // resolveRunInput() uses piped stdin when the positional message is empty,
  // and piping avoids argv-length limits (E2BIG) for large Assembly prompts.
  //
  // `--file` is deliberately NOT passed: (a) the prompt file only contains the
  // same text we already deliver as the message, so attaching it adds nothing;
  // and (b) empirically, passing `--file` breaks model resolution for custom
  // config providers (`Model not found: <provider>/<model>`) — with --file,
  // opencode 1.18.16 resolves the model against a provider registry that has
  // not yet loaded config providers. The prompt file stays on disk for jobId/
  // watchdog bookkeeping.
  return [
    "run",
    "--agent", agent,
    ...(model ? ["--model", model] : []),
    // With no title OpenCode asks small_model to generate one, even for
    // one-shot jobs. Name the session without leaking prompt or path text.
    "--title", `Nexus ${role} ${jobId}`,
    "--dir", workDir,
    "--format", "json",
    "--dangerously-skip-permissions",
  ];
}
