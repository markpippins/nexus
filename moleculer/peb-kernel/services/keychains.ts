/**
 * PEB adapter for the governed Keychains trigger boundary — port of
 * python/peb-kernel/src/peb_kernel/keychains.py.
 *
 * Writes one source-scoped PEB decision event into resolution outbox while the
 * PEB store transaction is open. No commit is performed here.
 */
import type { PoolClient } from "pg";
import { buildDoctrineSnapshot, doctrineSnapshotFromDict } from "./doctrine.js";
import { canonicalJson, pythonIsoFromDate, utcNow } from "./domain.js";

function isMapping(value: unknown): value is Record<string, any> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function pyOr(...values: unknown[]): any {
  for (const value of values) {
    if (value !== null && value !== undefined && value !== "" && value !== false) return value;
  }
  return values.length ? values[values.length - 1] : null;
}

function nested(binding: any, key: string): Record<string, any> {
  const value = binding ? binding[key] : null;
  return isMapping(value) ? value : {};
}

export class PebKeychainsAdapter {
  static readonly sourceNamespace = "peb";
  static readonly schemaVersion = 1;
  static readonly bindingDecisionClass = "deny_contract_promotion";
  static readonly negativeDispositions = new Set([
    "refused", "unknown", "stale", "drift", "quarantined", "superseded", "rolled_back",
  ]);

  async emitTransaction(connection: PoolClient, transaction: any): Promise<void> {
    const binding = PebKeychainsAdapter.bindingDecision(transaction);
    const outcome = PebKeychainsAdapter.outcome(transaction, binding);
    const sourceEventId = PebKeychainsAdapter.sourceEventId(transaction, binding);
    const eventKind = PebKeychainsAdapter.eventKind(outcome, binding);
    const now = pythonIsoFromDate(utcNow());
    const readSet = PebKeychainsAdapter.readSet(transaction, binding);
    const payload = PebKeychainsAdapter.payload(transaction, binding, outcome);

    await connection.query(
      `INSERT INTO resolution.keychain_event_outbox (
          source_namespace, source_event_id, event_kind, outcome,
          schema_version, aggregate_id, causation_id, correlation_id,
          actor, contract_id, evaluator_id, law_id, effective_at, recorded_at,
          read_set, payload, checkpoint_status
       ) VALUES (
          $1, $2, $3, $4, $5, $6, $7, $8,
          $9, $10, $11, $12, $13, $14,
          $15::jsonb, $16::jsonb, $17
       )
       ON CONFLICT (source_namespace, source_event_id) DO NOTHING`,
      [
        PebKeychainsAdapter.sourceNamespace,
        sourceEventId,
        eventKind,
        outcome,
        PebKeychainsAdapter.schemaVersion,
        String(transaction.entityId),
        String(transaction.id),
        transaction.idempotencyKey,
        "peb-kernel",
        PebKeychainsAdapter.contractId(binding),
        PebKeychainsAdapter.evaluatorId(binding),
        PebKeychainsAdapter.lawId(binding),
        PebKeychainsAdapter.effectiveAt(binding, transaction),
        now,
        canonicalJson(readSet),
        canonicalJson(payload),
        binding !== null || outcome === "committed" ? "pending" : "not_applicable",
      ],
    );
  }

