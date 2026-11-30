"use client";

interface CompanyCardProps {
  company: string;
  jobUrl?: string;
  jobTitle?: string;
}

function isSafeHttpUrl(url: string): boolean {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

export default function CompanyCard({
  company,
  jobUrl,
  jobTitle,
}: CompanyCardProps) {
  return (
    <div
      className="rounded-lg border p-3 space-y-1.5"
      style={{ background: "var(--bg-elevated)", borderColor: "var(--border)" }}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <h3 className="text-xs font-semibold truncate" style={{ color: "var(--text-primary)" }}>
            {company || "Unknown company"}
          </h3>
          {jobTitle && (
            <p className="text-xs truncate" style={{ color: "var(--text-muted)" }}>
              {jobTitle}
            </p>
          )}
        </div>
        {jobUrl && isSafeHttpUrl(jobUrl) && (
          <a
            href={jobUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="text-xs px-2 py-0.5 rounded-full shrink-0 transition-colors hover:text-blue-400"
            style={{ color: "var(--text-secondary)", background: "var(--bg-card)" }}
          >
            Original listing →
          </a>
        )}
      </div>
      <p className="text-xs" style={{ color: "var(--text-muted)" }}>
        Company research is deferred until sourced company data and its API route are implemented.
      </p>
    </div>
  );
}
