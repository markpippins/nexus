import React, { useState } from 'react';
import {
  ShieldAlert,
  Clock,
  RefreshCw,
  Plus,
  Edit2,
  Trash2,
  CheckCircle2,
  XCircle,
  Play,
  Calendar,
  Settings,
  Folder,
  FileText,
  ChevronDown,
  ChevronUp,
  ListChecks,
  AlertCircle,
  X
} from 'lucide-react';
import { showToast } from '../components/Toast';
import { FailureRecoveryConfig, AgentScheduleEntry, SystemRole, AIModel, TaskDefinition, PromptTemplate, isModelDeprecated, isModelChat } from '../types';
import { validateScheduleExpression } from '../utils/scheduleValidation';

interface CircuitSchedulerTabProps {
  failureConfig: FailureRecoveryConfig;
  onSaveFailureConfig: (config: FailureRecoveryConfig) => Promise<void>;
  schedules: AgentScheduleEntry[];
  roles: SystemRole[];
  models: AIModel[];
  tasks: TaskDefinition[];
  prompts: PromptTemplate[];
  onSaveSchedule: (sched: Partial<AgentScheduleEntry>) => Promise<void>;
  onToggleSchedule: (id: string, enabled: boolean) => Promise<void>;
  onDeleteSchedule: (id: string) => Promise<void>;
}

// Acceptance-checklist tracking is a page-session aid for operators (not
// persisted server-side). Keep it in a module-level cache so it survives
// tab switches within the session.
const checkedCriteriaCache: Record<string, boolean> = {};