  static bindingDecision(transaction: any): Record<string, any> | null {
    const input = transaction?.input;
    if (!isMapping(input)) return null;
    const candidate = input.binding_decision;
    if (candidate === null || candidate === undefined) return null;
    if (!isMapping(candidate)) throw new Error("binding_decision must be an object");
    const decisionClass = candidate.decision_class;
    if (decisionClass !== PebKeychainsAdapter.bindingDecisionClass) {
      throw new Error(`unauthorized Keychains decision class: ${JSON.stringify(decisionClass)}`);
    }
    const required = [
      "decision_id", "disposition", "authority_level", "decision_class",
      "evaluation_fingerprint", "replay_context", "evidence_ids",
      "contract", "evaluator", "doctrine_ids",
    ];
    const missing = required.filter((field) => {
      const value = candidate[field];
      return value === null || value === undefined || value === "";
    });
    if (missing.length) {
      throw new Error("binding decision missing provenance: " + missing.join(", "));
    }
    if (!isMapping(candidate.contract) || !candidate.contract.version) {
      throw new Error("binding decision missing provenance: contract.version");
    }
    if (!isMapping(candidate.evaluator) || !candidate.evaluator.version) {
      throw new Error("binding decision missing provenance: evaluator.version");
    }
    if (
      !candidate.authorization_ref &&
      !candidate.authority_ref &&
      !candidate.grant_id
    ) {
      throw new Error("binding decision missing provenance: authorization_ref");
    }
    const observation = candidate.observation_window;
    if (observation !== null && observation !== undefined) {
      if (!isMapping(observation)) {
        throw new Error("observation_window must be an object");
      }
      const observationRequired = [
        "activation_ref", "activated_at", "window_start", "window_end",
        "binding_owner", "authority_ref",
      ];
      const missingObservation = observationRequired.filter((field) => {
        const value = observation[field];
        return value === null || value === undefined || value === "";
      });
      if (missingObservation.length) {
        throw new Error(
          "observation window missing provenance: " + missingObservation.join(", "),
        );
      }
      const parseIso = (raw: unknown, name: string): Date => {
        const text = String(raw).replace(/Z/g, "+00:00");
        if (!/[+-]\d{2}:?\d{2}$/.test(text)) {
          throw new Error("observation window bounds must include a timezone");
        }
        const d = new Date(text);
        if (Number.isNaN(d.getTime())) {
          throw new Error(`${name} must be ISO-8601`);
        }
        return d;
      };
      let activated: Date;
      let start: Date;
      let end: Date;
      try {
        activated = parseIso(observation.activated_at, "activated_at");
        start = parseIso(observation.window_start, "window_start");
        end = parseIso(observation.window_end, "window_end");
      } catch (err) {
        if (err instanceof Error && err.message.includes("timezone")) throw err;
        throw new Error("observation window bounds must be ISO-8601 timestamps");
      }
      if (start.getTime() < activated.getTime() || start.getTime() > end.getTime()) {
        throw new Error(
          "observation window bounds must start at/after activation and end after start",
        );
      }
    }
    return candidate;
  }

  static outcome(transaction: any, binding: Record<string, any> | null): string {
    if (binding) {
      const disposition = binding.disposition;
      if (disposition === "allow") return "committed";
      if (PebKeychainsAdapter.negativeDispositions.has(disposition)) return String(disposition);
      throw new Error(`unsupported binding disposition: ${JSON.stringify(disposition)}`);
    }
    const value = transaction?.admissionResult ?? null;
    if (value === "ALLOWED") return "committed";
    if (value === "REJECTED") return "rejected";
    return "unknown";
  }

  static sourceEventId(transaction: any, binding: Record<string, any> | null): string {
    if (!binding) return `transaction:${transaction.id}`;
    const decisionId = binding.decision_id;
    const fingerprint = binding.evaluation_fingerprint;
    if (!decisionId || !fingerprint) {
      throw new Error("binding decision requires decision_id and evaluation_fingerprint");
    }
    return `binding:${decisionId}:${fingerprint}`;
  }

  static eventKind(outcome: string, binding: Record<string, any> | null): string {
    const prefix = binding ? "peb.deny_contract_promotion" : "peb.admission";
    return `${prefix}.${outcome}`;
  }

  static contractId(binding: Record<string, any> | null): string {
    const contract = nested(binding, "contract");
    return String(pyOr(contract.id, "governed-trigger.v1"));
  }

  static evaluatorId(binding: Record<string, any> | null): string | null {
    const evaluator = nested(binding, "evaluator");
    return evaluator.id !== null && evaluator.id !== undefined ? String(evaluator.id) : null;
  }

  static lawId(binding: Record<string, any> | null): string | null {
    if (!binding) return null;
    const doctrineIds = binding.doctrine_ids;
    if (Array.isArray(doctrineIds) && doctrineIds.length) {
      return doctrineIds.map((item) => String(item)).join(",");
    }
    return binding.law_id !== null && binding.law_id !== undefined ? String(binding.law_id) : null;
  }

