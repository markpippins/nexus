import "@typespec/http";

using TypeSpec.Http;

/**
 * Nexus-to-Nexus Correspondence Contract v1 (NC-01, NC-02, NC-03).
 * Protocol-neutral envelope, external observation intake, and epistemic separation.
 */
@service(#{ title: "Nexus Correspondence Service" })
namespace Nexus.Correspondence.V1;

enum AdapterKind {
  rest,
  mcp,
  file,
}

enum EnvelopeKind {
  observation_report,
  correction,
  retraction,
  inquiry,
  inquiry_response,
}

enum ReceiptState {
  stored,
  replayed,
  quarantined_collision,
  unresolved_predecessor,
}

enum AssessmentVerdict {
  SUPPORTED,
  REFUTED,
  UNDETERMINED,
  CONFLICTING,
  INAPPLICABLE,
}

model CorrespondenceEnvelope {
  envelopeVersion: string;
  originId: string;
  messageId: string;
  targetInstance: string;
  sentAt: string;
  kind: EnvelopeKind;
  classification?: string;
  quotesMessageId?: string;
  supersedesMessageId?: string;
  retractsMessageId?: string;
  body: Record<unknown>;
}

model DeliveryAttempt {
  attemptId: string;
  adapter: AdapterKind;
  receivedAt: string;
  callerOrigin: string;
}

model CorrespondenceReceipt {
  correspondenceId: string;
  receiptId: string;
  originId: string;
  messageId: string;
  contentDigest: string;
  state: ReceiptState;
  receiptOnly: boolean;
  replayed: boolean;
  deliveryCount: int32;
  recordedAt: string;
}

@route("/api/correspondence")
interface CorrespondenceApi {
  @post
  @route("/reports")
  submitObservationReport(
    @header("x-correspondence-origin") callerOrigin: string,
    @body envelope: CorrespondenceEnvelope,
  ): {
    @statusCode statusCode: 201 | 200;
    @body receipt: CorrespondenceReceipt;
  } | {
    @statusCode statusCode: 400 | 401 | 403 | 409 | 413 | 503;
    @body error: { error: string; code: string; details?: Record<unknown> };
  };

  @get
  @route("/receipts/{receiptId}")
  getReceipt(
    @header("x-correspondence-origin") callerOrigin: string,
    @path receiptId: string,
  ): CorrespondenceReceipt | {
    @statusCode statusCode: 401 | 403 | 404;
    @body error: { error: string; code: string };
  };
}
