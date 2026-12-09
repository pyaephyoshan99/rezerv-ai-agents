// Shapes returned by the Console API (src/rezerv_agents/api/console.py).

export type RunState =
  | "RECEIVED"
  | "INTAKE"
  | "CONTEXT"
  | "PLANNING"
  | "AWAITING_APPROVAL"
  | "APPROVED"
  | "TESTING"
  | "CODING"
  | "REVIEWING"
  | "PR_OPEN"
  | "DONE"
  | "NEEDS_HUMAN"
  | "MANUAL_ONLY"
  | "FAILED"
  | "CANCELLED";

export interface RunSummary {
  id: string;
  title: string;
  repo: string;
  task_type: string;
  state: RunState;
  status: string;
  reason: string;
  owner: string;
  risk: string | null;
  cost_usd: number;
  pr_number: number | null;
  pr_url: string | null;
  asana_url: string | null;
  created_at: string;
  updated_at: string;
}

export interface PlanStep {
  id: number;
  description: string;
  files: string[];
}

export interface Plan {
  summary: string;
  root_cause: { statement: string; evidence: string[] } | null;
  steps: PlanStep[];
  acceptance_criteria: { id: string; description: string }[];
  files: { path: string; change: string; risk: string }[];
  similar_patterns: { path: string; action: string; reason: string }[];
  risks: string[];
  out_of_scope: string[];
}

export interface PlanVersion {
  version: number;
  plan: Plan;
  feedback: string | null;
  approved_by: string | null;
  approved_at: string | null;
  created_at: string;
}

export interface Approval {
  run: RunSummary;
  plan: PlanVersion | null; // the latest version, the one to decide on
  requested_changes: string | null; // the feedback that produced it (saved on the previous version)
}

export interface RunEvent {
  from_state: RunState | null;
  to_state: RunState;
  actor: string;
  reason: string;
  created_at: string;
}

export interface Stage {
  stage: string;
  attempt: number;
  status: string;
  summary: string;
  output: Record<string, unknown> | null;
  ground_truth: Record<string, unknown> | null;
  cost_usd: number;
  turns: number;
  input_tokens: number;
  output_tokens: number;
  started_at: string;
  finished_at: string | null;
}

export interface ModelCall {
  stage: string;
  model: string;
  status_code: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  cost_usd: number;
  created_at: string;
}

export interface RunDetail {
  run: RunSummary;
  task: { title: string; description: string; task_type: string; source: string };
  branch: string | null;
  events: RunEvent[];
  stages: Stage[];
  plans: PlanVersion[];
  cost_by_stage: Record<string, number>;
  calls: ModelCall[];
}

export interface KillSwitch {
  on: boolean;
  changed_by: string | null;
  changed_at: string | null;
}

export interface DecisionResult {
  run: RunSummary;
  rule_proposal_id: number | null;
}

export type RuleStatus =
  | "proposed"
  | "drafted"
  | "duplicate"
  | "not_a_rule"
  | "draft_failed"
  | "approved"
  | "pr_open"
  | "pr_failed"
  | "merged"
  | "closed"
  | "rejected";

export interface RuleDraft {
  is_rule: boolean;
  title: string;
  bullets: string[];
  why: string;
  area: string;
  applies_to: string[];
  duplicate_of: string | null;
  reason: string;
}

export interface RuleProposal {
  id: number;
  repo: string;
  area: string | null;
  text: string;
  source: "remember" | "console" | "agent_fix";
  source_run_id: string | null;
  proposed_by: string;
  status: RuleStatus;
  draft: RuleDraft | null;
  rule_markdown: string | null;
  draft_attempts: number;
  last_error: string | null;
  decided_by: string | null;
  decided_at: string | null;
  decision_note: string | null;
  eval_result: Record<string, unknown> | null;
  pr_number: number | null;
  pr_url: string | null;
  pr_branch: string | null;
  created_at: string;
  updated_at: string;
  can_approve: boolean;
  approve_blocked: string | null;
}
