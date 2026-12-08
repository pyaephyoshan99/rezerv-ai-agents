import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { parseRoute } from "./App";
import { ApprovalCard } from "./Approvals";
import { safeHref } from "./format";
import { KillSwitch } from "./KillSwitch";
import { RuleCard } from "./Rules";
import { RunDetail } from "./RunDetail";
import { Runs } from "./Runs";
import { approval, mockFetch, ruleProposal, runSummary } from "./test-fixtures";

afterEach(cleanup);

const decided = (status: string, rule: number | null = null) => ({
  body: { run: runSummary({ status }), rule_proposal_id: rule },
});

describe("approvals", () => {
  it("approve sends a JSON POST with the Console header", async () => {
    const calls = mockFetch(() => decided("Testing & coding"));
    const onDone = vi.fn();
    render(<ApprovalCard item={approval()} onDone={onDone} />);
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await screen.findByText("Done: R-0001 is now Testing & coding.");
    expect(calls).toHaveLength(1);
    expect(calls[0]).toMatchObject({
      url: "/api/console/runs/R-0001/approve",
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Rezerv-Console": "1" },
      body: {},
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
      body: { feedback: "Use DateTimeOffset.", rule: "Use DateTimeOffset." },
    });
  });

  it("request changes without saving a rule sends no rule", async () => {
    const calls = mockFetch(() => decided("Planning"));
    render(<ApprovalCard item={approval()} onDone={() => undefined} />);
    fireEvent.click(screen.getByRole("button", { name: "Request changes" }));
    fireEvent.change(screen.getByLabelText("What should the Planner change?"), { target: { value: "x" } });
    fireEvent.click(screen.getByRole("button", { name: "Send to Planner" }));
    await screen.findByText(/is now Planning/);
    expect(calls[0]?.body).toEqual({ feedback: "x", rule: null });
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
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect((await screen.findByRole("alert")).textContent).toContain("not waiting for plan approval");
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

describe("kill switch", () => {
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
