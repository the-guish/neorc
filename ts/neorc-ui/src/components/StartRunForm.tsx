import { useMutation } from "@tanstack/react-query";
import { useMemo, useState, type FormEvent } from "react";

import { detailOf } from "../request";
import { tagsOf, type Flow } from "../api";
import { useApi } from "../context";
import { answered, FlowForm, formOf, type Answers } from "../forms";
import { localToIso } from "../format";
import { useNav } from "../router";

const INPUT_TYPES = [
  "string",
  "number",
  "boolean",
  "datetime",
  "list[string]",
  "list[number]",
  "list[dict]",
] as const;
type InputType = (typeof INPUT_TYPES)[number];

/** For each list type, what its items are called, and an example to show. */
const LISTS = {
  "list[string]": { items: "strings", example: '["potato", "tomato"]' },
  "list[number]": { items: "numbers", example: "[1, 2.5]" },
  "list[dict]": { items: "objects", example: '[{"id": 1}]' },
} as const;
type ListType = keyof typeof LISTS;

function isList(type: InputType): type is ListType {
  return type in LISTS;
}

/**
 * A list input's field as its value: a JSON list of the declared items, or
 * `undefined` for what is not one, a blank field included.
 */
function listOf(type: ListType, text: string): unknown[] | undefined {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return undefined;
  }
  if (!Array.isArray(parsed)) return undefined;
  // A number past JSON's range parses to Infinity, which would be sent as
  // null. A key starting with $ is neorc's, a lone $datetime one included: the
  // server refuses those objects, so the field does too.
  const fits = (item: unknown): boolean =>
    type === "list[string]"
      ? typeof item === "string"
      : type === "list[number]"
        ? typeof item === "number" && Number.isFinite(item)
        : typeof item === "object" &&
          item !== null &&
          !Array.isArray(item) &&
          !Object.keys(item).some((key) => key.startsWith("$"));
  return parsed.every(fits) ? parsed : undefined;
}

/**
 * The index of the item of a list's JSON text holding the first number that
 * reading the text changed, or -1: an integer past 2^53, which is rounded, or
 * a number past JSON's range, which becomes Infinity and would be sent as
 * null. The text must be valid JSON; strings are skipped, so a dict's string
 * values are not mistaken for numbers, and numbers nested in an item count as
 * that item's.
 */
function inexactIn(text: string): number {
  const number = /-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/y;
  let depth = 0;
  let item = 0;
  let i = 0;
  while (i < text.length) {
    const char = text.charAt(i);
    if (char === '"') {
      i++;
      while (i < text.length && text[i] !== '"') i += text[i] === "\\" ? 2 : 1;
      i++;
    } else if (char === "[" || char === "{") {
      depth++;
      i++;
    } else if (char === "]" || char === "}") {
      depth--;
      i++;
    } else if (char === "," && depth === 1) {
      item++;
      i++;
    } else if (char === "-" || (char >= "0" && char <= "9")) {
      number.lastIndex = i;
      const literal = number.exec(text)?.[0] ?? char;
      const read = Number(literal);
      if (
        !Number.isFinite(read) ||
        (/^-?\d+$/.test(literal) && BigInt(read) !== BigInt(literal))
      ) {
        return item;
      }
      i += literal.length;
    } else {
      i++;
    }
  }
  return -1;
}

/** The inputs a flow declares, by name, as far as the page can read them. */
export function inputsOf(content: unknown): Record<string, InputType> {
  const declared =
    typeof content === "object" && content !== null && "inputs" in content
      ? (content as { inputs?: unknown }).inputs
      : undefined;
  if (typeof declared !== "object" || declared === null) return {};
  return Object.fromEntries(
    Object.entries(declared as Record<string, unknown>).map(([name, type]) => [
      name,
      INPUT_TYPES.find((t) => t === type) ?? "string",
    ]),
  );
}

type Values = Record<string, string>;

/**
 * The typed values a run is started with, from the form's fields, or the
 * first thing wrong with them.
 */
export function bodyOf(
  inputs: Record<string, InputType>,
  values: Values,
): { inputs: Record<string, unknown> } | { problem: string } {
  const body: Record<string, unknown> = {};
  for (const [name, type] of Object.entries(inputs)) {
    const value = values[name] ?? "";
    switch (type) {
      case "string":
        body[name] = value;
        break;
      case "boolean":
        body[name] = value === "true";
        break;
      case "number": {
        const number = value.trim() === "" ? NaN : Number(value);
        if (!Number.isFinite(number)) return { problem: `${name} needs a number` };
        body[name] = number;
        break;
      }
      case "datetime": {
        const iso = localToIso(value);
        if (iso === undefined) return { problem: `${name} needs a date and time` };
        body[name] = { $datetime: iso };
        break;
      }
      case "list[string]":
      case "list[number]":
      case "list[dict]": {
        // A blank field is a problem, not an empty list: a fan-out over a list
        // left blank by mistake would do nothing, and say nothing.
        if (value.trim() === "") {
          return {
            problem: `${name} needs a JSON list of ${LISTS[type].items}; write [] for none`,
          };
        }
        const list = listOf(type, value);
        if (list === undefined) {
          return { problem: `${name} needs a JSON list of ${LISTS[type].items}` };
        }
        const inexact = type === "list[string]" ? -1 : inexactIn(value);
        if (inexact !== -1) {
          return {
            problem:
              type === "list[number]"
                ? `${name}: item ${inexact} is too large an integer to send exactly`
                : `${name}: a number in item ${inexact} cannot be sent exactly`,
          };
        }
        body[name] = list;
        break;
      }
    }
  }
  return { inputs: body };
}

