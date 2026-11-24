"use client";

import { useState } from "react";
import {
  ApiError,
  importJob,
  type Job,
  type SalaryPeriod,
} from "@/lib/api";

interface JobImportFormProps {
  profileName: string;
  onImported: (job: Job) => void;
  onCancel: () => void;
}

export default function JobImportForm({
  profileName,
  onImported,
  onCancel,
}: JobImportFormProps) {
  const [url, setUrl] = useState("");
  const [title, setTitle] = useState("");
  const [company, setCompany] = useState("");
  const [description, setDescription] = useState("");
  const [location, setLocation] = useState("");
  const [workMode, setWorkMode] = useState<"unknown" | "remote" | "onsite">("unknown");
  const [jobType, setJobType] = useState("");
  const [salaryMin, setSalaryMin] = useState("");
  const [salaryMax, setSalaryMax] = useState("");
  const [salaryCurrency, setSalaryCurrency] = useState("");
  const [salaryPeriod, setSalaryPeriod] = useState<"" | SalaryPeriod>("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    setSubmitting(true);

    try {
      const parsedMin = salaryMin.trim() ? Number(salaryMin) : null;
      const parsedMax = salaryMax.trim() ? Number(salaryMax) : null;
      const job = await importJob({
        profile_name: profileName,
        url: url.trim(),
        title: title.trim(),
        company: company.trim(),
        description: description.trim(),
        source: "manual",
        location: location.trim() || null,
        remote: workMode === "unknown" ? null : workMode === "remote",
        job_type: jobType.trim() || null,
        salary_min: parsedMin !== null && Number.isFinite(parsedMin) ? parsedMin : null,
        salary_max: parsedMax !== null && Number.isFinite(parsedMax) ? parsedMax : null,
        salary_currency: salaryCurrency.trim() || null,
        salary_period: salaryPeriod || null,
      });
      onImported(job);
    } catch (err) {
      if (err instanceof ApiError) {
        setError(err.message);
      } else {
        setError(err instanceof Error ? err.message : "Failed to import vacancy");
      }
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <form
      onSubmit={(e) => void handleSubmit(e)}
      className="px-4 py-4 border-b space-y-3"
      style={{ background: "var(--bg-elevated)", borderColor: "var(--border)" }}
    >
      <div className="flex items-center justify-between">
        <h3 className="text-xs font-semibold uppercase tracking-wider" style={{ color: "var(--text-secondary)" }}>
          Import vacancy for {profileName}
        </h3>
        <button
          type="button"
          onClick={onCancel}
          className="text-xs hover:underline"
          style={{ color: "var(--text-muted)" }}
        >
          Cancel
        </button>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5">
        <input
          type="url"
          required
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          placeholder="https://company.com/jobs/123"
          aria-label="Job URL"
          className="px-3 py-1.5 rounded-lg text-xs outline-none"
          style={{ background: "var(--bg-card)", border: "1px solid var(--border)", color: "var(--text-primary)" }}
        />
        <input
          type="text"
          required
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          placeholder="Job title (e.g. Backend Engineer)"
          aria-label="Job title"
          className="px-3 py-1.5 rounded-lg text-xs outline-none"
          style={{ background: "var(--bg-card)", border: "1px solid var(--border)", color: "var(--text-primary)" }}
        />
        <input
          type="text"
          required
          value={company}
          onChange={(e) => setCompany(e.target.value)}
          placeholder="Company name"
          aria-label="Company"
          className="px-3 py-1.5 rounded-lg text-xs outline-none"
          style={{ background: "var(--bg-card)", border: "1px solid var(--border)", color: "var(--text-primary)" }}
        />
      </div>

      <textarea
        required
        rows={4}
        value={description}
        onChange={(e) => setDescription(e.target.value)}
        placeholder="Paste the full job description here..."
        aria-label="Job description"
        className="w-full px-3 py-2 rounded-lg text-xs outline-none resize-y"
        style={{ background: "var(--bg-card)", border: "1px solid var(--border)", color: "var(--text-primary)" }}
      />

      <div className="grid grid-cols-2 md:grid-cols-6 gap-2">
        <input
          type="text"
          value={location}
          onChange={(e) => setLocation(e.target.value)}
          placeholder="Location (optional)"
          aria-label="Location"
          className="px-2.5 py-1.5 rounded-lg text-xs outline-none"
          style={{ background: "var(--bg-card)", border: "1px solid var(--border)", color: "var(--text-primary)" }}
        />
        <select
          value={workMode}
          onChange={(e) => setWorkMode(e.target.value as "unknown" | "remote" | "onsite")}
          aria-label="Work mode"
          className="px-2 py-1.5 rounded-lg text-xs outline-none"
          style={{ background: "var(--bg-card)", border: "1px solid var(--border)", color: "var(--text-primary)" }}
        >
          <option value="unknown">Remote: Unknown</option>
          <option value="remote">Remote</option>
          <option value="onsite">On-site</option>
        </select>
        <input
          type="text"
          value={jobType}
          onChange={(e) => setJobType(e.target.value)}
          placeholder="Type (full-time)"
          aria-label="Job type"
          className="px-2.5 py-1.5 rounded-lg text-xs outline-none"
          style={{ background: "var(--bg-card)", border: "1px solid var(--border)", color: "var(--text-primary)" }}
        />
        <input
          type="number"
          min={0}
          value={salaryMin}
          onChange={(e) => setSalaryMin(e.target.value)}
          placeholder="Min salary"
          aria-label="Minimum salary"
          className="px-2.5 py-1.5 rounded-lg text-xs outline-none"
          style={{ background: "var(--bg-card)", border: "1px solid var(--border)", color: "var(--text-primary)" }}
        />
        <input
          type="number"
          min={0}
          value={salaryMax}
          onChange={(e) => setSalaryMax(e.target.value)}
          placeholder="Max salary"
          aria-label="Maximum salary"
          className="px-2.5 py-1.5 rounded-lg text-xs outline-none"
          style={{ background: "var(--bg-card)", border: "1px solid var(--border)", color: "var(--text-primary)" }}
        />
        <div className="flex gap-1">
          <input
            type="text"
            value={salaryCurrency}
            onChange={(e) => setSalaryCurrency(e.target.value)}
            placeholder="USD"
            maxLength={6}
            aria-label="Salary currency"
            className="w-1/2 px-2 py-1.5 rounded-lg text-xs outline-none uppercase"
            style={{ background: "var(--bg-card)", border: "1px solid var(--border)", color: "var(--text-primary)" }}
          />
          <select
            value={salaryPeriod}
            onChange={(e) => setSalaryPeriod(e.target.value as "" | SalaryPeriod)}
            aria-label="Salary period"
            className="w-1/2 px-1 py-1.5 rounded-lg text-xs outline-none"
            style={{ background: "var(--bg-card)", border: "1px solid var(--border)", color: "var(--text-primary)" }}
          >
            <option value="">Period</option>
            <option value="year">/yr</option>
            <option value="month">/mo</option>
            <option value="hour">/hr</option>
          </select>
        </div>
      </div>

      {error && (
        <p className="text-xs text-red-400" role="alert">
          {error}
        </p>
      )}

      <div className="flex items-center justify-end gap-2">
        <button
          type="button"
          onClick={onCancel}
          className="text-xs px-3 py-1.5 rounded-lg border"
          style={{ borderColor: "var(--border)", color: "var(--text-secondary)" }}
        >
          Cancel
        </button>
        <button
          type="submit"
          disabled={submitting}
          className="text-xs font-semibold px-3 py-1.5 rounded-lg text-white disabled:opacity-50"
          style={{ background: "var(--accent)" }}
        >
          {submitting ? "Saving..." : "Save vacancy"}
        </button>
      </div>
    </form>
  );
}
