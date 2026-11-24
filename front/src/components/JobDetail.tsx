"use client";

import { useEffect, useState } from "react";
import {
  ApiError,
  applyJob,
  approveJob,
  evaluateJob,
  fetchJobAttempts,
  markJobApplied,
  reconcileJobAttempt,
  type ApplicationAttempt,
  type Job,
} from "@/lib/api";
import CompanyCard from "./CompanyCard";

interface JobDetailProps {
  job: Job;
  profileName: string;
  onEvaluated: (updatedJob?: Job) => void;
}

function isSafeHttpUrl(url: string): boolean {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

function nextActionHint(job: Job, latestAttempt: ApplicationAttempt | null): string {
  if (latestAttempt?.state === "unknown") {
    return "Action required: previous submission outcome is uncertain ('unknown'). Reconcile below before retrying.";
  }
  if (job.status === "applied") {
    if (job.application_provenance === "legacy_unverified") {
      return "Legacy applied record preserved; automatic resubmission is blocked.";
    }
    if (job.application_provenance === "manual_user_reported") {
      return "Recorded as manually applied by user.";
    }
    return "Application confirmed. History is preserved across re-evaluations.";
  }
  if (job.evaluation_status === "needs_profile") {
    return "Next action: upload and parse your CV in Edit Profile, then re-evaluate.";
  }
  if (job.evaluation_status === "failed") {
    return "Next action: check job description or LLM provider settings, then retry evaluation.";
  }
  if (job.evaluation_status === "pending") {
    return "Next action: run evaluation to check preferences and CV fit.";
  }
  if (latestAttempt?.state === "ready") {
    return "Approved for current inputs — click 'Apply approved' to execute once.";
  }
  if (job.status === "shortlisted") {
    return "Next action: review inputs and click 'Approve inputs' for assisted apply, or apply manually.";
  }
  if (job.status === "manual_required") {
    return "Next action: open the original listing to apply manually, then click 'Mark applied manually'.";
  }
  return "Next action: review rejection concerns or re-evaluate after updating preferences/CV.";
}

function formatSalary(job: Job): string | null {
  if (job.salary_min !== null || job.salary_max !== null) {
    const range =
      job.salary_min !== null && job.salary_max !== null
        ? `${job.salary_min.toLocaleString()}–${job.salary_max.toLocaleString()}`
        : (job.salary_min ?? job.salary_max)?.toLocaleString();
    const currency = job.salary_currency ? ` ${job.salary_currency}` : "";
    const period = job.salary_period ? `/${job.salary_period}` : "";
    return `${range}${currency}${period}`;
  }
  return job.salary_text || null;
}

export default function JobDetail({ job, profileName, onEvaluated }: JobDetailProps) {
  const [evaluating, setEvaluating] = useState(false);
  const [submittingAction, setSubmittingAction] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [attemptsRefresh, setAttemptsRefresh] = useState(0);
  const [attemptsState, setAttemptsState] = useState<{
    key: string;
    attempts: ApplicationAttempt[];
  }>({ key: "", attempts: [] });

  const attemptsKey = `${profileName}:${job.id}:${attemptsRefresh}`;

  useEffect(() => {
    let cancelled = false;
    fetchJobAttempts(job.id, profileName)
      .then((list) => {
        if (!cancelled) {
          setAttemptsState({ key: attemptsKey, attempts: list });
        }
      })
      .catch(() => {
        // Non-fatal; actions still surface explicit errors
      });
    return () => {
      cancelled = true;
    };
  }, [job.id, profileName, attemptsKey]);

  const attempts = attemptsState.key === attemptsKey ? attemptsState.attempts : [];
  const latestAttempt = attempts[0] ?? null;

  async function handleEvaluate(force = false) {
    setEvaluating(true);
    setActionError(null);
    setNotice(null);
    try {
      const res = await evaluateJob(job.id, profileName, force);
      setNotice(
        res.cached ? "Reused valid cached evaluation (inputs unchanged)." : "Evaluation updated."
      );
      onEvaluated(res.job);
    } catch (err) {
      setActionError(
        err instanceof ApiError
          ? err.message
          : err instanceof Error
            ? err.message
            : "Evaluation failed"
      );
      onEvaluated();
    } finally {
      setEvaluating(false);
    }
  }

  async function handleApprove() {
    setSubmittingAction("approve");
    setActionError(null);
    setNotice(null);
    try {
      const attempt = await approveJob(job.id, profileName, {});
      setNotice(`Attempt #${attempt.id} approved for current vacancy and CV inputs.`);
      setAttemptsRefresh((c) => c + 1);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Approval failed");
    } finally {
      setSubmittingAction(null);
    }
  }

  async function handleApply() {
    setSubmittingAction("apply");
    setActionError(null);
    setNotice(null);
    try {
      const res = await applyJob(job.id, profileName, latestAttempt?.id);
      setNotice(`Outcome: ${res.outcome}${res.attempt.diagnostic ? ` — ${res.attempt.diagnostic}` : ""}`);
      setAttemptsRefresh((c) => c + 1);
      onEvaluated(res.job);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Apply failed");
      setAttemptsRefresh((c) => c + 1);
      onEvaluated();
    } finally {
      setSubmittingAction(null);
    }
  }

  async function handleMarkApplied() {
    setSubmittingAction("manual");
    setActionError(null);
    setNotice(null);
    try {
      const res = await markJobApplied(job.id, profileName);
      setNotice("Recorded as manually applied.");
      setAttemptsRefresh((c) => c + 1);
      onEvaluated(res.job);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Failed to mark applied");
    } finally {
      setSubmittingAction(null);
    }
  }

  async function handleReconcile(resolution: "applied" | "not_applied") {
    setSubmittingAction("reconcile");
    setActionError(null);
    setNotice(null);
    try {
      const res = await reconcileJobAttempt(job.id, profileName, resolution);
      setNotice(
        resolution === "applied"
          ? "Uncertain attempt reconciled as applied."
          : "Uncertain attempt marked as not submitted; retries unblocked."
      );
      setAttemptsRefresh((c) => c + 1);
      onEvaluated(res.job);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Reconciliation failed");
    } finally {
      setSubmittingAction(null);
    }
  }

  const salaryLabel = formatSalary(job);
  const workModeLabel =
    job.remote === true ? "Remote" : job.remote === false ? "On-site" : "Remote: Unknown";
  const hasUnknown = latestAttempt?.state === "unknown";
  const isApprovedReady = latestAttempt?.state === "ready";

  return (
    <div
      className="mt-3 rounded-lg border p-4 space-y-3"
      style={{ background: "var(--bg-elevated)", borderColor: "var(--border)" }}
      onClick={(e) => e.stopPropagation()}
    >
      {/* Top actions & metadata */}
      <div className="flex items-start justify-between gap-3 flex-wrap">
        <div className="flex flex-wrap items-center gap-1.5 text-xs">
          <span
            className="px-2 py-0.5 rounded-full capitalize"
            style={{ background: "var(--bg-card)", color: "var(--text-secondary)" }}
          >
            Source: {job.source}
          </span>
          {job.location && (
            <span
              className="px-2 py-0.5 rounded-full"
              style={{ background: "var(--bg-card)", color: "var(--text-secondary)" }}
            >
              {job.location}
            </span>
          )}
          <span
            className="px-2 py-0.5 rounded-full"
            style={{ background: "var(--bg-card)", color: "var(--text-secondary)" }}
          >
            {workModeLabel}
          </span>
          {job.job_type && (
            <span
              className="px-2 py-0.5 rounded-full capitalize"
              style={{ background: "var(--bg-card)", color: "var(--text-secondary)" }}
            >
              {job.job_type}
            </span>
          )}
          {salaryLabel && (
            <span
              className="px-2 py-0.5 rounded-full"
              style={{ background: "var(--bg-card)", color: "var(--text-secondary)" }}
            >
              Salary: {salaryLabel}
            </span>
          )}
          <span
            className="px-2 py-0.5 rounded-full"
            style={{ background: "var(--bg-card)", color: "var(--text-muted)" }}
          >
            Eval: {job.evaluation_status}
          </span>
          {latestAttempt && (
            <span
              className="px-2 py-0.5 rounded-full"
              style={{ background: "var(--bg-card)", color: "var(--accent-light)" }}
            >
              Attempt: {latestAttempt.state}
              {latestAttempt.outcome ? ` (${latestAttempt.outcome})` : ""}
            </span>
          )}
        </div>

        <div className="flex items-center gap-2 flex-wrap shrink-0">
          {job.url && isSafeHttpUrl(job.url) && (
            <a
              href={job.url}
              target="_blank"
              rel="noopener noreferrer"
              className="text-xs px-2.5 py-1 rounded-lg border transition-colors hover:text-blue-400"
              style={{
                background: "var(--bg-card)",
                borderColor: "var(--border)",
                color: "var(--text-secondary)",
              }}
            >
              Open original link →
            </a>
          )}
          <button
            type="button"
            onClick={() => void handleEvaluate(false)}
            disabled={evaluating || submittingAction !== null}
            className="text-xs font-semibold px-3 py-1 rounded-lg text-white disabled:opacity-50"
            style={{ background: "var(--accent)" }}
          >
            {evaluating
              ? "Evaluating..."
              : job.evaluation_status === "scored"
                ? "Re-evaluate"
                : "Evaluate"}
          </button>
        </div>
      </div>

      {/* Assisted / Manual application controls */}
      {job.status !== "applied" && (
        <div className="flex flex-wrap items-center gap-2">
          {hasUnknown ? (
            <>
              <button
                type="button"
                disabled={submittingAction !== null}
                onClick={() => void handleReconcile("applied")}
                className="text-xs font-medium px-2.5 py-1 rounded-lg bg-green-500/15 text-green-300 border border-green-500/30 disabled:opacity-50"
              >
                Reconcile: Mark applied
              </button>
              <button
                type="button"
                disabled={submittingAction !== null}
                onClick={() => void handleReconcile("not_applied")}
                className="text-xs font-medium px-2.5 py-1 rounded-lg bg-orange-500/15 text-orange-300 border border-orange-500/30 disabled:opacity-50"
              >
                Reconcile: Not submitted
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                disabled={submittingAction !== null}
                onClick={() => void handleApprove()}
                className="text-xs font-medium px-2.5 py-1 rounded-lg border disabled:opacity-50"
                style={{
                  background: "var(--bg-card)",
                  borderColor: "var(--border)",
                  color: "var(--text-primary)",
                }}
              >
                {submittingAction === "approve"
                  ? "Approving..."
                  : isApprovedReady
                    ? "Re-approve inputs"
                    : "Approve inputs"}
              </button>
              {isApprovedReady && (
                <button
                  type="button"
                  disabled={submittingAction !== null}
                  onClick={() => void handleApply()}
                  className="text-xs font-semibold px-2.5 py-1 rounded-lg bg-green-600 text-white disabled:opacity-50"
                >
                  {submittingAction === "apply" ? "Applying..." : "Apply approved"}
                </button>
              )}
              <button
                type="button"
                disabled={submittingAction !== null}
                onClick={() => void handleMarkApplied()}
                className="text-xs px-2.5 py-1 rounded-lg border disabled:opacity-50"
                style={{
                  background: "transparent",
                  borderColor: "var(--border)",
                  color: "var(--text-secondary)",
                }}
              >
                {submittingAction === "manual" ? "Saving..." : "Mark applied manually"}
              </button>
            </>
          )}
        </div>
      )}

      {/* Next action & feedback */}
      <p className="text-xs" style={{ color: "var(--text-secondary)" }}>
        {nextActionHint(job, latestAttempt)}
      </p>

      {notice && <p className="text-xs text-blue-400">{notice}</p>}

      {(actionError || job.last_error) && (
        <div
          className="px-3 py-2 rounded-lg text-xs text-red-300 border border-red-500/30 bg-red-500/10"
          role="alert"
        >
          {actionError || job.last_error}
        </div>
      )}

      {/* Evaluation breakdown */}
      {job.evaluation && (
        <div className="space-y-2">
          {job.evaluation.reasons.length > 0 && (
            <div>
              <p
                className="text-xs font-semibold uppercase tracking-wider mb-1"
                style={{ color: "var(--text-muted)" }}
              >
                Why it matches
              </p>
              <ul className="space-y-0.5 text-xs text-green-300">
                {job.evaluation.reasons.map((item, idx) => (
                  <li key={idx}>+ {item}</li>
                ))}
              </ul>
            </div>
          )}

          {job.evaluation.concerns.length > 0 && (
            <div>
              <p
                className="text-xs font-semibold uppercase tracking-wider mb-1"
                style={{ color: "var(--text-muted)" }}
              >
                Concerns & preference checks
              </p>
              <ul className="space-y-0.5 text-xs text-orange-300">
                {job.evaluation.concerns.map((item, idx) => (
                  <li key={idx}>! {item}</li>
                ))}
              </ul>
            </div>
          )}

          {job.evaluation.deterministic_notes.length > 0 && (
            <div>
              <p
                className="text-xs font-semibold uppercase tracking-wider mb-1"
                style={{ color: "var(--text-muted)" }}
              >
                Unknown fields to verify
              </p>
              <ul className="space-y-0.5 text-xs" style={{ color: "var(--text-secondary)" }}>
                {job.evaluation.deterministic_notes.map((note, idx) => (
                  <li key={idx}>• {note}</li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}

      {/* Saved job description */}
      <div>
        <p
          className="text-xs font-semibold uppercase tracking-wider mb-1"
          style={{ color: "var(--text-muted)" }}
        >
          Job description
        </p>
        {job.description ? (
          <pre
            className="text-xs whitespace-pre-wrap font-sans leading-relaxed max-h-48 overflow-y-auto rounded-lg p-3 border"
            style={{
              background: "var(--bg-card)",
              borderColor: "var(--border)",
              color: "var(--text-secondary)",
            }}
          >
            {job.description}
          </pre>
        ) : (
          <p className="text-xs italic" style={{ color: "var(--text-muted)" }}>
            No description saved for this listing.
          </p>
        )}
      </div>

      {/* Legacy / provenance notice */}
      {(job.legacy_status || job.application_provenance) && (
        <p className="text-xs" style={{ color: "var(--text-muted)" }}>
          {job.application_provenance ? `Provenance: ${job.application_provenance}.` : null}{" "}
          {job.legacy_status ? `Preserved legacy status: ${job.legacy_status}` : null}
        </p>
      )}

      {/* Honest deferred company research card */}
      <CompanyCard company={job.company} jobUrl={job.url} jobTitle={job.title} />
    </div>
  );
}