/** The raw editor's text as inputs, or what is wrong with it. */
export function jsonBodyOf(
  text: string,
): { inputs: Record<string, unknown> } | { problem: string } {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch (error) {
    return { problem: `not valid JSON: ${error instanceof Error ? error.message : error}` };
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    return { problem: "the inputs must be a JSON object" };
  }
  return { inputs: parsed as Record<string, unknown> };
}

/**
 * Start a run of a flow's latest version: with the flow's own form
 * (../forms), or one field per declared input, and a JSON editor for what
 * neither can say. The manager's refusal is shown as it came; a started run
 * is opened.
 */
export function StartRunForm({ flow }: { flow: Flow }) {
  const api = useApi();
  const { navigate } = useNav();
  const inputs = inputsOf(flow.content);
  const names = Object.keys(inputs);
  const form = useMemo(() => formOf(flow.content), [flow.content]);
  const [mode, setMode] = useState<"form" | "json">(names.length || form ? "form" : "json");
  const [values, setValues] = useState<Values>({});
  const [answers, setAnswers] = useState<Answers>(form?.start ?? {});
  const [json, setJson] = useState("{}");
  const [tags, setTags] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const start = useMutation({
    mutationFn: (body: { inputs: Record<string, unknown>; tags: string[] }) =>
      api.startRun(flow.name, body.inputs, body.tags),
  });

  function submit(event: FormEvent) {
    event.preventDefault();
    const built =
      mode === "json"
        ? jsonBodyOf(json)
        : form
          ? answered(form, answers)
          : bodyOf(inputs, values);
    if ("problem" in built) {
      setProblem(built.problem);
      return;
    }
    const labelled = tagsOf(tags);
    if ("problem" in labelled) {
      setProblem(labelled.problem);
      return;
    }
    setProblem(null);
    // Per call, not in the hook's options: a callback there would still run
    // after the form unmounted, and pull a reader away from wherever they went.
    start.mutate(
      { inputs: built.inputs, tags: labelled.tags },
      { onSuccess: (run) => navigate({ name: "run", id: run.id }) },
    );
  }

  const refused = start.error === null ? null : detailOf(start.error);
  return (
    <form className="neorc-start-run" onSubmit={submit} aria-label={`Start ${flow.name}`}>
      <h2>Start a run</h2>
      <p className="neorc-muted">
        Of {flow.name} {flow.version}, the latest version.{" "}
        {(names.length > 0 || form !== null) && (
          <button type="button" className="neorc-link" onClick={() => setMode(mode === "form" ? "json" : "form")}>
            {mode === "form" ? "Edit as JSON" : "Back to the fields"}
          </button>
        )}
      </p>
      {mode === "form" ? (
        form ? (
          <FlowForm form={form} answers={answers} onChange={setAnswers} />
        ) : names.length === 0 ? (
          <p className="neorc-muted">This flow declares no inputs.</p>
        ) : (
          <div className="neorc-fields">
            {names.map((name) => (
              <Field
                key={name}
                name={name}
                type={inputs[name] ?? "string"}
                value={values[name] ?? ""}
                onChange={(value) => setValues({ ...values, [name]: value })}
              />
            ))}
          </div>
        )
      ) : (
        <label className="neorc-json">
          Inputs as JSON
          <textarea
            rows={6}
            value={json}
            onChange={(event) => setJson(event.target.value)}
            spellCheck={false}
          />
        </label>
      )}
      <label className="neorc-run-tags">
        Tags <small className="neorc-muted">optional, such as project:web</small>
        <input
          type="text"
          value={tags}
          onChange={(event) => setTags(event.target.value)}
          spellCheck={false}
          autoCapitalize="off"
        />
      </label>
      {(problem ?? refused) && <p role="alert">{problem ?? refused}</p>}
      <button type="submit" className="neorc-primary" disabled={start.isPending}>
        {start.isPending ? "Starting…" : "Start run"}
      </button>
    </form>
  );
}

function Field({
  name,
  type,
  value,
  onChange,
}: {
  name: string;
  type: InputType;
  value: string;
  onChange: (value: string) => void;
}) {
  const id = `input-${name}`;
  return (
    <label htmlFor={id}>
      {name} <small className="neorc-muted">{type}</small>
      {type === "boolean" ? (
        <select id={id} value={value || "false"} onChange={(e) => onChange(e.target.value)}>
          <option value="false">false</option>
          <option value="true">true</option>
        </select>
      ) : isList(type) ? (
        <textarea
          id={id}
          rows={3}
          placeholder={LISTS[type].example}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          spellCheck={false}
        />
      ) : (
        <input
          id={id}
          type={type === "number" ? "text" : type === "datetime" ? "datetime-local" : "text"}
          inputMode={type === "number" ? "decimal" : undefined}
          step={type === "datetime" ? 1 : undefined}
          value={value}
          onChange={(e) => onChange(e.target.value)}
        />
      )}
    </label>
  );
}
