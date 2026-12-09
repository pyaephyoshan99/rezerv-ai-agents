import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";

import { parseRoute, Sidebar } from "./App";
import { ApprovalCard, Approvals } from "./Approvals";
import { PageHeader } from "./components";
import { ago, safeHref } from "./format";
import { KillSwitch } from "./KillSwitch";
import { RuleCard } from "./Rules";
import { RunDetail } from "./RunDetail";
import { Runs } from "./Runs";
import { approval, mockFetch, ruleProposal, runSummary } from "./test-fixtures";
import type { Approval } from "./types";
import type { Polled } from "./usePolling";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

function polled<T>(data: T | null, extra: Partial<Polled<T>> = {}): Polled<T> {
  return { data, error: null, updatedAt: new Date(), reload: vi.fn(async () => undefined), ...extra };
}

const QUEUE = [
  approval({ id: "R-0042", title: "Bookings crossing midnight fail", repo: "rezerv-backend" }),
  approval({ id: "R-0041", title: "Show venue opening hours", repo: "rezerv-backend", risk: "low" }),
];

const decided = (status: string, rule: number | null = null) => ({
  body: { run: runSummary({ status }), rule_proposal_id: rule },
});

describe("approvals", () => {
  it("approve sends a JSON POST with the Console header", async () => {
    const calls = mockFetch(() => decided("Testing & coding"));
    const onDone = vi.fn();
    render(<ApprovalCard item={approval()} onDone={onDone} />);
    fireEvent.click(screen.getByRole("button", { name: "Approve plan" }));
    await screen.findByText("Done: R-0001 is now Testing & coding.");
    expect(calls).toHaveLength(1);
    expect(calls[0]).toMatchObject({
      url: "/api/console/runs/R-0001/approve",
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Rezerv-Console": "1" },
      body: { plan_version: 1 },
    });
    expect(onDone).toHaveBeenCalled();
  });

  it("request changes sends feedback and the rule to save", async () => {
    const calls = mockFetch(() => decided("Planning", 7));
    render(<ApprovalCard item={approval()} onDone={() => undefined} />);
    fireEvent.click(screen.getByRole("button", { name: "Request changes" }));
    const send = screen.getByRole("button", { name: "Send to Planner" });
    expect((send as HTMLButtonElement).disabled).toBe(true); // feedback is required
    fireEvent.change(screen.getByLabelText("What should the Planner change?"), {
      target: { value: "Use DateTimeOffset." },
    });
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(send);
    await screen.findByText("Done: R-0001 is now Planning. Rule proposal #7 saved.");
    expect(calls[0]).toMatchObject({
      url: "/api/console/runs/R-0001/revise",
      body: { plan_version: 1, feedback: "Use DateTimeOffset.", rule: "Use DateTimeOffset." },
    });
  });

  it("request changes without saving a rule sends no rule", async () => {
    const calls = mockFetch(() => decided("Planning"));
    render(<ApprovalCard item={approval()} onDone={() => undefined} />);
    fireEvent.click(screen.getByRole("button", { name: "Request changes" }));
    fireEvent.change(screen.getByLabelText("What should the Planner change?"), { target: { value: "x" } });
    fireEvent.click(screen.getByRole("button", { name: "Send to Planner" }));
    await screen.findByText(/is now Planning/);
    expect(calls[0]?.body).toEqual({ plan_version: 1, feedback: "x", rule: null });
  });

  it("cancel needs a confirmation", async () => {
    const calls = mockFetch(() => decided("Cancelled"));
    render(<ApprovalCard item={approval()} onDone={() => undefined} />);
    fireEvent.click(screen.getByRole("button", { name: "Cancel run" }));
    expect(calls).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Yes, cancel the run" }));
    await screen.findByText("Done: R-0001 is now Cancelled.");
    expect(calls[0]?.url).toBe("/api/console/runs/R-0001/stop");
  });

  it("shows the server's refusal", async () => {
    mockFetch(() => ({ status: 409, body: { detail: "R-0001 is APPROVED, not waiting for plan approval" } }));
    render(<ApprovalCard item={approval()} onDone={() => undefined} />);
    fireEvent.click(screen.getByRole("button", { name: "Approve plan" }));
    expect((await screen.findByRole("alert")).textContent).toContain("not waiting for plan approval");
  });

  it("a refused decision reloads the queue so the newer plan shows", async () => {
    mockFetch(() => ({ status: 409, body: { detail: "R-0001 now has plan v2, not v1: review v2 and decide again" } }));
    const onRefused = vi.fn();
    render(<ApprovalCard item={approval()} onDone={() => undefined} onRefused={onRefused} />);
    fireEvent.click(screen.getByRole("button", { name: "Approve plan" }));
    expect((await screen.findByRole("alert")).textContent).toContain("now has plan v2");
    expect(onRefused).toHaveBeenCalled();
  });

  it("says so when the plan changes while it is open", () => {
    const first = approval();
    const { rerender } = render(<ApprovalCard item={first} onDone={() => undefined} />);
    expect(screen.queryByText(/changed to v2/)).toBeNull();
    const second = approval();
    if (second.plan) second.plan = { ...second.plan, version: 2 };
    rerender(<ApprovalCard item={second} onDone={() => undefined} />);
    expect(screen.getByText("This plan changed to v2 while you had it open. Read it again before you decide.")).toBeTruthy();
    expect(screen.getByText("Plan v2")).toBeTruthy();
  });

  it("shows the changes that produced a revised plan", () => {
    const item = { ...approval(), requested_changes: "Also cover 23:00 to 00:00." };
    if (item.plan) item.plan = { ...item.plan, version: 2 };
    render(<ApprovalCard item={item} onDone={() => undefined} />);
    expect(screen.getByText("Changes requested for this version")).toBeTruthy();
    expect(screen.getByText("Also cover 23:00 to 00:00.")).toBeTruthy();
  });

  it("shows no requested changes for a first plan", () => {
    render(<ApprovalCard item={approval()} onDone={() => undefined} />);
    expect(screen.queryByText("Changes requested for this version")).toBeNull();
  });

  it("renders task and plan text as text, never as HTML", () => {
    const item = approval({ title: '<img src=x onerror="alert(1)">' });
    if (item.plan) item.plan.plan = { ...item.plan.plan, summary: "<script>alert(1)</script>" };
    const { container } = render(<ApprovalCard item={item} onDone={() => undefined} />);
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    expect(screen.getByText("<script>alert(1)</script>")).toBeTruthy();
  });
});