  static effectiveAt(binding: Record<string, any> | null, transaction: any): any {
    return binding && binding.as_of ? binding.as_of : transaction.createdAt ?? null;
  }

  static observation(binding: Record<string, any> | null): Record<string, any> {
    const value = binding ? binding.observation_window : null;
    return isMapping(value) ? value : {};
  }

  static authorizationRef(transaction: any, binding: Record<string, any> | null): any {
    const outer = isMapping(transaction?.input) ? transaction.input : {};
    const observation = PebKeychainsAdapter.observation(binding);
    if (binding) {
      return pyOr(
        observation.authorization_ref,
        binding.authorization_ref,
        binding.authority_ref,
        binding.grant_id,
        outer.authorization_ref,
        outer.authority_ref,
        outer.grant_id,
        null,
      );
    }
    return pyOr(outer.authorization_ref, outer.authority_ref, outer.grant_id, null);
  }

  static doctrineSnapshot(transaction: any, binding: Record<string, any> | null): Record<string, any> | null {
    const input = transaction?.input;
    const sources = [binding, input].filter(isMapping);
    for (const source of sources) {
      const candidate = source.doctrine_snapshot;
      if (candidate !== null && candidate !== undefined) {
        if (!isMapping(candidate)) throw new Error("doctrine_snapshot must be an object");
        if (Object.prototype.hasOwnProperty.call(candidate, "snapshot_id")) {
          return doctrineSnapshotFromDict(candidate);
        }
        try {
          return buildDoctrineSnapshot({
            system_prompt: candidate.system_prompt,
            bootstrap: candidate.bootstrap,
            active_procedure_cards: candidate.active_procedure_cards,
          });
        } catch (err) {
          if (err instanceof TypeError || err instanceof Error) {
            throw new Error("doctrine_snapshot component inputs are invalid");
          }
          throw err;
        }
      }
      const snapshotId = source.doctrine_snapshot_id;
      if (snapshotId) return { doctrine_snapshot_id: String(snapshotId) };
    }
    return null;
  }

  static addDoctrineProvenance(target: Record<string, any>, snapshot: Record<string, any> | null): void {
    if (!snapshot) return;
    if (Object.prototype.hasOwnProperty.call(snapshot, "snapshot_id")) {
      target.doctrine_snapshot = { ...snapshot };
      target.doctrine_snapshot_id = snapshot.snapshot_id;
    } else if (snapshot.doctrine_snapshot_id) {
      target.doctrine_snapshot_id = snapshot.doctrine_snapshot_id;
    }
  }

