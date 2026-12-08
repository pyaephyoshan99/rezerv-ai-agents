import type { Approval, RunSummary } from "./types";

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
