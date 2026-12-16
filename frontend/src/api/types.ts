// Mirror of dap/shared/enums.py and dap/shared/schemas.py.
// Field names stay snake_case: do not convert them to camelCase.
// Change this file only together with docs/contracts/PROJECT_CONTRACT.md.

export type AgentStatus = "idle" | "busy" | "offline";

export type TaskType =
  | "requirements_analysis"
  | "frontend"
  | "backend"
  | "database"
  | "testing"
  | "code_review"
  | "integration"
  | "documentation"
  | "revision";

export type TaskStatus =
  | "pending"
  | "assigned"
  | "in_progress"
  | "completed"
  | "failed";

export type ProjectStatus =
  | "created"
  | "decomposing"
  | "in_progress"
  | "integrating"
  | "completed"
  | "failed";

export interface Capabilities {
  coding: number; // 0-100
  reasoning: number; // 0-100
  context: number; // 0-100
}

export interface Agent {
  agent_id: string;
  name: string;
  owner: string;
  role_hint: TaskType | null;
  model: string;
  provider: string;
  capabilities: Capabilities;
  status: AgentStatus;
  current_task_id: string | null;
  registered_at: string; // ISO 8601, UTC
  last_heartbeat_at: string | null;
  a2a_url: string | null; // worker's A2A server, e.g. http://100.x.y.z:9000
}

export interface ProjectCreate {
  name: string;
  requirement_text: string; // 20 to 12 000 characters, otherwise HTTP 422
  style?: string; // one of the style.css themes; default modern
  features?: string[]; // optional feature packs (templates/features/)
}

// One optional feature pack a project can choose (GET /features).
export interface FeaturePack {
  id: string;
  title: string;
  description: string;
  requires: string[];
}

export interface Project {
  id: string;
  name: string;
  requirement_text: string;
  status: ProjectStatus;
  style?: string; // the visual style of the generated app (style.css theme)
  features: string[]; // the chosen feature packs
  reflection: Reflection | null; // the brief of the planning round
  created_at: string;
  updated_at: string;
}

// The brief the master writes before it plans: what the requirement is about.
export interface ReflectionRecord {
  name: string;
  fields: string[];
}

export interface Reflection {
  goal: string;
  records: ReflectionRecord[];
  rules: string[];
  actions: string[];
  assumptions: string[];
}

export interface Task {
  id: string;
  project_id: string;
  title: string;
  description: string;
  type: TaskType;
  status: TaskStatus;
  depends_on: string[];
  assigned_agent_id: string | null;
  assignment_reason: string | null;
  attempt: number;
  target_files: string[];
  acceptance: string[];
  failure_kind: string | null;
  lessons: string[];
  created_at: string;
  updated_at: string;
}

export interface GeneratedFile {
  path: string;
  content: string;
}

// One stored result of a task (GET /projects/{id}/results).
export interface TaskResult {
  task_id: string;
  agent_id: string;
  success: boolean;
  summary: string;
  files: GeneratedFile[];
  error: string | null;
  duration_ms: number;
  tokens_used: number;
  failure_kind: string | null;
  gate: GateReport | null;
}

export interface ProjectEvent {
  id: string;
  type: string;
  message: string;
  task_id: string | null;
  agent_id: string | null;
  created_at: string | null;
}

// The deterministic gate the master runs before it commits a task.
export interface GateCheck {
  name: string;
  ok: boolean;
  detail: string;
}

export interface GateTests {
  ran: boolean;
  ok: boolean;
  passed: number;
  failed: number;
  summary: string;
}

export interface GateReport {
  ok: boolean;
  checks: GateCheck[];
  tests: GateTests | null;
}

// Per-task instrumentation (GET /projects/{id}/metrics).
export interface TaskMetrics {
  task_id: string;
  title: string;
  type: TaskType;
  status: TaskStatus;
  attempt: number;
  agent_id: string | null;
  failure_kind: string | null;
  lessons: string[];
  tokens_used: number;
  duration_ms: number;
  success: boolean | null;
  gate: GateReport | null;
  tests: GateTests | null;
}

export interface ProjectMetrics {
  tasks: TaskMetrics[];
  totals: {
    tasks: number;
    completed: number;
    failed: number;
    attempts: number;
    tokens: number;
    agent_time_ms: number;
  };
}

// The part of a worker's A2A agent card the UI uses (camelCase: A2A wire format).
export interface AgentCard {
  name: string;
  description: string;
  version: string;
}

export interface HealthResponse {
  status: string;
  version: string;
}

// Every error answer from the master has this shape.
export interface ApiError {
  detail: string;
}
