// All calls to the master API go through this file. Pages never call fetch directly.
// The UI is served by the master itself (http://<master>:8000), so the API base is
// relative: "/api/v1". During development Vite proxies /api to the master (vite.config.js).
// Set VITE_API_BASE_URL only for unusual setups (for example "http://100.x.y.z:8000").
import { ACCEPTANCE_FILE, type AcceptanceReport } from "./acceptance";
import type {
  Agent,
  AgentCard,
  FeaturePack,
  HealthResponse,
  Project,
  ProjectCreate,
  ProjectMetrics,
  ProjectEvent,
  Task,
  TaskResult,
} from "./types";

const BASE_URL = `${import.meta.env.VITE_API_BASE_URL || ""}/api/v1`;

// Turns FastAPI's error body into one readable sentence.
function errorText(status: number, body: unknown): string {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    // 422 validation errors: [{"loc": [...], "msg": "..."}]
    return detail.map((d) => (d as { msg?: string }).msg ?? String(d)).join("; ");
  }
  return `Request failed (${status})`;
}

async function send(path: string, init?: RequestInit): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(`${BASE_URL}${path}`, {
      headers: { "Content-Type": "application/json" },
      ...init,
    });
  } catch {
    throw new Error("Cannot reach the master. Is it running?");
  }
  if (!response.ok) {
    let body: unknown = null;
    try {
      body = await response.json();
    } catch {
      // keep body null
    }
    throw new Error(errorText(response.status, body));
  }
  return response;
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  return (await send(path, init)).json() as Promise<T>;
}

export function getHealth(): Promise<HealthResponse> {
  return request<HealthResponse>("/health");
}

export function getAgents(): Promise<Agent[]> {
  return request<Agent[]>("/agents");
}

export function getProjects(): Promise<Project[]> {
  return request<Project[]>("/projects");
}

// The optional feature packs a project can choose (login, CSV, history, ...).
export function getFeatures(): Promise<FeaturePack[]> {
  return request<FeaturePack[]>("/projects/features");
}

export function createProject(data: ProjectCreate): Promise<Project> {
  return request<Project>("/projects", { method: "POST", body: JSON.stringify(data) });
}

export function getProject(id: string): Promise<Project> {
  return request<Project>(`/projects/${id}`);
}

export function getTasks(id: string): Promise<Task[]> {
  return request<Task[]>(`/projects/${id}/tasks`);
}

export function decomposeProject(id: string): Promise<Task[]> {
  return request<Task[]>(`/projects/${id}/decompose`, { method: "POST" });
}

export function assignProject(id: string): Promise<Task[]> {
  return request<Task[]>(`/projects/${id}/assign`, { method: "POST" });
}

// Sends the assigned tasks to the workers (A2A); the master answers 202 at once.
export function runProject(id: string): Promise<Project> {
  return request<Project>(`/projects/${id}/run`, { method: "POST" });
}

export function getResults(id: string): Promise<TaskResult[]> {
  return request<TaskResult[]>(`/projects/${id}/results`);
}

export function getEvents(id: string): Promise<ProjectEvent[]> {
  return request<ProjectEvent[]>(`/projects/${id}/events`);
}

export function getFiles(id: string): Promise<string[]> {
  return request<string[]>(`/projects/${id}/files`);
}

// The text of one generated file.
export async function getFile(id: string, path: string): Promise<string> {
  const encoded = path.split("/").map(encodeURIComponent).join("/");
  return (await send(`/projects/${id}/files/${encoded}`)).text();
}

// Runs one finished task again: the master sends only it, with the files it depends on.
export function rerunTask(id: string, taskId: string): Promise<Project> {
  return request<Project>(`/projects/${id}/tasks/${taskId}/rerun`, { method: "POST" });
}

// Stops the project's run: the unfinished tasks and the project become failed.
export function cancelProject(id: string): Promise<Project> {
  return request<Project>(`/projects/${id}/cancel`, { method: "POST" });
}

// Applies a change to the finished application: one revision task, then a run.
export function requestFollowup(id: string, instruction: string): Promise<Project> {
  return request<Project>(`/projects/${id}/followup`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ instruction }),
  });
}

// The project's place in the run queue (Sprint 4); polled for the queued banner.
export function getQueue(id: string): Promise<{ queued: boolean; position: number | null }> {
  return request(`/projects/${id}/queue`);
}

// Per-task instrumentation: attempts, tokens, time, failure kind, gate and tests.
export function getMetrics(id: string): Promise<ProjectMetrics> {
  return request<ProjectMetrics>(`/projects/${id}/metrics`);
}

// The compact map of the project's code (symbols and routes).
export function getMap(id: string): Promise<{ map: string }> {
  return request(`/projects/${id}/map`);
}

// The ladder after a failed run: one revision task with the errors, then a run.
export function escalateProject(id: string): Promise<Project> {
  return request<Project>(`/projects/${id}/escalate`, { method: "POST" });
}

// The model's writing progress of the running tasks (Sprint 4): the live view.
export interface LiveProgress {
  task_id: string;
  type: string;
  agent: string;
  round: number;
  generated_tokens: number;
  current_file: string | null;
  tail: string;
}

export function getLive(id: string): Promise<LiveProgress[]> {
  return request(`/projects/${id}/live`);
}

// Runs the project's generated application on the master; it answers on this port.
export function startPreview(id: string): Promise<{ project_id: string; port: number }> {
  return request(`/projects/${id}/preview`, { method: "POST" });
}

// The master's acceptance check of the generated app, once it has run (else null).
export async function getAcceptance(id: string): Promise<AcceptanceReport | null> {
  try {
    return JSON.parse(await getFile(id, ACCEPTANCE_FILE)) as AcceptanceReport;
  } catch {
    return null;
  }
}

// The master asks the worker for its A2A agent card: success means the master
// reaches the worker, the direction tasks are sent in.
export function getAgentCard(agentId: string): Promise<AgentCard> {
  return request<AgentCard>(`/agents/${agentId}/card`);
}