  static readSet(transaction: any, binding: Record<string, any> | null): Record<string, any> {
    const readSet: Record<string, any> = {
      transaction_id: String(transaction.id),
      entity_id: transaction.entityId,
      tool_name: transaction.toolName,
      admission_result: transaction.admissionResult ?? null,
      before_hash: transaction.beforeHash ?? null,
      after_hash: transaction.afterHash ?? null,
    };
    const snapshot = PebKeychainsAdapter.doctrineSnapshot(transaction, binding);
    if (!binding) {
      PebKeychainsAdapter.addDoctrineProvenance(readSet, snapshot);
      return readSet;
    }
    const contract = nested(binding, "contract");
    const evaluator = nested(binding, "evaluator");
    const observation = PebKeychainsAdapter.observation(binding);
    const outer = isMapping(transaction?.input) ? transaction.input : {};
    Object.assign(readSet, {
      decision_class: binding.decision_class ?? null,
      binding_owner: pyOr(
        observation.binding_owner, binding.binding_owner, binding.owner, outer.binding_owner, null,
      ),
      authority_level: binding.authority_level ?? null,
      authorization_ref: PebKeychainsAdapter.authorizationRef(transaction, binding),
      authority_ref: pyOr(observation.authority_ref, binding.authority_ref, outer.authority_ref, null),
      grant_id: pyOr(observation.grant_id, binding.grant_id, outer.grant_id, null),
      binding_contract_version: binding.binding_contract_version ?? null,
      decision_id: binding.decision_id ?? null,
      proposition_id: binding.proposition_id ?? null,
      subject_id: binding.subject_id ?? null,
      work_item_id: binding.work_item_id ?? null,
      evidence_ids: binding.evidence_ids ?? null,
      replay_context: binding.replay_context ?? null,
      as_of: binding.as_of ?? null,
      disposition: binding.disposition ?? null,
      evidence_fresh: binding.evidence_fresh ?? null,
      evaluation_fingerprint: binding.evaluation_fingerprint ?? null,
      lineage_fingerprint: binding.lineage_fingerprint ?? null,
      observation_window: Object.keys(observation).length ? { ...observation } : null,
      contract_id: contract.id ?? null,
      contract_version: contract.version ?? null,
      evaluator_id: evaluator.id ?? null,
      evaluator_version: evaluator.version ?? null,
      law_id: PebKeychainsAdapter.lawId(binding),
      doctrine_ids: binding.doctrine_ids ?? null,
      law_version: binding.law_version ?? null,
      bridge_id: pyOr(binding.bridge_id, "peb-keychains-outbox"),
      bridge_version: pyOr(binding.bridge_version, "1"),
      activation_ref: pyOr(observation.activation_ref, binding.activation_ref, outer.activation_ref, null),
      activated_at: pyOr(observation.activated_at, binding.activated_at, outer.activated_at, null),
      rollback_ref: pyOr(observation.rollback_ref, binding.rollback_ref, outer.rollback_ref, null),
      rollback_of: pyOr(observation.rollback_of, binding.rollback_of, outer.rollback_of, null),
      rollback_status: pyOr(observation.rollback_status, binding.rollback_status, outer.rollback_status, null),
      rollback_evidence_ids: pyOr(
        observation.rollback_evidence_ids, binding.rollback_evidence_ids, outer.rollback_evidence_ids, null,
      ),
      read_set_manifest: pyOr(binding.read_set_manifest, outer.read_set_manifest, null),
    });
    PebKeychainsAdapter.addDoctrineProvenance(readSet, snapshot);
    return readSet;
  }

  static payload(transaction: any, binding: Record<string, any> | null, outcome: string): Record<string, any> {
    const payload: Record<string, any> = {
      transaction_id: String(transaction.id),
      idempotency_key: transaction.idempotencyKey,
      kernel_event_id: transaction.kernelEventId ? String(transaction.kernelEventId) : null,
      kernel_event_type: transaction.kernelEventType ?? null,
    };
    const snapshot = PebKeychainsAdapter.doctrineSnapshot(transaction, binding);
    if (binding) {
      const observation = PebKeychainsAdapter.observation(binding);
      Object.assign(payload, {
        decision_class: binding.decision_class ?? null,
        decision_id: binding.decision_id ?? null,
        disposition: binding.disposition ?? null,
        authority_level: binding.authority_level ?? null,
        binding_owner: pyOr(observation.binding_owner, binding.binding_owner, null),
        authorization_ref: PebKeychainsAdapter.authorizationRef(transaction, binding),
        authority_ref: pyOr(observation.authority_ref, binding.authority_ref, null),
        grant_id: pyOr(observation.grant_id, binding.grant_id, null),
        activation_ref: pyOr(observation.activation_ref, binding.activation_ref, null),
        activated_at: pyOr(observation.activated_at, binding.activated_at, null),
        proposition_id: binding.proposition_id ?? null,
        subject_id: binding.subject_id ?? null,
        work_item_id: binding.work_item_id ?? null,
        evidence_ids: binding.evidence_ids ?? null,
        replay_context: binding.replay_context ?? null,
        as_of: binding.as_of ?? null,
        rollback_ref: pyOr(observation.rollback_ref, binding.rollback_ref, null),
        rollback_of: pyOr(observation.rollback_of, binding.rollback_of, null),
        rollback_status: pyOr(observation.rollback_status, binding.rollback_status, null),
        rollback_evidence_ids: pyOr(
          observation.rollback_evidence_ids, binding.rollback_evidence_ids, null,
        ),
        observation_window: Object.keys(observation).length ? { ...observation } : null,
        evaluation_fingerprint: binding.evaluation_fingerprint ?? null,
        lineage_fingerprint: binding.lineage_fingerprint ?? null,
        outcome,
      });
    }
    PebKeychainsAdapter.addDoctrineProvenance(payload, snapshot);
    return payload;
  }
}