export const CircuitSchedulerTab: React.FC<CircuitSchedulerTabProps> = ({
  failureConfig,
  onSaveFailureConfig,
  schedules,
  roles,
  models,
  tasks,
  prompts,
  onSaveSchedule,
  onToggleSchedule,
  onDeleteSchedule
}) => {
  // Circuit Breaker form state
  const [maxRetries, setMaxRetries] = useState<number>(failureConfig.max_retries_per_model);
  const [retryDelay, setRetryDelay] = useState<number>(failureConfig.retry_delay_seconds);
  const [maxFallbacks, setMaxFallbacks] = useState<number>(failureConfig.max_fallbacks);
  const [pushBack, setPushBack] = useState<boolean>(failureConfig.push_back_to_pending);
  const [circuitRetryAfter, setCircuitRetryAfter] = useState<number>(failureConfig.circuit_breaker_retry_after);
  const [isSavingCircuit, setIsSavingCircuit] = useState<boolean>(false);
  const [circuitSavedSuccess, setCircuitSavedSuccess] = useState<boolean>(false);

  // Scheduler modal state
  const [schedModalOpen, setSchedModalOpen] = useState<boolean>(false);
  const [editingSched, setEditingSched] = useState<AgentScheduleEntry | null>(null);
  const [schedRole, setSchedRole] = useState<string>(roles[0]?.name || 'operator');
  // Only verified, active chat models are selectable for scheduled runs —
  // an unverified, deprecated, or non-chat model would fail at dispatch.
  const selectableModels = models.filter(m => m.verified).filter(m => !isModelDeprecated(m) && isModelChat(m));
  const [schedModelId, setSchedModelId] = useState<string>(selectableModels[0]?.id || '');
  const [schedType, setSchedType] = useState<'cron' | 'interval' | 'manual'>('cron');
  const [schedValue, setSchedValue] = useState<string>('0 */2 * * *');
  const [schedProjectDir, setSchedProjectDir] = useState<string>('/nexus/tackle');
  const [schedTaskSlug, setSchedTaskSlug] = useState<string>('');

  // Task details panel (expandable per row) + per-row acceptance checklist
  const [expandedRows, setExpandedRows] = useState<Record<string, boolean>>({});
  const [checkedCriteria, setCheckedCriteria] = useState<Record<string, boolean>>(checkedCriteriaCache);

  const toggleRowExpanded = (id: string) =>
    setExpandedRows(prev => ({ ...prev, [id]: !prev[id] }));

  const toggleCriteria = (key: string) =>
    setCheckedCriteria(prev => {
      const next = !prev[key];
      checkedCriteriaCache[key] = next; // session cache write-through (idempotent under StrictMode double-invoke)
      return { ...prev, [key]: next };
    });

  // Live schedule-expression validation (cron / interval / manual). Pass the
  // editing schedule's last_run_at so interval previews resolve the actual
  // next fire time (last_run_at + interval); new entries show the runner-poll
  // behavior instead.
  const schedValidation = validateScheduleExpression(schedType, schedValue, {
    lastRunAt: editingSched?.last_run_at ?? null
  });
  // When editing a DISABLED schedule the runner will not fire it, so qualify
  // the preview rather than implying a concrete fire time.
  const schedNextRunLabel =
    schedValidation.ok && editingSched && !editingSched.enabled
      ? 'Next fire: disabled — no automatic fire while this schedule is off'
      : schedValidation.nextRunLabel;

  const handleCircuitSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setIsSavingCircuit(true);
    try {
      await onSaveFailureConfig({
        max_retries_per_model: maxRetries,
        retry_delay_seconds: retryDelay,
        max_fallbacks: maxFallbacks,
        push_back_to_pending: pushBack,
        circuit_breaker_retry_after: circuitRetryAfter
      });
      setCircuitSavedSuccess(true);
      setTimeout(() => setCircuitSavedSuccess(false), 3000);
    } catch (e) {
      showToast('Error updating circuit breaker configuration');
    } finally {
      setIsSavingCircuit(false);
    }
  };

  const openCreateSched = () => {
    setEditingSched(null);
    setSchedRole(roles[0]?.name || 'operator');
    setSchedModelId(selectableModels[0]?.id || '');
    setSchedType('cron');
    setSchedValue('0 */2 * * *');
    setSchedProjectDir('/nexus/tackle');
    setSchedTaskSlug('');
    setSchedModalOpen(true);
  };

  const openEditSched = (s: AgentScheduleEntry) => {
    setEditingSched(s);
    setSchedRole(s.role);
    // Keep the schedule's existing model if set (even when unverified it is
    // shown as a flagged option); otherwise default to the first verified one.
    setSchedModelId(s.model_id || selectableModels[0]?.id || '');
    setSchedType(s.schedule_type);
    setSchedValue(String(s.schedule_value ?? ''));
    setSchedProjectDir(s.project_dir || '/nexus/tackle');
    setSchedTaskSlug(s.task_slug || '');
    setSchedModalOpen(true);
  };

  const closeSchedModal = () => {
    setSchedModalOpen(false);
    setEditingSched(null);
  };

  const handleSaveSchedSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!schedValidation.ok) return; // live validation blocks invalid expressions
    try {
      await onSaveSchedule({
        id: editingSched?.id,
        role: schedRole,
        model_id: schedModelId,
        schedule_type: schedType,
        schedule_value: schedValue,
        project_dir: schedProjectDir,
        task_slug: schedTaskSlug || null,
        enabled: editingSched ? editingSched.enabled : true
      });
      closeSchedModal();
    } catch (err) {
      showToast(`Error saving schedule: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleToggleSched = async (s: AgentScheduleEntry) => {
    try {
      await onToggleSchedule(s.id, !s.enabled);
    } catch (err) {
      showToast(`Error toggling schedule: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleDeleteSched = async (id: string) => {
    try {
      await onDeleteSchedule(id);
    } catch (err) {
      showToast(`Error deleting schedule: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  // ── Task attachment helpers ────────────────────────────────────────
  // The role's default system prompt is the latest `opencode-persona`
  // template; a task attached to a scheduled job has its own bound
  // template APPENDED to that base at run time.
  const roleTasks = tasks.filter(t => t.role === schedRole && t.active);
  const defaultPersona = prompts
    .filter(p => p.role === schedRole && p.slug === 'opencode-persona')
    .sort((a, b) => b.version - a.version)[0];
  const selectedTask = tasks.find(t => t.task_slug === schedTaskSlug);
  // Resolve a task's bound template the same way the server does — the
  // LATEST version of its (role, slug) — so previews match the assembled
  // payload on /scheduler/due.
  const resolveLatestPrompt = (promptId: string): PromptTemplate | undefined => {
    const bound = prompts.find(p => p.id === promptId);
    if (!bound) return undefined;
    return prompts
      .filter(p => p.role === bound.role && p.slug === bound.slug)
      .sort((a, b) => b.version - a.version)[0];
  };
  const selectedTaskPrompt = selectedTask
    ? resolveLatestPrompt(selectedTask.prompt_id)
    : undefined;

  // Per-row task lookup — task slugs are unique per role, so match on both.
  const resolveRowTask = (s: AgentScheduleEntry) =>
    s.task_slug ? tasks.find(t => t.role === s.role && t.task_slug === s.task_slug) : undefined;
  const previewBase = defaultPersona?.body_md || null;
  const previewAppend = selectedTaskPrompt?.body_md || null;

  return (
    <div className="space-y-8">
      {/* 1. CIRCUIT BREAKER CONFIGURATION SECTION */}
      <div className="bg-[var(--bg-secondary)] border border-[var(--border-color)] rounded-xl p-6 space-y-4 shadow-sm">
        <div className="flex flex-col md:flex-row items-start md:items-center justify-between pb-3 border-b border-[var(--border-subtle)] gap-2">
          <div>
            <div className="flex items-center gap-2">
              <ShieldAlert className="w-5 h-5 text-amber-400" />
              <h2 className="text-base font-bold text-[var(--text-primary)]">
                Circuit Breaker & Failure Recovery Subsystem (`/config/failure-recovery`)
              </h2>
            </div>
            <p className="text-sm text-[var(--text-secondary)] mt-1">
              Configures threshold triggers for model failovers, retries, and pushback queue routing.
            </p>
          </div>

          {circuitSavedSuccess && (
            <span className="text-sm font-mono font-bold text-emerald-400 flex items-center gap-1 bg-emerald-950/40 px-3 py-1 rounded border border-emerald-800/40">
              <CheckCircle2 className="w-3.5 h-3.5" />
              <span>Saved Circuit Config</span>
            </span>
          )}
        </div>

        <form onSubmit={handleCircuitSubmit} className="space-y-4 text-sm">
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
            {/* Max Retries */}
            <div className="p-3 rounded-lg bg-[var(--bg-card)] border border-[var(--border-subtle)] space-y-1">
              <label className="block text-[var(--text-primary)] font-bold">
                Max Retries Per Model
              </label>
              <p className="text-[10px] text-[var(--text-muted)]">
                Attempts before flagging endpoint degraded
              </p>
              <input
                type="number"
                min={1}
                max={10}
                value={maxRetries}
                onChange={e => setMaxRetries(parseInt(e.target.value) || 1)}
                className="w-full bg-[var(--bg-tertiary)] border border-[var(--border-color)] rounded px-3 py-1.5 font-mono text-[var(--text-primary)] focus:outline-none focus:border-[var(--accent-color)]"
              />
            </div>

            {/* Retry Delay */}
            <div className="p-3 rounded-lg bg-[var(--bg-card)] border border-[var(--border-subtle)] space-y-1">
              <label className="block text-[var(--text-primary)] font-bold">
                Retry Delay (Seconds)
              </label>
              <p className="text-[10px] text-[var(--text-muted)]">
                Backoff pause before retrying
              </p>
              <input
                type="number"
                min={1}
                max={60}
                value={retryDelay}
                onChange={e => setRetryDelay(parseInt(e.target.value) || 1)}
                className="w-full bg-[var(--bg-tertiary)] border border-[var(--border-color)] rounded px-3 py-1.5 font-mono text-[var(--text-primary)] focus:outline-none focus:border-[var(--accent-color)]"
              />
            </div>

            {/* Max Fallbacks */}
            <div className="p-3 rounded-lg bg-[var(--bg-card)] border border-[var(--border-subtle)] space-y-1">
              <label className="block text-[var(--text-primary)] font-bold">
                Max Fallbacks
              </label>
              <p className="text-[10px] text-[var(--text-muted)]">
                Secondary models to cascade through
              </p>
              <input
                type="number"
                min={1}
                max={5}
                value={maxFallbacks}
                onChange={e => setMaxFallbacks(parseInt(e.target.value) || 1)}
                className="w-full bg-[var(--bg-tertiary)] border border-[var(--border-color)] rounded px-3 py-1.5 font-mono text-[var(--text-primary)] focus:outline-none focus:border-[var(--accent-color)]"
              />
            </div>

            {/* Circuit Retry After */}
            <div className="p-3 rounded-lg bg-[var(--bg-card)] border border-[var(--border-subtle)] space-y-1">
              <label className="block text-[var(--text-primary)] font-bold">
                Circuit Breaker Retry After (s)
              </label>
              <p className="text-[10px] text-[var(--text-muted)]">
                Cooldown window before probing primary endpoint
              </p>
              <input
                type="number"
                min={10}
                max={600}
                value={circuitRetryAfter}
                onChange={e => setCircuitRetryAfter(parseInt(e.target.value) || 30)}
                className="w-full bg-[var(--bg-tertiary)] border border-[var(--border-color)] rounded px-3 py-1.5 font-mono text-[var(--text-primary)] focus:outline-none focus:border-[var(--accent-color)]"
              />
            </div>

            {/* Push Back To Pending Toggle */}
            <div className="p-3 rounded-lg bg-[var(--bg-card)] border border-[var(--border-subtle)] flex items-center justify-between col-span-1 sm:col-span-2">
              <div>
                <label className="block text-[var(--text-primary)] font-bold">
                  Push Back To Pending Queue
                </label>
                <p className="text-[10px] text-[var(--text-muted)]">
                  Re-queue turn execution when all fallbacks fail
                </p>
              </div>
              <input
                type="checkbox"
                checked={pushBack}
                onChange={e => setPushBack(e.target.checked)}
                className="h-5 w-5 rounded bg-[var(--bg-tertiary)] text-[var(--accent-color)] cursor-pointer"
              />
            </div>
          </div>

          <div className="flex justify-end pt-2">
            <button
              type="submit"
              disabled={isSavingCircuit}
              className="px-5 py-2 rounded-lg font-bold text-sm bg-[var(--accent-color)] text-slate-950 hover:bg-[var(--accent-hover)] transition cursor-pointer"
            >
              {isSavingCircuit ? 'Updating...' : 'Save Failure Recovery Config'}
            </button>
          </div>
        </form>
      </div>

      {/* 2. AGENT SCHEDULER SECTION */}
      <div className="bg-[var(--bg-secondary)] border border-[var(--border-color)] rounded-xl p-6 space-y-4 shadow-sm">
        <div className="flex flex-col md:flex-row items-start md:items-center justify-between pb-3 border-b border-[var(--border-subtle)] gap-2">
          <div>
            <div className="flex items-center gap-2">
              <Clock className="w-5 h-5 text-cyan-400" />
              <h2 className="text-base font-bold text-[var(--text-primary)]">
                Agent Scheduler Registry (`/scheduler`)
              </h2>
            </div>
            <p className="text-sm text-[var(--text-secondary)] mt-1">
              Automated cron / interval agent tasks for continuous inspection and orchestration.
            </p>
          </div>

          <button
            onClick={openCreateSched}
            className="px-4 py-2 rounded-lg text-sm font-bold bg-[var(--accent-color)] text-slate-950 hover:bg-[var(--accent-hover)] transition flex items-center gap-1.5 cursor-pointer"
          >
            <Plus className="w-4 h-4" />
            <span>Create Agent Schedule</span>
          </button>
        </div>

        {/* Schedules Table */}
        <div className="divide-y divide-[var(--border-subtle)] border border-[var(--border-subtle)] rounded-lg overflow-hidden">
          {schedules.map(s => {
            const rowTask = resolveRowTask(s);
            const rowPrompt = rowTask ? resolveLatestPrompt(rowTask.prompt_id) : undefined;
            const rowModel = s.model_id ? models.find(m => m.id === s.model_id) : undefined;
            const rowModelDeprecated = isModelDeprecated(rowModel);
            const expanded = !!expandedRows[s.id];
            const checkedCount = rowTask
              ? rowTask.acceptance_criteria.filter((_, i) => !!checkedCriteria[`${s.id}:${i}`]).length
              : 0;
            return (
              <div
                key={s.id}
                className={`p-4 transition ${
                  s.enabled ? 'bg-[var(--bg-card)]' : 'bg-[var(--bg-secondary)] opacity-60'
                }`}
              >
                <div className="flex flex-col md:flex-row items-start md:items-center justify-between gap-4">
                  <div className="space-y-1">
                    <div className="flex items-center gap-2">
                      <span className="font-mono font-bold text-sm text-[var(--text-primary)]">
                        Role: {s.role}
                      </span>
                      <span className="text-[10px] font-mono px-2 py-0.5 rounded bg-[var(--badge-bg)] text-[var(--accent-color)] font-bold uppercase">
                        {s.schedule_type}: {s.schedule_value}
                      </span>
                      <button
                        onClick={() => handleToggleSched(s)}
                        className={`text-[10px] font-mono px-2 py-0.5 rounded font-bold cursor-pointer transition ${
                          s.enabled
                            ? 'bg-emerald-950/40 text-emerald-400 border border-emerald-800/40'
                            : 'bg-slate-800 text-slate-400'
                        }`}
                      >
                        {s.enabled ? 'ENABLED' : 'DISABLED'}
                      </button>
                    </div>

                    <div className="text-sm font-mono text-[var(--text-secondary)] flex items-center gap-3 flex-wrap">
                      <span className="flex items-center gap-1">
                        <Folder className="w-3 h-3 text-[var(--text-muted)]" />
                        {s.project_dir || '/nexus/tackle'}
                      </span>
                      <span>•</span>
                      <span className="inline-flex items-center gap-1.5">
                        <span>Model: {rowModel?.name || s.model_id || 'Default'}</span>
                        {rowModelDeprecated && (
                          <span
                            title={rowModel?.deprecated_reason ? `Deprecated: ${rowModel.deprecated_reason}` : 'Referenced model is deprecated'}
                            className="text-[10px] font-mono px-1.5 py-0.5 rounded font-bold uppercase border bg-rose-950/50 text-rose-300 border-rose-800/50"
                          >
                            DEPRECATED
                          </span>
                        )}
                      </span>
                      <span>•</span>
                      <span>ID: {s.id}</span>
                      {s.task_slug && (
                        <>
                          <span>•</span>
                          <span className="flex items-center gap-1 text-emerald-400">
                            <FileText className="w-3 h-3" />
                            Task: {s.task_slug}
                          </span>
                        </>
                      )}
                    </div>

                    {s.last_run_at && (
                      <div className="text-[10px] font-mono text-[var(--text-muted)]">
                        Last run: {new Date(s.last_run_at).toLocaleString()}
                      </div>
                    )}
                  </div>

                  <div className="flex items-center gap-2">
                    {s.task_slug && (
                      <button
                        onClick={() => toggleRowExpanded(s.id)}
                        className="flex items-center gap-1 px-2 py-1.5 rounded text-[10px] font-mono font-bold text-[var(--text-secondary)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)] border border-[var(--border-subtle)] transition cursor-pointer"
                        title={expanded ? 'Hide task details' : 'Show task details & acceptance criteria'}
                      >
                        {expanded ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
                        <span>Details</span>
                      </button>
                    )}
                    <button
                      onClick={() => openEditSched(s)}
                      className="p-1.5 text-[var(--text-secondary)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)] rounded transition cursor-pointer"
                      title="Edit Schedule"
                    >
                      <Edit2 className="w-4 h-4" />
                    </button>
                    <button
                      onClick={() => handleDeleteSched(s.id)}
                      className="p-1.5 text-rose-400 hover:text-rose-300 hover:bg-rose-950/30 rounded cursor-pointer transition"
                      title="Delete Schedule"
                    >
                      <Trash2 className="w-4 h-4" />
                    </button>
                  </div>
                </div>

                {expanded && (
                  <div className="mt-4 pt-4 border-t border-[var(--border-subtle)] space-y-3">
                    {rowTask ? (
                      <>
                        <div className="flex items-center gap-2 flex-wrap">
                          <ListChecks className="w-4 h-4 text-emerald-400 shrink-0" />
                          <span className="text-sm font-mono font-bold text-[var(--text-primary)]">
                            Task: {rowTask.task_slug}
                          </span>
                          <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-[var(--badge-bg)] text-[var(--text-secondary)]">
                            role: {rowTask.role}
                          </span>
                          {rowPrompt && (
                            <span className="text-[10px] font-mono text-[var(--text-muted)]">
                              Bound prompt: {rowPrompt.title} ({rowPrompt.role}/{rowPrompt.slug} v{rowPrompt.version})
                            </span>
                          )}
                          <span
                            className={`text-[10px] font-mono px-1.5 py-0.5 rounded font-bold ${
                              rowTask.active
                                ? 'bg-emerald-950/40 text-emerald-400 border border-emerald-800/40'
                                : 'bg-slate-800 text-slate-400'
                            }`}
                          >
                            {rowTask.active ? 'ACTIVE' : 'INACTIVE'}
                          </span>
                        </div>

                        {rowTask.scope && (
                          <div className="bg-[var(--bg-tertiary)] border border-[var(--border-subtle)] rounded-lg p-3">
                            <div className="text-[10px] font-mono uppercase tracking-wider text-[var(--text-muted)] mb-1">
                              Scope — what this run will do
                            </div>
                            <p className="text-sm text-[var(--text-secondary)] leading-relaxed whitespace-pre-wrap">
                              {rowTask.scope}
                            </p>
                          </div>
                        )}

                        <div className="bg-[var(--bg-tertiary)] border border-[var(--border-subtle)] rounded-lg p-3 space-y-1.5">
                          <div className="flex items-center justify-between">
                            <div className="text-[10px] font-mono uppercase tracking-wider text-[var(--text-muted)]">
                              Acceptance Criteria
                            </div>
                            <div className="text-[10px] font-mono font-bold text-[var(--accent-color)]">
                              {checkedCount}/{rowTask.acceptance_criteria.length} verified
                            </div>
                          </div>
                          {rowTask.acceptance_criteria.length === 0 ? (
                            <p className="text-[10px] text-[var(--text-muted)] italic">
                              No acceptance criteria defined for this task.
                            </p>
                          ) : (
                            rowTask.acceptance_criteria.map((c, i) => {
                              const key = `${s.id}:${i}`;
                              const checked = !!checkedCriteria[key];
                              return (
                                <label key={key} className="flex items-start gap-2.5 cursor-pointer select-none group">
                                  <input
                                    type="checkbox"
                                    checked={checked}
                                    onChange={() => toggleCriteria(key)}
                                    className="mt-0.5 h-4 w-4 rounded cursor-pointer accent-[var(--accent-color)]"
                                  />
                                  <span
                                    className={`text-sm font-mono leading-relaxed transition ${
                                      checked ? 'text-[var(--text-muted)] line-through' : 'text-[var(--text-primary)]'
                                    }`}
                                  >
                                    {c}
                                  </span>
                                </label>
                              );
                            })
                          )}
                        </div>
                      </>
                    ) : (
                      <div className="bg-amber-950/30 border border-amber-800/40 rounded-lg p-3 text-sm text-amber-300">
                        Task “{s.task_slug}” is referenced but no longer exists in the registry (it may have been
                        deleted). Runs for this schedule fall back to the role's default persona.
                      </div>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </div>

      {/* SCHEDULER MODAL */}
      {schedModalOpen && (
        <div className="fixed inset-0 z-50 bg-slate-950/80 backdrop-blur-sm flex items-center justify-center p-4">
          <div className="bg-[var(--bg-secondary)] border border-[var(--border-color)] rounded-xl max-w-5xl w-full p-6 space-y-4 shadow-2xl max-h-[90vh] overflow-y-auto">
            <div className="flex items-center justify-between pb-3 border-b border-[var(--border-subtle)]">
              <h3 className="text-sm font-bold text-[var(--text-primary)]">
                {editingSched ? 'Edit Agent Schedule' : 'New Agent Schedule Entry'}
              </h3>
              <button onClick={closeSchedModal} className="text-[var(--text-muted)] cursor-pointer">
                <X className="w-4 h-4" />
              </button>
            </div>

            <form onSubmit={handleSaveSchedSubmit} className="space-y-3 text-sm">
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              <div>
                <label className="block text-[var(--text-secondary)] mb-1 font-semibold">Target Agent Role *</label>
                <select
                  value={schedRole}
                  onChange={e => setSchedRole(e.target.value)}
                  className="w-full bg-[var(--bg-tertiary)] border border-[var(--border-color)] rounded-lg px-3 py-2 font-mono text-[var(--text-primary)]"
                >
                  {roles.map(r => (
                    <option key={r.id} value={r.name}>
                      {r.name}
                    </option>
                  ))}
                </select>
              </div>

              <div>
                <label className="block text-[var(--text-secondary)] mb-1 font-semibold">Target Model</label>
                <select
                  value={schedModelId}
                  onChange={e => setSchedModelId(e.target.value)}
                  className="w-full bg-[var(--bg-tertiary)] border border-[var(--border-color)] rounded-lg px-3 py-2 font-mono text-[var(--text-primary)]"
                >
                  {(() => {
                    const currentSchedModel = models.find(m => m.id === schedModelId);
                    const deprecatedCurrent = isModelDeprecated(currentSchedModel);
                    const unverifiedCurrent = !!currentSchedModel && !currentSchedModel.verified;
                    const nonChatCurrent = !!currentSchedModel && !isModelChat(currentSchedModel);
                    const flaggedCurrent =
                      !!currentSchedModel && !selectableModels.some(m => m.id === currentSchedModel.id);
                    const missingCurrent =
                      !!schedModelId && !currentSchedModel && !selectableModels.some(m => m.id === schedModelId);
                    const currentFlags = [
                      deprecatedCurrent ? 'DEPRECATED' : null,
                      unverifiedCurrent ? 'UNVERIFIED' : null,
                      nonChatCurrent ? (currentSchedModel?.model_type || 'NON-CHAT').toUpperCase() : null
                    ].filter(Boolean).join(', ');
                    return (
                      <>
                        {selectableModels.length === 0 && !flaggedCurrent && !missingCurrent && (
                          <option value="">(No verified active chat models — verify a model first)</option>
                        )}
                        {flaggedCurrent && currentSchedModel && (
                          <option value={currentSchedModel.id}>
                            {currentSchedModel.name} ({currentSchedModel.model_identifier}) — {currentFlags}
                          </option>
                        )}
                        {missingCurrent && (
                          <option value={schedModelId}>{schedModelId} — MISSING (deleted)</option>
                        )}
                        {selectableModels.map(m => (
                          <option key={m.id} value={m.id}>
                            {m.name} ({m.model_identifier})
                          </option>
                        ))}
                      </>
                    );
                  })()}
                </select>
                {isModelDeprecated(models.find(m => m.id === schedModelId)) && (
                  <p className="text-[10px] text-rose-400 mt-1 font-mono">
                    ⚠ Referenced model is deprecated — pick an active verified chat model to avoid dispatch failures.
                  </p>
                )}
              </div>

              <div>
                <label className="block text-[var(--text-secondary)] mb-1 font-semibold">Schedule Type</label>
                <select
                  value={schedType}
                  onChange={e => setSchedType(e.target.value as any)}
                  className="w-full bg-[var(--bg-tertiary)] border border-[var(--border-color)] rounded-lg px-3 py-2 font-mono text-[var(--text-primary)]"
                >
                  <option value="cron">cron (Standard 5-part cron string)</option>
                  <option value="interval">interval (e.g. 15m, 1h, 30s)</option>
                  <option value="manual">manual (On Demand Only)</option>
                </select>
              </div>

              <div>
                <label className="block text-[var(--text-secondary)] mb-1 font-semibold">
                  {schedType === 'cron'
                    ? 'Cron Expression *'
                    : schedType === 'interval'
                      ? 'Interval (seconds or duration) *'
                      : 'Expression (ignored for manual)'}
                </label>
                <input
                  id="schedExpr"
                  type="text"
                  required={schedType !== 'manual'}
                  value={schedValue}
                  onChange={e => setSchedValue(e.target.value)}
                  aria-invalid={!schedValidation.ok}
                  aria-describedby="schedExprMsg"
                  placeholder={schedType === 'cron' ? '0 */2 * * *  (minute hour dom month dow)' : schedType === 'interval' ? '15m, 1h, 90, 30s' : 'on demand — no expression needed'}
                  className={`w-full bg-[var(--bg-tertiary)] border rounded-lg px-3 py-2 font-mono text-[var(--text-primary)] focus:outline-none ${
                    schedValidation.ok
                      ? 'border-[var(--border-color)] focus:border-emerald-500'
                      : 'border-rose-500/70 focus:border-rose-500'
                  }`}
                />
                <p
                  id="schedExprMsg"
                  className={`mt-1.5 flex items-start gap-1.5 text-[10px] font-mono leading-relaxed ${
                    schedValidation.ok
                      ? schedType === 'manual'
                        ? 'text-[var(--text-muted)]'
                        : 'text-emerald-400'
                      : 'text-rose-400'
                  }`}
                >
                  {schedValidation.ok ? (
                    <CheckCircle2 className="w-3 h-3 shrink-0 mt-px" />
                  ) : (
                    <AlertCircle className="w-3 h-3 shrink-0 mt-px" />
                  )}
                  <span>{schedValidation.message}</span>
                </p>
                {schedNextRunLabel && (
                  <p
                    className="mt-1 flex items-start gap-1.5 text-[10px] font-mono text-[var(--text-muted)]"
                    title={
                      schedValidation.ok && schedValidation.nextRunAt
                        ? `resolved: ${schedValidation.nextRunAt.toISOString()}`
                        : undefined
                    }
                  >
                    <Calendar className="w-3 h-3 shrink-0 mt-px" />
                    <span>{schedNextRunLabel}</span>
                  </p>
                )}
              </div>

              <div>
                <label className="block text-[var(--text-secondary)] mb-1 font-semibold">Project Directory</label>
                <input
                  type="text"
                  value={schedProjectDir}
                  onChange={e => setSchedProjectDir(e.target.value)}
                  className="w-full bg-[var(--bg-tertiary)] border border-[var(--border-color)] rounded-lg px-3 py-2 font-mono text-[var(--text-primary)]"
                />
              </div>

              <div>
                <label className="block text-[var(--text-secondary)] mb-1 font-semibold">
                  Attached Task (optional)
                </label>
                <select
                  value={schedTaskSlug}
                  onChange={e => setSchedTaskSlug(e.target.value)}
                  className="w-full bg-[var(--bg-tertiary)] border border-[var(--border-color)] rounded-lg px-3 py-2 font-mono text-[var(--text-primary)]"
                >
                  <option value="">None — default {schedRole} persona</option>
                  {roleTasks.map(t => (
                    <option key={t.id} value={t.task_slug}>
                      {t.task_slug}
                    </option>
                  ))}
                  {!roleTasks.some(t => t.task_slug === schedTaskSlug) && schedTaskSlug && (
                    <option value={schedTaskSlug}>{schedTaskSlug}</option>
                  )}
                </select>
                <p className="text-[10px] text-[var(--text-muted)] mt-1">
                  When set, the task's bound prompt is appended to the role's default persona (`opencode-persona`)
                  for this schedule's runs.
                </p>
              </div>
              </div>

              {/* Prompt Assembly Preview */}
              {previewBase && (
                <div className="space-y-2">
                  <div className="text-[10px] font-mono uppercase text-[var(--text-muted)] flex items-center gap-1">
                    <FileText className="w-3 h-3" />
                    <span>Prompt Assembly Preview</span>
                  </div>
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
                    <div className="bg-[var(--bg-tertiary)] border border-[var(--border-subtle)] rounded-lg p-2.5">
                      <div className="text-[10px] font-mono text-emerald-400 mb-1">
                        1 · Default persona — {defaultPersona?.title} ({schedRole}/opencode-persona v{defaultPersona?.version})
                      </div>
                      <pre className="whitespace-pre-wrap font-mono text-[10px] text-[var(--text-primary)] leading-relaxed max-h-40 overflow-y-auto">
                        {previewBase.slice(0, 500)}
                        {previewBase.length > 500 ? '…' : ''}
                      </pre>
                    </div>
                    <div className="bg-[var(--bg-tertiary)] border border-[var(--border-subtle)] rounded-lg p-2.5">
                      <div className="text-[10px] font-mono text-emerald-400 mb-1">
                        2 · Appended task prompt — {selectedTaskPrompt ? selectedTaskPrompt.title : 'none'}
                      </div>
                      <pre className="whitespace-pre-wrap font-mono text-[10px] text-[var(--text-primary)] leading-relaxed max-h-40 overflow-y-auto">
                        {previewAppend
                          ? previewAppend.slice(0, 500) + (previewAppend.length > 500 ? '…' : '')
                          : '(No task attached — runs use the default persona only.)'}
                      </pre>
                    </div>
                  </div>
                </div>
              )}

              <div className="flex justify-end gap-2 pt-2">
                <button
                  type="button"
                  onClick={closeSchedModal}
                  className="px-3 py-1.5 rounded-lg text-[var(--text-secondary)] cursor-pointer"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={!schedValidation.ok}
                  className={`px-4 py-1.5 rounded-lg font-bold transition ${
                    schedValidation.ok
                      ? 'bg-[var(--accent-color)] text-slate-950 cursor-pointer hover:bg-[var(--accent-hover)]'
                      : 'bg-slate-700 text-slate-400 cursor-not-allowed'
                  }`}
                >
                  {editingSched ? 'Update Schedule' : 'Create Schedule'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
};