describe("approvals page", () => {
  it("lists the queue with its count and shows the first plan", () => {
    render(<Approvals poll={polled(QUEUE)} />);
    const queue = screen.getByRole("region", { name: /Review queue/ });
    expect(within(queue).getByText("2")).toBeTruthy();
    const items = within(queue).getAllByRole("link");
    expect(items.map((a) => a.getAttribute("href"))).toEqual(["#/approvals/R-0042", "#/approvals/R-0041"]);
    expect(items[0]?.getAttribute("aria-current")).toBe("true");
    const plan = screen.getByRole("article", { name: "Approval R-0042" });
    expect(within(plan).getByRole("heading", { name: "Bookings crossing midnight fail" })).toBeTruthy();
    expect(within(plan).getByText("Plan v1")).toBeTruthy();
    expect(within(plan).getByText("Medium risk")).toBeTruthy();
    expect(within(plan).getByRole("link", { name: /Open Asana task/ }).getAttribute("href")).toBe(
      "https://app.asana.com/0/0/5001",
    );
  });

  it("shows the run named in the address", () => {
    render(<Approvals poll={polled(QUEUE)} selectedId="R-0041" />);
    expect(screen.getByRole("article", { name: "Approval R-0041" })).toBeTruthy();
    expect(screen.getByText("Low risk")).toBeTruthy();
    const current = screen.getAllByRole("link").find((a) => a.getAttribute("aria-current") === "true");
    expect(current?.getAttribute("href")).toBe("#/approvals/R-0041");
  });

  it("says when the linked run is no longer waiting", () => {
    render(<Approvals poll={polled(QUEUE)} selectedId="R-0007" />);
    expect(screen.getByText("R-0007 is no longer waiting for approval.")).toBeTruthy();
    expect(screen.getByRole("article", { name: "Approval R-0042" })).toBeTruthy();
  });

  it("an empty queue says so", () => {
    render(<Approvals poll={polled<Approval[]>([])} />);
    expect(screen.getByText("No plans are waiting for approval.")).toBeTruthy();
    expect(screen.queryByRole("article")).toBeNull();
  });

  it("after a decision the page announces it and reloads the queue", async () => {
    mockFetch(() => decided("Testing & coding"));
    const poll = polled(QUEUE);
    render(<Approvals poll={poll} />);
    fireEvent.click(screen.getByRole("button", { name: "Approve plan" }));
    const status = await screen.findAllByText("Done: R-0042 is now Testing & coding.");
    expect(status.some((el) => el.getAttribute("role") === "status")).toBe(true);
    expect(poll.reload).toHaveBeenCalled();
  });

  it("risks stay visible; the rest of the plan is one click away", () => {
    const item = approval();
    if (item.plan) item.plan.plan = { ...item.plan.plan, risks: ["Callers relied on the exception."] };
    render(<ApprovalCard item={item} onDone={() => undefined} />);
    expect(screen.getByRole("heading", { name: "Risks" })).toBeTruthy();
    expect(screen.getByText("Callers relied on the exception.")).toBeTruthy();
    const more = screen.getByText("More plan details").closest("details");
    expect(more?.open).toBe(false);
    expect(within(more as HTMLElement).getByText("src/Booking.cs")).toBeTruthy();
  });

  it("numbered steps with their files, and acceptance criteria", () => {
    const item = approval();
    if (item.plan) {
      item.plan.plan = {
        ...item.plan.plan,
        steps: [
          { id: 1, description: "Add a regression test", files: ["tests/BookingTests.cs"] },
          { id: 2, description: "Roll the end date over midnight", files: [] },
        ],
      };
    }
    const { container } = render(<ApprovalCard item={item} onDone={() => undefined} />);
    const steps = [...container.querySelectorAll("ol.steps > li")].map((li) => li.textContent);
    expect(steps).toEqual(["1Add a regression testtests/BookingTests.cs", "2Roll the end date over midnight"]);
    const criteria = screen.getByRole("heading", { name: "Acceptance criteria" }).parentElement as HTMLElement;
    expect(within(criteria).getByText("23:00 to 01:00 is accepted")).toBeTruthy();
    expect(within(criteria).getByText("AC1")).toBeTruthy();
  });
});

