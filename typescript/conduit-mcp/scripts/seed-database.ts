// The W-B3 proof grant covers only a throwaway nexus_wb3_seed_<epoch>.
// Validate the entire identifier before opening a connection or scheduling teardown.
export function seedDatabase(dsn: string): string {
  const name = new URL(dsn).pathname.slice(1);
  if (!/^nexus_wb3_seed_[0-9]{1,13}$/.test(name)) {
    throw new Error('refusing to run: expected nexus_wb3_seed_<epoch>');
  }
  return name;
}
