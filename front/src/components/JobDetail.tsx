"use client";

import { useState } from "react";
import { ApiError, evaluateJob, type Job } from "@/lib/api";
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

function nextActionHint(job: Job): string {
  if (job.status === "applied") {
    return job.application_provenance === "legacy_unverified"
      ? "Legacy applied record preserved; do not resubmit automatically."
      : "Application recorded. History is preserved across re-evaluations.";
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
  if (job.status === "shortlisted") {
    return "Next action: review listing details; assisted approval workflow lands in M2.";
  }
  if (job.status === "manual_required") {
    return "Next action: open the original listing to complete this application manually.";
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
  const [actionError, setActionError] = useState<string | null>(null);
  const [cacheNotice, setCacheNotice] = useState<string | null>(null);

  async function handleEvaluate(force = false) {
    setEvaluating(true);
    setActionError(null);
    setCacheNotice(null);
    try {
      const res = await evaluateJob(job.id, profileName, force);
      setCacheNotice(
        res.cached ? "Reused valid cached evaluation (inputs unchanged)." : "Evaluation updated."
      );
      onEvaluated(res.job);
    } catch (err) {
      const msg =
        err instanceof ApiError
          ? err.message
          : err instanceof Error
            ? err.message
            : "Evaluation failed";
      setActionError(msg);
      // Reload from DB so persisted needs_profile/failed state is visible immediately
      onEvaluated();
    } finally {
      setEvaluating(false);
    }
  }

  const salaryLabel = formatSalary(job);
  const workModeLabel =
    job.remote === true ? "Remote" : job.remote === false ? "On-site" : "Remote: Unknown";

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
        </div>

        <div className="flex items-center gap-2 shrink-0">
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
            disabled={evaluating}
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

      {/* Next action & feedback */}
      <p className="text-xs" style={{ color: "var(--text-secondary)" }}>
        {nextActionHint(job)}
      </p>

      {cacheNotice && <p className="text-xs text-blue-400">{cacheNotice}</p>}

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

      {/* Legacy provenance notice */}
      {(job.legacy_status || job.application_provenance === "legacy_unverified") && (
        <p className="text-xs" style={{ color: "var(--text-muted)" }}>
          {job.application_provenance === "legacy_unverified"
            ? "Provenance: legacy unverified application."
            : null}{" "}
          {job.legacy_status ? `Preserved legacy status: ${job.legacy_status}` : null}
        </p>
      )}

      {/* Honest deferred company research card */}
      <CompanyCard company={job.company} jobUrl={job.url} jobTitle={job.title} />
    </div>
  );
}