describe("page header", () => {
  it("Refresh reloads and the age of the data is shown", () => {
    const poll = polled([1]);
    render(<PageHeader title="Runs" poll={poll} />);
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(poll.reload).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Updated just now")).toBeTruthy();
  });

  it("a failed refresh is a visible warning, not a silent stale page", () => {
    const poll = polled([1], { error: "Service Unavailable", updatedAt: new Date(Date.now() - 60_000) });
    render(<PageHeader title="Runs" poll={poll} />);
    expect(screen.getByRole("alert").textContent).toContain("Couldn’t refresh: Service Unavailable");
    expect(screen.getByText("Updated 1 min ago")).toBeTruthy();
  });

  it("ago", () => {
    const now = new Date("2026-12-08T10:00:00Z");
    expect(ago(null, now)).toBe("never");
    expect(ago(new Date("2026-12-08T09:59:55Z"), now)).toBe("just now");
    expect(ago(new Date("2026-12-08T09:59:35Z"), now)).toBe("25s ago");
    expect(ago(new Date("2026-12-08T09:57:00Z"), now)).toBe("3 min ago");
  });
});

describe("sidebar", () => {
  it("shows the approvals count and marks the current page", () => {
    mockFetch(() => ({ body: { on: false, changed_by: null, changed_at: null } }));
    render(<Sidebar route={{ page: "run", id: "R-0001" }} approvals={polled(QUEUE)} actor="console:alice" />);
    const nav = screen.getByRole("navigation", { name: "Main" });
    expect(within(nav).getByLabelText("2 waiting")).toBeTruthy();
    expect(within(nav).getByRole("link", { name: /Runs/ }).getAttribute("aria-current")).toBe("page");
    expect(within(nav).getByRole("link", { name: /Approvals/ }).getAttribute("aria-current")).toBeNull();
    expect(screen.getByText(/acting as console:alice/)).toBeTruthy();
  });

  it("no count badge when nothing is waiting", () => {
    mockFetch(() => ({ body: { on: false, changed_by: null, changed_at: null } }));
    render(<Sidebar route={{ page: "approvals" }} approvals={polled<Approval[]>([])} actor="" />);
    expect(screen.queryByLabelText(/waiting/)).toBeNull();
  });
});

