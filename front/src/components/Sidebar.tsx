"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import type { AgentRunStatus, Profile } from "@/lib/api";

interface SidebarProps {
  profiles: Profile[];
  activeProfile: Profile | null;
  agentStatus: AgentRunStatus;
  loading: boolean;
  onActivate: (name: string) => Promise<void>;
  onDelete: (name: string) => Promise<void>;
  onEdit: (profile: Profile) => void;
}

export default function Sidebar({
  profiles,
  activeProfile,
  agentStatus,
  loading,
  onActivate,
  onDelete,
  onEdit,
}: SidebarProps) {
  const router = useRouter();

  const statusColor: Record<AgentRunStatus, string> = {
    idle: "bg-neutral-500",
    running: "bg-green-500",
    stopping: "bg-yellow-500",
    stopped: "bg-neutral-400",
    completed: "bg-green-400",
    blocked: "bg-amber-500",
    failed: "bg-red-500",
    interrupted: "bg-orange-400",
    error: "bg-red-500",
  };

  const statusLabel: Record<AgentRunStatus, string> = {
    idle: "Idle",
    running: "Running",
    stopping: "Stopping",
    stopped: "Stopped",
    completed: "Completed",
    blocked: "Blocked",
    failed: "Failed",
    interrupted: "Interrupted",
    error: "Error",
  };

  return (
    <aside
      className="flex flex-col shrink-0 w-60 border-r"
      style={{
        background: "var(--bg-card)",
        borderColor: "var(--border)",
        height: "100vh",
      }}
    >
      {/* Logo */}
      <div
        className="flex items-center gap-2.5 px-5 py-4 border-b"
        style={{ borderColor: "var(--border)" }}
      >
        <span className="text-xl font-bold tracking-tight gradient-text">
          JobTY
        </span>
        <span
          className="text-xs px-1.5 py-0.5 rounded font-semibold text-white"
          style={{ background: "var(--gradient-brand)" }}
        >
          AI
        </span>
      </div>

      {/* Profiles */}
      <div className="flex-1 overflow-y-auto px-3 py-4">
        <p
          className="text-xs font-semibold uppercase tracking-widest mb-3 px-2"
          style={{ color: "var(--text-muted)" }}
        >
          Profiles
        </p>

        {loading && (
          <p className="text-xs px-2" style={{ color: "var(--text-secondary)" }}>
            Loading...
          </p>
        )}

        {!loading && profiles.length === 0 && (
          <p className="text-xs px-2" style={{ color: "var(--text-muted)" }}>
            No profiles yet
          </p>
        )}

        <ul className="space-y-1">
          {profiles.map((profile) => {
            const isActive = profile.name === activeProfile?.name;
            return (
              <li key={profile.name} className="group flex items-center gap-1">
                <button
                  type="button"
                  onClick={() => !isActive && onActivate(profile.name)}
                  className="flex-1 min-w-0 text-left px-3 py-2 rounded-lg text-sm flex items-center gap-2 transition-colors"
                  style={{
                    background: isActive ? "rgba(59,130,246,0.1)" : "transparent",
                    border: isActive ? "1px solid rgba(59,130,246,0.35)" : "1px solid transparent",
                    color: isActive ? "var(--accent-light)" : "var(--text-primary)",
                  }}
                >
                  <span className="truncate font-medium">{profile.name}</span>
                  {isActive && (
                    <span
                      className="w-1.5 h-1.5 rounded-full shrink-0"
                      style={{ background: "var(--accent)" }}
                    />
                  )}
                </button>
                <button
                  type="button"
                  onClick={() => onEdit(profile)}
                  className="opacity-0 group-hover:opacity-100 shrink-0 leading-none px-1.5 py-1 rounded transition-all hover:bg-blue-500/15 hover:text-blue-400"
                  style={{ color: "var(--text-muted)" }}
                  title="Edit profile"
                >
                  <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                    <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7" />
                    <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z" />
                  </svg>
                </button>
                <button
                  type="button"
                  onClick={() => {
                    if (confirm(`Delete profile "${profile.name}"?`)) {
                      void onDelete(profile.name);
                    }
                  }}
                  className="opacity-0 group-hover:opacity-100 shrink-0 text-xs leading-none px-1.5 py-1 rounded hover:bg-red-500/20 hover:text-red-400 transition-all"
                  style={{ color: "var(--text-muted)" }}
                  title="Delete profile"
                >
                  ×
                </button>
              </li>
            );
          })}
        </ul>
      </div>

      {/* Settings + New Profile */}
      <div
        className="px-3 py-3 border-t space-y-2"
        style={{ borderColor: "var(--border)" }}
      >
        <Link
          href="/settings"
          className="w-full text-sm font-medium py-2 px-3 rounded-lg flex items-center gap-2 transition-colors hover:bg-(--hover-bg)"
          style={{ color: "var(--text-secondary)" }}
        >
          <span>⚙</span>
          <span>Settings</span>
        </Link>
        <button
          type="button"
          onClick={() => router.push("/setup")}
          className="w-full text-sm font-medium py-2 px-3 rounded-lg border border-dashed transition-colors hover:border-blue-500/50 hover:text-blue-400"
          style={{ borderColor: "var(--border)", color: "var(--text-secondary)" }}
        >
          + New Profile
        </button>
      </div>

      {/* Agent status indicator */}
      <div
        className="px-5 py-3 border-t flex items-center gap-2"
        style={{ borderColor: "var(--border)" }}
      >
        <span
          className={`w-2 h-2 rounded-full shrink-0 ${statusColor[agentStatus] ?? "bg-neutral-500"} ${agentStatus === "running" ? "animate-pulse" : ""}`}
        />
        <span className="text-xs" style={{ color: "var(--text-secondary)" }}>
          Agent: {statusLabel[agentStatus] ?? agentStatus}
        </span>
        {activeProfile && (
          <span
            className="text-xs truncate ml-auto"
            style={{ color: "var(--text-muted)" }}
          >
            {activeProfile.name}
          </span>
        )}
      </div>
    </aside>
  );
}
