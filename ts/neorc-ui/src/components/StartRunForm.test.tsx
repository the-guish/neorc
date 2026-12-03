import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { Flow } from "../api";
import { SUCCEEDED, WORD_PICKER } from "../test/fixtures";
import { mockApi, refusal, renderWithClient } from "../test/render";
import { bodyOf, inputsOf, jsonBodyOf, StartRunForm } from "./StartRunForm";

const TYPED: Flow = {
  name: "typed",
  version: "1.0.0",
  content: {
    name: "typed",
    version: "1.0.0",
    inputs: { word: "string", count: "number", loud: "boolean", when: "datetime" },
    steps: { work: { handler: "tasks:work" } },
  },
};

const LISTED: Flow = {
  name: "listed",
  version: "1.0.0",
  content: {
    name: "listed",
    version: "1.0.0",
    inputs: { words: "list[string]", counts: "list[number]", orders: "list[dict]" },
    steps: { work: { handler: "tasks:work" } },
  },
};

describe("StartRunForm", () => {
  it("starts a run with the fields' values as their declared types", async () => {
    let posted: unknown;
    mockApi({
      "/flows/typed/runs": (_url: URL, init?: RequestInit) => {
        posted = JSON.parse(String(init?.body));
        return { ...SUCCEEDED, id: "11111111-2222-4333-8444-555555555555" };
      },
    });

    renderWithClient(<StartRunForm flow={TYPED} />);
    fireEvent.change(screen.getByLabelText(/word/), { target: { value: "hi" } });
    fireEvent.change(screen.getByLabelText(/count/), { target: { value: "2.5" } });
    fireEvent.change(screen.getByLabelText(/loud/), { target: { value: "true" } });
    fireEvent.change(screen.getByLabelText(/when/), {
      target: { value: "2026-09-13T10:30" },
    });
    fireEvent.change(screen.getByLabelText(/Tags/), {
      target: { value: "project:web, urgent  project:web" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start run" }));

    await waitFor(() =>
      expect(location.hash).toBe("#/runs/11111111-2222-4333-8444-555555555555"),
    );
    expect(posted).toMatchObject({
      inputs: { word: "hi", count: 2.5, loud: true },
      tags: ["project:web", "urgent"],
    });
    const when = (posted as { inputs: { when: { $datetime: string } } }).inputs.when;
    expect(when.$datetime).toMatch(/^2026-09-13T10:30:00[+-]\d\d:\d\d$/);
  });

  it("does not open the run once the reader has left the page", async () => {
    let answer: (run: unknown) => void = () => {};
    mockApi({
      "/flows/word_picker/runs": () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    });

    const view = renderWithClient(<StartRunForm flow={WORD_PICKER} />);
    fireEvent.click(screen.getByRole("button", { name: "Start run" }));
    await screen.findByRole("button", { name: "Starting…" });
    view.unmount();
    answer(SUCCEEDED);
    await new Promise((resolve) => setTimeout(resolve, 20));

    expect(location.hash).toBe("");
  });

  it("shows the manager's refusal next to the form", async () => {
    mockApi({
      "/flows/word_picker/runs": refusal(
        422,
        "InvalidValueError",
        "word_picker: input 'sentence' is not a string: 1",
      ),
    });

    renderWithClient(<StartRunForm flow={WORD_PICKER} />);
    fireEvent.click(screen.getByRole("button", { name: "Start run" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "input 'sentence' is not a string",
    );
    expect(location.hash).toBe("");
  });

  it("refuses what a field cannot send, before asking the manager", () => {
    const api = mockApi({});

    renderWithClient(<StartRunForm flow={TYPED} />);
    fireEvent.change(screen.getByLabelText(/count/), { target: { value: "many" } });
    fireEvent.click(screen.getByRole("button", { name: "Start run" }));

    expect(screen.getByRole("alert")).toHaveTextContent("count needs a number");
    expect(api.calls).toHaveLength(0);

    fireEvent.change(screen.getByLabelText(/count/), { target: { value: "2" } });
    fireEvent.change(screen.getByLabelText(/when/), {
      target: { value: "2026-09-13T10:30" },
    });
    fireEvent.change(screen.getByLabelText(/Tags/), { target: { value: "project web!" } });
    fireEvent.click(screen.getByRole("button", { name: "Start run" }));

    expect(screen.getByRole("alert")).toHaveTextContent("web! is not a tag");
    expect(api.calls).toHaveLength(0);
  });

  it("starts a run with lists written as JSON in their fields", async () => {
    let posted: unknown;
    mockApi({
      "/flows/listed/runs": (_url: URL, init?: RequestInit) => {
        posted = JSON.parse(String(init?.body));
        return SUCCEEDED;
      },
    });

    renderWithClient(<StartRunForm flow={LISTED} />);
    expect(screen.getByLabelText(/words/)).toHaveAttribute(
      "placeholder",
      '["potato", "tomato"]',
    );
    fireEvent.change(screen.getByLabelText(/words/), {
      target: { value: '["potato", "tomato"]' },
    });
    fireEvent.change(screen.getByLabelText(/counts/), { target: { value: "[1, 2.5]" } });
    fireEvent.click(screen.getByRole("button", { name: "Start run" }));
    expect(screen.getByRole("alert")).toHaveTextContent(
      "orders needs a JSON list of objects; write [] for none",
    );
    expect(posted).toBeUndefined();

    fireEvent.change(screen.getByLabelText(/orders/), { target: { value: '{"id": 1}' } });
    fireEvent.click(screen.getByRole("button", { name: "Start run" }));
    expect(screen.getByRole("alert")).toHaveTextContent("orders needs a JSON list of objects");

    fireEvent.change(screen.getByLabelText(/orders/), {
      target: { value: '[{"id": 1, "lines": [{"sku": "a"}]}]' },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start run" }));

    await waitFor(() =>
      expect(posted).toEqual({
        inputs: {
          words: ["potato", "tomato"],
          counts: [1, 2.5],
          orders: [{ id: 1, lines: [{ sku: "a" }] }],
        },
      }),
    );
  });

  it("takes raw JSON for what the fields cannot say", async () => {
    let posted: unknown;
    mockApi({
      "/flows/word_picker/runs": (_url: URL, init?: RequestInit) => {
        posted = JSON.parse(String(init?.body));
        return SUCCEEDED;
      },
    });

    renderWithClient(<StartRunForm flow={WORD_PICKER} />);
    fireEvent.click(screen.getByRole("button", { name: "Edit as JSON" }));
    const editor = screen.getByLabelText("Inputs as JSON");
    fireEvent.change(editor, { target: { value: "[1, 2" } });
    fireEvent.click(screen.getByRole("button", { name: "Start run" }));
    expect(screen.getByRole("alert")).toHaveTextContent("not valid JSON");

    fireEvent.change(editor, { target: { value: '{"sentence": "a b", "extra": [1]}' } });
    fireEvent.click(screen.getByRole("button", { name: "Start run" }));

    await waitFor(() => expect(posted).toEqual({ inputs: { sentence: "a b", extra: [1] } }));
  });
});

describe("the inputs a form builds", () => {
  it("reads the declared inputs, unknown types as strings", () => {
    expect(inputsOf(TYPED.content)).toEqual({
      word: "string",
      count: "number",
      loud: "boolean",
      when: "datetime",
    });
    expect(inputsOf({ inputs: { odd: "list" } })).toEqual({ odd: "string" });
    expect(inputsOf({})).toEqual({});
    expect(inputsOf(null)).toEqual({});
  });

  it("types each value, and names the first that cannot be typed", () => {
    const inputs = inputsOf(TYPED.content);
    expect(
      bodyOf(inputs, { word: "x", count: "3", loud: "false", when: "2026-01-01T00:00" }),
    ).toMatchObject({ inputs: { word: "x", count: 3, loud: false } });
    expect(bodyOf(inputs, { word: "x", count: "", loud: "", when: "" })).toEqual({
      problem: "count needs a number",
    });
    expect(bodyOf(inputs, { word: "x", count: "1", loud: "", when: "" })).toEqual({
      problem: "when needs a date and time",
    });
    expect(jsonBodyOf("[]")).toEqual({ problem: "the inputs must be a JSON object" });
    expect(jsonBodyOf('{"a": 1}')).toEqual({ inputs: { a: 1 } });
  });

  it("reads each list field as a JSON list of the declared items", () => {
    const inputs = inputsOf(LISTED.content);
    expect(inputs).toEqual({
      words: "list[string]",
      counts: "list[number]",
      orders: "list[dict]",
    });
    const values = { words: '["a"]', counts: " [] ", orders: '[{}, {"b": [1]}]' };
    expect(bodyOf(inputs, values)).toEqual({
      inputs: { words: ["a"], counts: [], orders: [{}, { b: [1] }] },
    });
    expect(
      bodyOf(inputs, {
        words: "[]",
        counts: "[2.5, -9007199254740991, 1e20, 100000000000000000000]",
        orders: '[{"a": {"b": 1}}, {"id": -9007199254740991, "s": "9007199254740993, 1e400"}]',
      }),
    ).toEqual({
      inputs: {
        words: [],
        counts: [2.5, -9007199254740991, 1e20, 1e20],
        orders: [{ a: { b: 1 } }, { id: -9007199254740991, s: "9007199254740993, 1e400" }],
      },
    });
    const problems: [Record<string, string>, string][] = [
      [{ words: "" }, "words needs a JSON list of strings; write [] for none"],
      [{ counts: "  \n" }, "counts needs a JSON list of numbers; write [] for none"],
      [{ orders: " " }, "orders needs a JSON list of objects; write [] for none"],
      [{ words: '"a"' }, "words needs a JSON list of strings"],
      [{ words: '["a", 1]' }, "words needs a JSON list of strings"],
      [{ words: "[a]" }, "words needs a JSON list of strings"],
      [{ counts: '["1"]' }, "counts needs a JSON list of numbers"],
      [{ counts: "[true]" }, "counts needs a JSON list of numbers"],
      [{ counts: "[1e400]" }, "counts needs a JSON list of numbers"],
      [{ counts: "[-1e999]" }, "counts needs a JSON list of numbers"],
      [
        { counts: "[1, 2.5e3, -9007199254740993]" },
        "counts: item 2 is too large an integer to send exactly",
      ],
      [{ orders: "[[1]]" }, "orders needs a JSON list of objects"],
      [{ orders: "[null]" }, "orders needs a JSON list of objects"],
      [{ orders: '{"id": 1}' }, "orders needs a JSON list of objects"],
      [
        { orders: '[{"$datetime": "2026-09-13T10:00:00Z"}]' },
        "orders needs a JSON list of objects",
      ],
      [{ orders: '[{"id": 1, "$id": 2}]' }, "orders needs a JSON list of objects"],
      [
        { orders: '[{"id": 1}, {"note": "9007199254740993", "id": 12345678901234567890}]' },
        "orders: a number in item 1 cannot be sent exactly",
      ],
      [
        { orders: '[{"n": "a\\"b,1"}, {}, {"line": {"ids": [1, 9007199254740993]}}]' },
        "orders: a number in item 2 cannot be sent exactly",
      ],
      [{ orders: '[{"amount": 1e400}]' }, "orders: a number in item 0 cannot be sent exactly"],
      [{ orders: '[{"a": [-1e999]}]' }, "orders: a number in item 0 cannot be sent exactly"],
    ];
    const empty = { words: "[]", counts: "[]", orders: "[]" };
    for (const [values, problem] of problems) {
      expect(bodyOf(inputs, { ...empty, ...values })).toEqual({ problem });
    }
  });
});