describe("kill switch", () => {
  it("shows a change made elsewhere at the next refresh", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let on = false;
    mockFetch(() => ({ body: { on, changed_by: on ? "cli:ops" : null, changed_at: null } }));
    render(<KillSwitch />);
    await screen.findByRole("button", { name: "Kill switch" });
    on = true; // turned on from the CLI
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(await screen.findByText("Kill switch ON")).toBeTruthy();
  });

  it("turning it on needs a confirmation", async () => {
    const calls = mockFetch((_url, init) =>
      init?.method === "POST"
        ? { body: { on: true, changed_by: "console:alice", changed_at: "2026-12-08T10:00:00Z" } }
        : { body: { on: false, changed_by: null, changed_at: null } },
    );
    render(<KillSwitch />);
    fireEvent.click(await screen.findByRole("button", { name: "Kill switch" }));
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Yes, stop everything" }));
    await screen.findByText("Kill switch ON");
    expect(calls.at(-1)).toMatchObject({ url: "/api/console/kill-switch", body: { on: true } });
  });

  it("can be turned off", async () => {
    const calls = mockFetch((_url, init) =>
      init?.method === "POST"
        ? { body: { on: false, changed_by: "console:alice", changed_at: null } }
        : { body: { on: true, changed_by: "console:bob", changed_at: null } },
    );
    render(<KillSwitch />);
    fireEvent.click(await screen.findByRole("button", { name: "Turn off" }));
    await screen.findByRole("button", { name: "Kill switch" });
    expect(calls.at(-1)?.body).toEqual({ on: false });
  });
});

describe("runs", () => {
  it("lists runs with stage, owner and cost", async () => {
    mockFetch(() => ({ body: { runs: [runSummary({ state: "CODING", status: "Testing & coding" })] } }));
    render(<Runs />);
    expect((await screen.findByRole("link", { name: "R-0001" })).getAttribute("href")).toBe("#/runs/R-0001");
    expect(screen.getByText("Testing & coding")).toBeTruthy();
    expect(screen.getByText("asana:2001")).toBeTruthy();
    expect(screen.getByText("$0.1234")).toBeTruthy();
  });

  it("labels runs started by an eval", async () => {
    mockFetch(() => ({
      body: { runs: [runSummary({ id: "R-0002", owner: "eval:E-20261208-090000" }), runSummary()] },
    }));
    render(<Runs />);
    await screen.findByText("eval:E-20261208-090000");
    expect(screen.getAllByText("eval")).toHaveLength(1);
  });

  it("run detail shows the timeline and cost per stage, and no unsafe links", async () => {
    mockFetch(() => ({
      body: {
        run: runSummary({ state: "PR_OPEN", status: "PR open", pr_number: 42, pr_url: "javascript:alert(1)" }),
        task: { title: "t", description: "Steps:\n1. book 23:00-01:00", task_type: "bug", source: "asana:5001" },
        branch: "agent/R-0001-x",
        events: [
          { from_state: null, to_state: "RECEIVED", actor: "asana:2001", reason: "submitted", created_at: "2026-12-08T09:00:00Z" },
          { from_state: "AWAITING_APPROVAL", to_state: "APPROVED", actor: "console:alice", reason: "plan v1 approved", created_at: "2026-12-08T09:10:00Z" },
        ],
        stages: [],
        plans: [],
        cost_by_stage: { planning: 0.1, coding: 0.3 },
        calls: [],
      },
    }));
    const { container } = render(<RunDetail runId="R-0001" />);
    expect(await screen.findByText("plan v1 approved")).toBeTruthy();
    expect(screen.getByText("console:alice")).toBeTruthy();
    expect(screen.getByText("planning")).toBeTruthy();
    expect(screen.getByText("#42").closest("a")).toBeNull(); // javascript: URL is not made a link
    expect(container.querySelector('a[href^="javascript"]')).toBeNull();
  });
});

