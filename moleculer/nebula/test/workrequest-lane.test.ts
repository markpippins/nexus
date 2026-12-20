import { recordWorkRequestOutcome, createWorkRequestFollowup } from "../src/workrequest-lane";

const input = {
  requestId: "11111111-1111-4111-8111-111111111111",
  claimId: "22222222-2222-4222-8222-222222222222",
  jobId: "job", role: "planner", outcomeType: "blocked", summary: "request review",
  evidence: { question: "Is the event durable?" }, suggestedRole: "reviewer",
};

test("a blocked outcome and assistance child are returned from one SQL decision", async () => {
  const query = jest.fn().mockResolvedValue({ rows: [{ outcome_id: "o", followup_id: "child" }] });
  const result = await recordWorkRequestOutcome({ query }, input);
  expect(query).toHaveBeenCalledTimes(1);
  expect(query.mock.calls[0][0]).toContain("work_request_outcome_record_with_followup(");
  expect(query.mock.calls[0][1].slice(-2)).toEqual([input.evidence, "reviewer"]);
  expect(result).toEqual({ status: 201, body: { outcome_id: "o", followup_id: "child" } });
});

test("completion without a child preserves the outcome response shape", async () => {
  const query = jest.fn().mockResolvedValue({ rows: [{ outcome_id: "o", followup_id: null }] });
  const result = await recordWorkRequestOutcome({ query }, { ...input, outcomeType: "completed", suggestedRole: null });
  expect(result).toEqual({ status: 201, body: { outcome_id: "o" } });
});

test.each([
  ["work_request_outcome_record: job_mismatch", 409],
  ["work_request_followup_create: role_unknown", 422],
  ["offline", 500],
] as const)("propagates the atomic error %s", async (message, status) => {
  const query = jest.fn().mockRejectedValue(new Error(message));
  expect((await recordWorkRequestOutcome({ query }, input)).status).toBe(status);
  expect(query).toHaveBeenCalledTimes(1);
});

test("standalone follow-up criteria reach jsonb as JSON text", async () => {
  const query = jest.fn().mockResolvedValue({ rows: [{ followup_id: "child" }] });
  const result = await createWorkRequestFollowup({ query }, {
    outcomeId: input.claimId, title: "Review", description: "Verify", role: "reviewer",
    requestKind: "build", acceptanceCriteria: ["ack"], createdBy: "planner",
  });
  expect(result.status).toBe(201);
  expect(query.mock.calls[0][1][5]).toBe('["ack"]');
});
