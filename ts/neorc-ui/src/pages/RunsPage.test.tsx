import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { PAGE_SIZE, type Run } from "../api";
import { parseRoute, useHashRoute } from "../router";
import { ACTIVE, CANCELLED, HELLO, SUCCEEDED, WORD_PICKER } from "../test/fixtures";
import { mockApi, renderWithClient } from "../test/render";
import { RunsPage } from "./RunsPage";

const FLOWS = { flows: [HELLO, WORD_PICKER] };

/** The Runs page of the address, as the application shows it. */
function AtTheAddress() {
  const route = parseRoute(useHashRoute());
  if (route.name !== "runs") return <p>Another page</p>;
  return <RunsPage flow={route.flow} status={route.status} tags={route.tags} />;
}

describe("RunsPage", () => {
  it("lists runs newest first with their status and times", async () => {
    mockApi({
      "/flows": FLOWS,
      "/runs?root_only=true&limit=50": { runs: [ACTIVE, SUCCEEDED] },
    });

    renderWithClient(<RunsPage />);

    const rows = await screen.findAllByRole("row");
    expect(rows).toHaveLength(3);
    expect(rows[1]).toHaveTextContent("hello");
    expect(rows[1]?.querySelector("[data-status]")).toHaveAttribute(
      "data-status",
      "active",
    );
    expect(rows[2]).toHaveTextContent("word_picker");
    expect(rows[2]).toHaveTextContent("2.5 s");
    expect(screen.getByRole("link", { name: "word_picker 5f3a1c2e" })).toHaveAttribute(
      "href",
      `#/runs/${SUCCEEDED.id}`,
    );
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("filters by flow and status through the address", async () => {
    const api = mockApi({
      "/flows": FLOWS,
      "/runs?flow=hello&status=cancelled&root_only=true&limit=50": {
        runs: [CANCELLED],
      },
    });

    renderWithClient(<RunsPage flow="hello" status="cancelled" />);

    await screen.findByText("cancelled");
    await screen.findByRole("option", { name: "hello" });
    expect(screen.getByLabelText(/Flow/)).toHaveValue("hello");
    expect(screen.getByLabelText(/Status/)).toHaveValue("cancelled");
    expect(api.calls.map((call) => call.url.pathname + call.url.search)).toContain(
      "/neorc/runs?flow=hello&status=cancelled&root_only=true&limit=50",
    );

    fireEvent.change(screen.getByLabelText(/Status/), { target: { value: "" } });
    expect(location.hash).toBe("#/runs?flow=hello");
  });

  it("shows each run's tags, and filters by tag through the address", async () => {
    const tagged = "/runs?flow=word_picker&tag=project%3Aweb&root_only=true&limit=50";
    const api = mockApi({ "/flows": FLOWS, [tagged]: { runs: [SUCCEEDED] } });

    renderWithClient(<RunsPage flow="word_picker" tags={["project:web"]} />);

    const tag = await screen.findByRole("link", { name: "team/payments" });
    expect(api.calls.map((call) => call.url.pathname + call.url.search)).toContain(
      `/neorc${tagged}`,
    );
    expect(screen.getByLabelText(/Tag/)).toHaveValue("project:web");
    expect(screen.getByText(/1 run of word_picker, tagged project:web/)).toBeInTheDocument();
    // A run's tag narrows the listing shown.
    expect(tag).toHaveAttribute(
      "href",
      "#/runs?flow=word_picker&tag=project%3Aweb&tag=team%2Fpayments",
    );

    fireEvent.change(screen.getByLabelText(/Tag/), { target: { value: "not a/tag, ?" } });
    fireEvent.submit(screen.getByRole("form", { name: "Filters" }));
    expect(screen.getByRole("alert")).toHaveTextContent("? is not a tag");
    expect(location.hash).not.toContain("tag=");

    fireEvent.change(screen.getByLabelText(/Tag/), { target: { value: "urgent project:api" } });
    fireEvent.submit(screen.getByRole("form", { name: "Filters" }));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(location.hash).toBe("#/runs?flow=word_picker&tag=urgent&tag=project%3Aapi");

    fireEvent.change(screen.getByLabelText(/Tag/), { target: { value: "" } });
    expect(location.hash).toBe("#/runs?flow=word_picker");
  });

  it("keeps the Tag field, its focus and what is typed while the listing changes", async () => {
    mockApi({ "/flows": FLOWS, "/runs": { runs: [SUCCEEDED] } });
    location.hash = "#/runs?tag=project%3Aweb";

    renderWithClient(<AtTheAddress />);

    const field = await screen.findByLabelText(/Tag/);
    const shown = () => screen.getByLabelText(/Tag/);
    await screen.findByRole("link", { name: "team/payments" });
    expect(field).toHaveValue("project:web");
    field.focus();

    // Emptied, the listing holds every run again, under the same field.
    fireEvent.change(field, { target: { value: "" } });
    await waitFor(() => expect(location.hash).toBe("#/runs"));
    await screen.findByText(/1 run, newest first/);
    expect(shown()).toBe(field);
    expect(field).toHaveFocus();

    // Typed and not entered, it is no filter yet: leaving the field lists nothing new.
    fireEvent.change(field, { target: { value: "project:api" } });
    fireEvent.blur(field);
    expect(location.hash).toBe("#/runs");

    fireEvent.submit(screen.getByRole("form", { name: "Filters" }));
    await waitFor(() => expect(location.hash).toBe("#/runs?tag=project%3Aapi"));
    await screen.findByText(/tagged project:api/);
    expect(shown()).toBe(field);
    expect(field).toHaveValue("project:api");

    // A link or the back button: the field shows the tags of the address.
    fireEvent.click(screen.getByRole("link", { name: "team/payments" }));
    await waitFor(() => expect(field).toHaveValue("project:api team/payments"));
    expect(shown()).toBe(field);
  });

  it("keeps what is typed right after Enter, before the page hears of the address", async () => {
    mockApi({ "/flows": FLOWS, "/runs": { runs: [SUCCEEDED] } });
    location.hash = "#/runs";

    renderWithClient(<AtTheAddress />);

    const field = await screen.findByLabelText(/Tag/);
    await screen.findByText(/1 run, newest first/);

    // The address changes at once, its hashchange comes later: what is typed
    // in between is not undone by it.
    fireEvent.change(field, { target: { value: "project:web" } });
    fireEvent.submit(screen.getByRole("form", { name: "Filters" }));
    fireEvent.change(field, { target: { value: "project:api" } });
    await screen.findByText(/tagged project:web/);
    expect(field).toHaveValue("project:api");
  });

  it("says when no run has the tags", async () => {
    mockApi({
      "/flows": FLOWS,
      "/runs?tag=project%3Anone&root_only=true&limit=50": { runs: [] },
    });

    renderWithClient(<RunsPage tags={["project:none"]} />);

    expect(await screen.findByText("No runs tagged project:none.")).toBeInTheDocument();
  });

  it("pages with the last run as the cursor", async () => {
    const page: Run[] = Array.from({ length: PAGE_SIZE }, (_, index) => ({
      ...ACTIVE,
      id: `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`,
    }));
    const last = page[page.length - 1]?.id;
    mockApi({
      "/flows": FLOWS,
      "/runs?root_only=true&limit=50": { runs: page },
      [`/runs?root_only=true&before=${last}&limit=50`]: { runs: [SUCCEEDED] },
    });

    renderWithClient(<RunsPage />);

    const older = await screen.findByRole("button", { name: "Older runs" });
    fireEvent.click(older);

    await waitFor(() =>
      expect(screen.getAllByRole("row")).toHaveLength(PAGE_SIZE + 2),
    );
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("says when there are no runs", async () => {
    mockApi({ "/flows": FLOWS, "/runs?root_only=true&limit=50": { runs: [] } });

    renderWithClient(<RunsPage />);

    expect(await screen.findByText("No runs yet.")).toBeInTheDocument();
  });
});
