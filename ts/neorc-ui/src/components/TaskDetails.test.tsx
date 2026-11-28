import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { formatTime } from "../format";
import { SPLIT } from "../test/fixtures";
import { TaskDetails } from "./TaskDetails";

describe("TaskDetails", () => {
  it("shows the attempts alone for a task that runs once", () => {
    render(<TaskDetails task={SPLIT} open />);

    expect(screen.getByText("Attempts").nextElementSibling).toHaveTextContent(
      /^1$/,
    );
    expect(screen.queryByText("Retry at")).not.toBeInTheDocument();
  });

  it("shows the attempts out of the maximum, and when a waiting task retries", () => {
    const retryAt = "2026-09-13T10:00:05+00:00";
    render(
      <TaskDetails
        task={{
          ...SPLIT,
          status: "pending",
          attempts: 2,
          max_attempts: 4,
          retry_delay: 1,
          retry_at: retryAt,
          error: "RuntimeError: flaky",
          finished_at: null,
        }}
        open
      />,
    );

    expect(screen.getByText("Attempts").nextElementSibling).toHaveTextContent(
      "2 of 4",
    );
    expect(screen.getByText("Retry at").nextElementSibling).toHaveTextContent(
      formatTime(retryAt),
    );
  });
});
