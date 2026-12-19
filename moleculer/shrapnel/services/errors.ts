// @ts-nocheck — verbatim incumbent JS file; rename-only, typecheck disabled for strict TS compile
export class ApiError extends Error {
  constructor(status, message, details) {
    super(message);
    this.status = status;
    this.details = details;
  }
}

export function badRequest(message, details) {
  return new ApiError(400, message, details);
}

export function notFound(message) {
  return new ApiError(404, message || 'not found');
}

export function conflict(message, details) {
  return new ApiError(409, message, details);
}

// 503: a dependency this route needs is not present. Used by the sheet routes
// while sql/V166__sheet_phase1_manual_sheets.sql is still an unapplied DBA
// draft — a client must be able to tell "not deployed yet" from "broken".
export function unavailable(message, details) {
  return new ApiError(503, message, details);
}
