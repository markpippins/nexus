/**
 * Python datetime.isoformat() / total_seconds() compatible helpers.
 *
 * PostgreSQL timestamptz values arrive as raw strings such as
 * "2026-12-16 21:38:49.140556+00". Python's datetime.isoformat() emits
 * "2026-12-16T21:38:49.140556+00:00"; the twin matches that shape.
 */

const ISO_RE =
  /^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.(\d+))?\s*(Z|[+-]\d{2}(?::?\d{2})?)?$/;

function normalizeOffset(offset?: string): string {
  if (!offset || offset === "Z" || offset === "+00" || offset === "+0000") return "+00:00";
  if (offset[0] === "+" || offset[0] === "-") {
    const sign = offset[0];
    const digits = offset.slice(1).replace(":", "");
    const hh = digits.slice(0, 2);
    const mm = digits.slice(2, 4) || "00";
    return `${sign}${hh}:${mm}`;
  }
  return "+00:00";
}

export function toPythonIso(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  if (value instanceof Date) {
    return value.toISOString().replace(/\.(\d{3})Z$/, ".$1000+00:00");
  }
  const s = String(value);
  const m = ISO_RE.exec(s);
  if (!m) return s;
  const [, date, time, frac, offset] = m;
  const fraction = frac && parseInt(frac, 10) !== 0 ? `.${frac.padEnd(6, "0").slice(0, 6)}` : "";
  return `${date}T${time}${fraction}${normalizeOffset(offset)}`;
}

function microsFromParts(
  date: string,
  time: string,
  frac: string | undefined,
  offset: string | undefined,
): number {
  const [y, mo, d] = date.split("-").map(Number);
  const [hh, mm, ss] = time.split(":").map(Number);
  const fraction = frac ? parseInt(frac.padEnd(6, "0").slice(0, 6), 10) : 0;
  let offsetMinutes = 0;
  const off = normalizeOffset(offset);
  if (off !== "+00:00" && off !== "-00:00") {
    const sign = off[0] === "-" ? -1 : 1;
    const [oh, om] = off.slice(1).split(":").map(Number);
    offsetMinutes = sign * (oh * 60 + om);
  }
  const utcMs = Date.UTC(y, mo - 1, d, hh, mm, ss) - offsetMinutes * 60_000;
  return utcMs * 1000 + fraction;
}

export function epochMicros(value: unknown): number | null {
  if (value === null || value === undefined) return null;
  if (value instanceof Date) return value.getTime() * 1000;
  const m = ISO_RE.exec(String(value));
  if (!m) {
    const ms = Date.parse(String(value));
    return Number.isNaN(ms) ? null : ms * 1000;
  }
  return microsFromParts(m[1], m[2], m[3], m[4]);
}

function pad(n: number, width: number): string {
  return String(n).padStart(width, "0");
}

/** Current UTC time in Python datetime.now(timezone.utc).isoformat() shape. */
export function nowIso(): string {
  const d = new Date();
  const base = d.toISOString(); // 2026-12-17T03:00:00.123Z
  const noMs = base.replace(/\.\d{3}Z$/, "");
  const micros = `${base.slice(base.indexOf(".") + 1, base.indexOf(".") + 4)}000`;
  return `${noMs}.${micros}+00:00`;
}

export function cutoffIso(minutes: number): string {
  const d = new Date(Date.now() - minutes * 60_000);
  const iso = d.toISOString();
  return iso.replace(/\.(\d{3})Z$/, ".$100000+00:00");
}

export interface AgentTimeclockRow {
  id: string | { toString(): string };
  role: string;
  model: string;
  session_id: string | null;
  clock_in: unknown;
  clock_out: unknown;
  status: string;
  metadata?: unknown;
}

export function rowToDict(row: AgentTimeclockRow): Record<string, unknown> {
  const clockInMicros = epochMicros(row.clock_in);
  const clockOutMicros = epochMicros(row.clock_out);
  let durationSeconds = 0;
  if (row.clock_in) {
    const end = row.clock_out ? clockOutMicros : Date.now() * 1000;
    if (end !== null && clockInMicros !== null) {
      durationSeconds = (end - clockInMicros) / 1_000_000;
    }
  }
  return {
    id: String(row.id),
    role: row.role,
    model: row.model,
    session_id: row.session_id ?? null,
    clock_in: toPythonIso(row.clock_in),
    clock_out: toPythonIso(row.clock_out),
    status: row.status,
    metadata: row.metadata ?? null,
    duration_seconds: durationSeconds,
  };
}
