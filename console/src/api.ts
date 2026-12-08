// Console API client. Every change is a JSON POST with the X-Rezerv-Console header: the server refuses
// anything else, which keeps other websites from making the browser act on the Console.

import type { Approval, DecisionResult, KillSwitch, RuleProposal, RunDetail, RunSummary } from "./types";

const BASE = "/api/console";

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(BASE + path, { credentials: "same-origin", ...init });
  if (!response.ok) {
    let detail = response.statusText;
    try {
      const body = (await response.json()) as { detail?: unknown };
      if (typeof body.detail === "string") detail = body.detail;
      else if (body.detail !== undefined) detail = JSON.stringify(body.detail);
    } catch {
      // not JSON: keep the status text
    }
    throw new ApiError(detail || `HTTP ${response.status}`, response.status);
  }
  return (await response.json()) as T;
}

function post<T>(path: string, body: unknown): Promise<T> {
  return request<T>(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Rezerv-Console": "1" },
    body: JSON.stringify(body),
  });
}

export const api = {
  me: () => request<{ actor: string; auth: string }>("/me"),
  runs: () => request<{ runs: RunSummary[] }>("/runs").then((r) => r.runs),
  run: (id: string) => request<RunDetail>(`/runs/${encodeURIComponent(id)}`),
  approvals: () => request<{ approvals: Approval[] }>("/approvals").then((r) => r.approvals),
  // approve and revise name the plan version on screen; the server refuses them (409) if a newer plan exists
  approve: (id: string, planVersion: number) =>
    post<DecisionResult>(`/runs/${encodeURIComponent(id)}/approve`, { plan_version: planVersion }),
  revise: (id: string, planVersion: number, feedback: string, rule: string | null) =>
    post<DecisionResult>(`/runs/${encodeURIComponent(id)}/revise`, { plan_version: planVersion, feedback, rule }),
  stop: (id: string) => post<DecisionResult>(`/runs/${encodeURIComponent(id)}/stop`, {}),
  killSwitch: () => request<KillSwitch>("/kill-switch"),
  setKillSwitch: (on: boolean) => post<KillSwitch>("/kill-switch", { on }),
  rules: () => request<{ rules: RuleProposal[] }>("/rules").then((r) => r.rules),
  approveRule: (id: number) => post<RuleProposal>(`/rules/${id}/approve`, {}),
  rejectRule: (id: number, note: string) => post<RuleProposal>(`/rules/${id}/reject`, { note }),
};