describe("helpers", () => {
  it("routes", () => {
    expect(parseRoute("#/runs/R-0012")).toEqual({ page: "run", id: "R-0012" });
    expect(parseRoute("#/runs")).toEqual({ page: "runs" });
    expect(parseRoute("#/rules")).toEqual({ page: "rules" });
    expect(parseRoute("")).toEqual({ page: "approvals" });
    expect(parseRoute("#/runs/<script>")).toEqual({ page: "approvals" });
    expect(parseRoute("#/approvals")).toEqual({ page: "approvals" });
    expect(parseRoute("#/approvals/R-0042")).toEqual({ page: "approvals", id: "R-0042" });
    expect(parseRoute("#/approvals/<b>")).toEqual({ page: "approvals" });
  });

  it("only http(s) links", () => {
    expect(safeHref("https://github.com/a/b/pull/1")).toBe("https://github.com/a/b/pull/1");
    expect(safeHref("javascript:alert(1)")).toBeNull();
    expect(safeHref("data:text/html,x")).toBeNull();
    expect(safeHref("file:///etc/passwd")).toBeNull();
    expect(safeHref(null)).toBeNull();
  });
});

describe("rules", () => {
  it("approving a drafted rule posts to the rules API", async () => {
    const calls = mockFetch(() => ({ body: ruleProposal({ status: "approved", can_approve: false }) }));
    const onDone = vi.fn();
    render(<RuleCard rule={ruleProposal()} onDone={onDone} />);
    expect(screen.getByText(/- Status: active/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Approve and open PR" }));
    await screen.findByText("Done: rule proposal #3 is now approved: opening pr.");
    expect(calls[0]).toMatchObject({
      url: "/api/console/rules/3/approve",
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Rezerv-Console": "1" },
      body: {},
    });
    expect(onDone).toHaveBeenCalled();
  });

  it("the proposer sees why they cannot approve", () => {
    mockFetch(() => ({ body: {} }));
    const blocked = "you proposed this rule: another pilot member must approve it";
    render(<RuleCard rule={ruleProposal({ can_approve: false, approve_blocked: blocked })} onDone={() => undefined} />);
    const approve = screen.getByRole("button", { name: "Approve and open PR" }) as HTMLButtonElement;
    expect(approve.disabled).toBe(true);
    expect(screen.getByText(blocked)).toBeTruthy();
  });

  it("reject sends the note", async () => {
    const calls = mockFetch(() => ({ body: ruleProposal({ status: "rejected" }) }));
    render(<RuleCard rule={ruleProposal()} onDone={() => undefined} />);
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    fireEvent.change(screen.getByLabelText("Why not? (optional)"), { target: { value: "too vague" } });
    fireEvent.click(screen.getByRole("button", { name: "Reject proposal" }));
    await screen.findByText("Done: rule proposal #3 is now rejected.");
    expect(calls[0]).toMatchObject({ url: "/api/console/rules/3/reject", body: { note: "too vague" } });
  });

  it("shows duplicates, non-rules and PR links; untrusted text stays text", () => {
    mockFetch(() => ({ body: {} }));
    const draft = { ...ruleProposal().draft!, duplicate_of: "Keep changes small" };
    render(
      <RuleCard
        rule={ruleProposal({
          status: "pr_open",
          draft,
          text: "<img src=x onerror=alert(1)>",
          pr_number: 12,
          pr_url: "javascript:alert(1)",
          can_approve: false,
        })}
        onDone={() => undefined}
      />,
    );
    expect(screen.getByRole("note").textContent).toContain("Keep changes small");
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeTruthy();
    expect(document.querySelector("img")).toBeNull();
    expect(screen.getByText("Rules PR #12").closest("a")).toBeNull(); // unsafe link is not a link
    expect(screen.queryByRole("button")).toBeNull(); // no actions once the PR is open
  });

  it("a non-rule can only be rejected", () => {
    mockFetch(() => ({ body: {} }));
    const draft = { ...ruleProposal().draft!, is_rule: false, reason: "a one-off rename" };
    render(
      <RuleCard
        rule={ruleProposal({ status: "not_a_rule", draft, rule_markdown: null, can_approve: false })}
        onDone={() => undefined}
      />,
    );
    expect(screen.getByText("a one-off rename")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Approve and open PR" })).toBeNull();
    expect(screen.getByRole("button", { name: "Reject" })).toBeTruthy();
  });
});
