// Run cleanup even on assertion failure. Preserve both diagnostics when it fails too.
export async function withFixtureCleanup(run: () => Promise<void>, cleanup: () => Promise<void>) {
  const errors: unknown[] = [];
  for (const step of [run, cleanup]) {
    try {
      await step();
    } catch (error) {
      errors.push(error);
    }
  }
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new AggregateError(errors, errors.map(String).join('\n'));
}
