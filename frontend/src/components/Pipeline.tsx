import type { ReactNode } from "react";
import { useState } from "react";
import type { AcceptanceReport } from "../api/acceptance";
import type { LiveProgress } from "../api/client";
import type { Agent, Task, TaskResult } from "../api/types";
import { duration, tokens } from "../lib/format";
import Badge from "./Badge";
import { TYPE_COLOR, TYPE_HINT } from "./TypeBadge";
import { Bar } from "./ui";

// The steps of a project in order: the file-scoped cards (database -> backend ->
// frontend -> testing), each written by one agent, then the master's check of the app.
export default function Pipeline({
  tasks,
  results,
  agents,
  acceptance,
  projectStatus,
  live,
  canRerun,
  rerunningTask,
  onRerun,
}: {
  tasks: Task[];
  results: Map<string, TaskResult>;
  agents: Agent[];
  acceptance: AcceptanceReport | null;
  projectStatus: string;
  live: LiveProgress[];
  canRerun?: boolean;
  rerunningTask?: string | null;
  onRerun?: (task: Task) => void;
}) {
  return (
    <ol className="grid gap-3 md:grid-cols-2 xl:grid-cols-5">
      {tasks.map((task, i) => (
        <TaskStep
          key={task.id}
          number={i + 1}
          task={task}
          result={results.get(task.id)}
          agents={agents}
          liveEntry={live.find((entry) => entry.task_id === task.id)}
          canRerun={Boolean(canRerun) && (task.status === "completed" || task.status === "failed")}
          rerunning={rerunningTask === task.id}
          onRerun={onRerun}
        />
      ))}
      <CheckStep number={tasks.length + 1} report={acceptance} projectStatus={projectStatus} />
    </ol>
  );
}

function Row({ label, children, title }: { label: string; children: ReactNode; title?: string }) {
  return (
    <div className="flex justify-between gap-2 text-xs" title={title}>
      <dt className="text-muted">{label}</dt>
      <dd className="min-w-0 truncate text-right text-ink">{children}</dd>
    </div>
  );
}

// "S=90.0 (coding 40.0, ...)" -> "Chosen with score 90 · hover for why".
function scoreText(reason: string): string {
  const score = reason.match(/S=([\d.]+)/);
  return score ? `Chosen with score ${Math.round(Number(score[1]))} · hover for why` : reason;
}

function TaskStep({ number, task, result, agents, liveEntry, canRerun, rerunning, onRerun }: {
  number: number;
  task: Task;
  result?: TaskResult;
  agents: Agent[];
  liveEntry?: LiveProgress;
  canRerun?: boolean;
  rerunning?: boolean;
  onRerun?: (task: Task) => void;
}) {
  const agent = agents.find((a) => a.agent_id === (result?.agent_id ?? task.assigned_agent_id));
  const color = TYPE_COLOR[task.type] ?? "var(--muted)";
  const seconds = result ? result.duration_ms / 1000 : 0;
  const [open, setOpen] = useState(true);
  return (
    <li className="card flex min-w-0 flex-col gap-3 border-t-4 p-4" style={{ borderTopColor: color }}>
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <p className="text-xs font-medium text-muted">Step {number}</p>
          <p className="text-sm font-semibold capitalize" style={{ color }} title={TYPE_HINT[task.type]}>
            {task.type}
          </p>
        </div>
        <Badge value={task.status} />
      </div>
      <p className="line-clamp-2 text-sm text-ink" title={task.title}>
        {task.title}
      </p>
      <dl className="space-y-1 border-t border-line pt-3">
        <Row label="Agent">{agent?.name ?? task.assigned_agent_id ?? "not chosen"}</Row>
        <Row label="Model" title={agent?.model}>{agent?.model ?? "-"}</Row>
        <Row label="Files" title={task.target_files.join(", ")}>{task.target_files.join(", ") || "-"}</Row>
        <Row label="Time">{result ? duration(result.duration_ms) : "-"}</Row>
        <Row label="Tokens" title="Completion tokens the model wrote; the speed is completion tokens per second of generation">
          {result ? `${tokens(result.tokens_used)}${seconds > 0 ? ` · ${(result.tokens_used / seconds).toFixed(1)}/s` : ""}` : "-"}
        </Row>
        {task.attempt > 1 && <Row label="Attempt">{task.attempt}</Row>}
        {task.failure_kind && <Row label="Failure">{task.failure_kind}</Row>}
      </dl>
      {canRerun && (
        <button
          type="button"
          disabled={rerunning}
          onClick={() => onRerun?.(task)}
          className="self-start rounded-md border border-line px-2 py-1 text-xs font-medium text-ink hover:bg-surface disabled:opacity-50"
          title="Run only this step again; the other steps keep their files"
        >
          {rerunning ? "Starting…" : "↻ Run this step again"}
        </button>
      )}
      {task.assignment_reason && (
        <p className="mt-auto truncate text-xs text-muted" title={`Why this agent (the master's score): ${task.assignment_reason}`}>
          {scoreText(task.assignment_reason)}
        </p>
      )}
      {liveEntry && (
        <div className="rounded-md border border-line bg-surface p-2">
          <button
            type="button"
            onClick={() => setOpen(!open)}
            className="flex w-full items-center justify-between gap-2 text-left text-xs font-semibold text-ink"
          >
            <span className="min-w-0 truncate">
              ✍ Writing: {liveEntry.current_file ?? "thinking…"}
            </span>
            <span className="shrink-0 text-muted">
              {open ? "▾" : "▸"} {liveEntry.generated_tokens.toLocaleString()} tok
            </span>
          </button>
          {open && (
            <pre className="mt-2 max-h-48 overflow-y-auto whitespace-pre-wrap break-words text-[11px] leading-relaxed text-ink" style={{ fontFamily: "var(--font-mono, monospace)" }}>
              {liveEntry.tail || "…"}
            </pre>
          )}
        </div>
      )}
    </li>
  );
}

function CheckStep({ number, report, projectStatus }: { number: number; report: AcceptanceReport | null; projectStatus: string }) {
  const tried = report ? report.passed + report.failed : 0;
  const state = report
    ? !report.started
      ? "failed"
      : report.failed === 0
        ? "completed"
        : "failed"
    : projectStatus === "integrating"
      ? "integrating"
      : "pending";
  return (
    <li className="card flex min-w-0 flex-col gap-3 border-t-4 border-t-accent p-4">
      <div className="flex items-start justify-between gap-2">
        <div>
          <p className="text-xs font-medium text-muted">Step {number}</p>
          <p className="text-sm font-semibold text-accent">Master check</p>
        </div>
        <Badge value={state} />
      </div>
      <p className="text-sm text-ink">The master starts the app and tries every page and API route.</p>
      <div className="mt-auto space-y-2 border-t border-line pt-3">
        {report ? (
          <>
            <p className="text-sm font-medium" style={{ color: report.started && report.failed === 0 ? "var(--ok)" : "var(--bad)" }}>
              {report.started ? `${report.passed} of ${tried} checks passed` : "The app does not start"}
            </p>
            {report.started && <Bar value={tried ? (report.passed / tried) * 100 : 0} tone={report.failed ? "warn" : "ok"} />}
            {report.rules > 0 && <p className="text-xs text-muted">{report.rules} stopped by a business rule (not an error)</p>}
          </>
        ) : (
          <p className="text-xs text-muted">Runs after the last task.</p>
        )}
      </div>
    </li>
  );
}
