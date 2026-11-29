import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { Auth, Principal } from "./auth";
import { Standalone } from "./Standalone";
import { ACTIVE, ADA, HELLO, WORD_PICKER } from "./test/fixtures";
import { mockApi, neverAnswers, refusal } from "./test/render";

const OTHER = {
  ...ACTIVE,
  id: "0ddddddd-0000-4000-8000-000000000002",
  root_id: "0ddddddd-0000-4000-8000-000000000002",
};

function routes() {
  const shared: Record<string, unknown> = {
    "/events/latest": { sequence: 0 },
    "/events": () => neverAnswers(),
    "/flows": { flows: [HELLO] },
    "/runs?root_only=true&limit=6": { runs: [] },
    "/runs?root_only=true&limit=50": { runs: [ACTIVE] },
    "/flows/hello": HELLO,
    "/flows/hello/versions": { versions: [HELLO] },
    "/flows/hello/versions/0.1.0": HELLO,
    "/flows/word_picker": WORD_PICKER,
    "/flows/word_picker/versions": { versions: [WORD_PICKER] },
    [`/flows/word_picker/versions/${WORD_PICKER.version}`]: WORD_PICKER,
  };
  for (const run of [ACTIVE, OTHER]) {
    shared[`/runs/${run.id}`] = run;
    shared[`/runs/${run.id}/tasks`] = { tasks: [] };
    shared[`/runs/${run.id}/sub-runs`] = { runs: [] };
  }
  return shared;
}

/** oneberth-access's page helper, standing in: who is signed in, and spies. */
function authOf(principal: Principal | null): Auth {
  return {
    session: vi.fn(async () => ({ principal })),
    signIn: vi.fn(),
    signOut: vi.fn(async () => {}),
  };
}

afterEach(() => {
  history.replaceState(null, "", "/");
});

describe("neorc's page", () => {
  it("asks a person who is not signed in to sign in, with the page helper", async () => {
    const api = mockApi(routes());
    const auth = authOf(null);

    render(<Standalone auth={auth} />);
    fireEvent.click(await screen.findByRole("button", { name: "Sign in" }));

    expect(auth.signIn).toHaveBeenCalledOnce();
    expect(screen.queryByRole("navigation", { name: "Main" })).not.toBeInTheDocument();
    expect(api.calls).toEqual([]);
  });

  it("names the person signed in, who signs out with the page helper", async () => {
    mockApi(routes());
    const auth = authOf(ADA);
    location.hash = "#/runs";

    render(<Standalone auth={auth} />);
    const sidebar = await screen.findByRole("complementary", { name: "Sidebar" });
    expect(within(sidebar).getByText("Ada Lovelace")).toBeInTheDocument();
    fireEvent.click(within(sidebar).getByRole("button", { name: "Sign out" }));

    expect(auth.signOut).toHaveBeenCalledOnce();
  });

  it("says so when it cannot ask who is signed in", async () => {
    const auth = authOf(null);
    auth.session = vi.fn(async () => {
      throw new Error("/auth/session answered 503");
    });

    render(<Standalone auth={auth} />);

    expect(await screen.findByRole("alert")).toHaveTextContent("answered 503");
  });

  it("leaves a half-confirmed cancellation behind when moving to another run", async () => {
    mockApi(routes());
    location.hash = `#/runs/${ACTIVE.id}`;

    render(<Standalone auth={authOf(ADA)} />);
    fireEvent.click(await screen.findByRole("button", { name: "Cancel run" }));
    expect(screen.getByRole("button", { name: "Cancel it" })).toBeInTheDocument();

    location.hash = `#/runs/${OTHER.id}`;
    dispatchEvent(new HashChangeEvent("hashchange"));

    expect(await screen.findByRole("button", { name: "Cancel run" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cancel it" })).not.toBeInTheDocument();
  });

  it("says where an unknown address leads", async () => {
    mockApi(routes());
    location.hash = "#/nowhere";

    render(<Standalone auth={authOf(ADA)} />);

    expect(await screen.findByRole("alert")).toHaveTextContent("Nothing at #/nowhere");
  });

  it("moves on the hash: its links and its navigate change the route", async () => {
    mockApi(routes());
    location.hash = "#/runs";

    render(<Standalone auth={authOf(ADA)} />);
    const main = await screen.findByRole("navigation", { name: "Main" });
    expect(within(main).getByRole("link", { name: "Flows" })).toHaveAttribute("href", "#/flows");
    const filters = await screen.findByRole("form", { name: "Filters" });
    fireEvent.change(within(filters).getByLabelText(/Status/), { target: { value: "failed" } });

    await waitFor(() => expect(location.hash).toBe("#/runs?status=failed"));
    expect(within(filters).getByLabelText(/Status/)).toHaveValue("failed");
  });

  it("asks to sign in again when the manager refuses the session of an open page", async () => {
    mockApi({
      ...routes(),
      [`/runs/${ACTIVE.id}/cancel`]: refusal(401, "Unauthenticated", "sign in first"),
    });
    location.hash = `#/runs/${ACTIVE.id}`;

    render(<Standalone auth={authOf(ADA)} />);
    fireEvent.click(await screen.findByRole("button", { name: "Cancel run" }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel it" }));

    expect(await screen.findByRole("button", { name: "Sign in" })).toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Main" })).not.toBeInTheDocument();
  });
});
