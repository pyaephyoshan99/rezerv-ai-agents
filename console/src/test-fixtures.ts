import type { Approval, RuleProposal, RunSummary } from "./types";

export function runSummary(overrides: Partial<RunSummary> = {}): RunSummary {
  return {
    id: "R-0001",
    title: "Bookings crossing midnight fail",
    repo: "acme/sandbox",
    task_type: "bug",
    state: "AWAITING_APPROVAL",
    status: "Plan ready",
    reason: "plan ready",
    owner: "asana:2001",
    risk: "medium",
    cost_usd: 0.1234,
    pr_number: null,
    pr_url: null,
    asana_url: "https://app.asana.com/0/0/5001",
    created_at: "2026-12-08T09:00:00Z",
    updated_at: "2026-12-08T09:05:00Z",
    ...overrides,
  };
}

export function approval(overrides: Partial<RunSummary> = {}): Approval {
  return {
    run: runSummary(overrides),
    plan: {
      version: 1,
      feedback: null,
      approved_by: null,
      approved_at: null,
      created_at: "2026-12-08T09:05:00Z",
      plan: {
        summary: "Allow end times after midnight.",
        root_cause: null,
        steps: [{ id: 1, description: "Roll the end date over midnight", files: ["src/Booking.cs"] }],
        acceptance_criteria: [{ id: "AC1", description: "23:00 to 01:00 is accepted" }],
        files: [{ path: "src/Booking.cs", change: "modify", risk: "low" }],
        similar_patterns: [],
        risks: [],
        out_of_scope: [],
      },
    },
    requested_changes: null,
  };
}

type Handler = (url: string, init?: RequestInit) => { status?: number; body: unknown };

/** Replace fetch with ``handler``; returns the calls made (url, method, headers, parsed body). */
export function mockFetch(handler: Handler) {
  const calls: { url: string; method: string; headers: Record<string, string>; body: unknown }[] = [];
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({
      url,
      method: init?.method ?? "GET",
      headers: (init?.headers ?? {}) as Record<string, string>,
      body: init?.body ? JSON.parse(String(init.body)) : undefined,
    });
    const { status = 200, body } = handler(url, init);
    return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
  return calls;
}

export function ruleProposal(overrides: Partial<RuleProposal> = {}): RuleProposal {
  return {
    id: 3,
    repo: "acme/sandbox",
    area: "reservations",
    text: "Use DateTimeOffset for reservation times",
    source: "remember",
    source_run_id: "R-0001",
    proposed_by: "github:alice",
    status: "drafted",
    draft: {
      is_rule: true,
      title: "Store reservation times as DateTimeOffset",
      bullets: ["Use DateTimeOffset; never DateTime."],
      why: "",
      area: "reservations",
      applies_to: [],
      duplicate_of: null,
      reason: "lasting convention",
    },
    rule_markdown: "## Store reservation times as DateTimeOffset\n- Use DateTimeOffset; never DateTime.\n- Status: active",
    draft_attempts: 1,
    last_error: null,
    decided_by: null,
    decided_at: null,
    decision_note: null,
    eval_result: null,
    pr_number: null,
    pr_url: null,
    pr_branch: null,
    created_at: "2026-12-08T09:00:00Z",
    updated_at: "2026-12-08T09:01:00Z",
    can_approve: true,
    approve_blocked: null,
    ...overrides,
  };
}
