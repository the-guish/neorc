# Flows

## Example 1

Neorc should provide the wiring between tasks that allows to implement flows like flow_example.py


## Inputs

A flow declares its inputs by name, each with a type, and a run is started
with exactly those inputs, each of its type:

| type           | a value                                                     |
| -------------- | ----------------------------------------------------------- |
| `string`       | `"potato"`                                                  |
| `number`       | `2.5`; not a boolean                                        |
| `boolean`      | `true`                                                      |
| `datetime`     | `{"$datetime": "2026-09-13T10:00:00+00:00"}`, with a timezone |
| `list[string]` | `["potato", "tomato"]`                                      |
| `list[number]` | `[1, 2.5]`                                                  |
| `list[dict]`   | `[{"id": 1, "lines": [{"sku": "a"}]}]`                      |

A list may be empty. A run started by a caller holds 1024 items at most in a
list input: one whose list input holds more is refused when it starts, since a
fan-out over that input would plan a branch for each item at once. A sub-flow
run is not held to it: its inputs come from its parent's tasks and fan-outs,
so a parent run passes a list of any length to a sub-flow and does not fail
for it; one it hands on from its own caller holds 1024 items at most already.
What holds fan-outs over list inputs nested in one another, in a run or across
its sub-flow runs, is the limit on the branches a run nests over the lists its
caller picked (see [Map / Fanout](#map--fanout)); fan-outs side by side each
take a list of 1024 items. The items
of a `list[dict]` are JSON objects holding any values neorc carries,
datetimes and nested lists and objects too; a datetime is not one of them.

```yaml
inputs:
  sentence: string
  words: list[string]
  orders: list[dict]
```

YAML reads `[` inside a `{...}` mapping as the start of a list, so a list type
there is quoted: `inputs: {words: "list[string]"}`.

A fan-out may run over a list input, `fan_out: {over: inputs.orders}`, and
a new version is refused on upload when that input is not a list. A version
stored before that rule is still read and listed, and uploading it again
unchanged is a no-op, as any identical upload is; a run of it fails when it
reaches the fan-out. A store reads its flows back with
`parse_flow(content, stored=True)`, which leaves this rule out. A switch's
`on` takes a `string` input only.


## Loops

Neorc only supports loops of this shape

```python
exit_condition = False
loop_count = 0
while not exit_condition:
    ... execute tasks
    if loop_count > max_configured_cyles:
        raise MaxCycles()
    exit_condition = selected_task_by_the_user(loop_count, other_tasks_results)

```

Neorc will accumulate the results of each task in a list, one entry per
iteration, in iteration order. A consumer always receives that list, never a
single iteration's result; picking the last one is up to the consumer's code.

Users cannot have the equivalent to

```python
exit_condition = False
loop_count = 0
my_custom_var = []
while not exit_condition:
    ... operate on my_custom_var

```

### The past iterations

A step of a loop reads another step of that loop as the results so far, the
current iteration last, and so waits for that step in its own iteration. A
loop whose first step needs what a later step found is refused for it: the two
wait on each other.

```python
reviews = []
while not passed:
    done = work(reviews)  # the past reviews: none the first time
    reviews.append(review(done))
    passed = all_good(reviews)
```

A reference that starts with `past.` reads the past iterations, those before
the reader's own, and leaves its own out:

```yaml
steps:
  rounds:
    loop: {max_cycles: 5, exit_condition: passed}
    steps:
      work:
        handler: m:work
        params: {reviews: past.tasks.review}
      review:
        handler: m:review
        params: {done: tasks.work}
      passed:
        handler: m:all_good
        params: {reviews: tasks.review}
```

`work` receives `[]` in the first iteration, `[<review 1>]` in the second and
`[<review 1>, <review 2>]` in the third: one entry per past iteration, in
iteration order. Those iterations have finished, so `work` waits for nothing
of `review`, and starts with its iteration. `review` reads `tasks.work` as
ever, the current iteration last.

This is still no variable of the user's: the list holds the results neorc
accumulates for the loop, and nothing a step writes to.

- `past.` goes before `tasks.`, `flows.` or `switches.`. An input and
  `neorc.` metadata have no iterations.
- The params of a task or of a sub-flow read it. A fan-out's `over`, a
  switch's `on`, a case's `output` and a flow's `output` do not.
- The reader and the step it reads are in a loop together. The innermost loop
  the two share is the one whose past iterations are read. A loop around
  that one is read as ever, as its iterations so far; a loop or a fan-out
  between that one and the step read adds its list level as ever (see
  [Resolving references](#resolving-references)).
- A step may read itself: `params: {mine: past.tasks.work}` in `work`.
- An inner loop starts each iteration of its outer loop with no past
  iterations of its own.

A sub-flow of a loop reads its own results the same way, as a list input (see
[Inputs](#inputs)). Each iteration is then one run of the sub-flow, whose
first step sees what the past runs returned:

```yaml
steps:
  rounds:
    loop: {max_cycles: 5, exit_condition: passed}
    steps:
      round:
        flow: one_round          # inputs: {earlier: "list[dict]"}
        params: {earlier: past.flows.round}
      passed:
        handler: m:passed
        params: {rounds: flows.round}
```

## Map / Fanout

Taking a task output and fanout to multiple copies of it with an index is supported:
```python
payload = compose_payload(sentence)
for i in range(1, 4):
    picked = pick_word(payload, i)
```

also

```python
words = ["red", "green", "blue"]
for word in words:
    padded = pad(word)
```

A range always starts at 1 and its upper bound is a constant in the config. A
list comes from an upstream task's output, or from a list input of the flow
(see [Inputs](#inputs)); instance *i* handles element *i*.

A run a caller starts nests 1024 branches at most over its list inputs. Only
nesting multiplies: fan-outs nested in one another plan the product of their
widths, so two nested fan-outs over lists of 32 and 33 items plan
32 × 33 = 1056 branches, past it, though each list is within the cap on a list
input. The run's count is its largest such product among the nestings that
hold a fan-out over a list input; the widths that count are those of fan-outs
over list inputs and of ranges, around the list fan-out or inside it. A fan-out
over a task's output counts as one branch: its width is the flow's own to
decide, and it is not held to the limit, at the top of a run or inside a
fan-out over a list input. Fan-outs that do not nest do not add up: two
fan-outs over the same 1024 orders, one waiting on the other, or over two
lists of 1024 items side by side, or one in each iteration of a loop, are each
within it; so is a fan-out over 1024 items with a `range: 1` inside it. A
switch choosing on an input counts the case it names, any other switch its
largest case.

These widths come from the inputs and the definition alone, so a run a caller
starts that passes the limit is refused when it starts, as a bad request, like
a list input of more than 1024 items: no run is made, and no task of it runs.

A sub-flow run is held to it only for what comes from its parent's caller. A
list input its parent hands it straight from one of the parent's list inputs,
as `items: inputs.items`, counts as a list input of a run a caller starts. A
sub-flow its parent calls in a branch of a fan-out over a list input has every
nesting of fan-outs counted, as one inside that branch would be: ranges and
those lists count, a list from its parent's tasks counts as one branch. Each
sub-flow instance may nest 1024 over the product of the counted widths of the
fan-outs around it in its parent, and its own sub-flows share it the same way,
down the tree: a parent fanning out over 40 items and handing them to a
sub-flow in each branch leaves each sub-flow run 1024 / 40 = 25 branches, so
its own fan-out over the 40 fails the sub-flow run at its first plan, before it
plans anything, and with it the parent. The reason names the parent run, the
sub-flow step and the share. Its share is fixed when it starts. The list inputs
a sub-flow gets from its parent's tasks are not counted, like a task's output.

A fan-out can wrap a chain of tasks, like `pick_word → extract_word` in
[flow_example.py](flow_example.py); every task in the chain shares the
branch's index. The index reaches a handler only when the config requests it.

Fan-in results are ordered by index, not by the order branches finished. The
index is fixed when a branch's task is created and every branch has finished
before the fan-in task runs, so ordering costs the engine nothing. Results
carry no metadata: a consumer receives plain values, and for a list fan-out
result *i* lines up with input element *i*. If any branch fails, the fan-in
task is not executed and the flow fails.

## Switch

A switch runs one of several named cases. See [switch.md](switch.md).

## Retries

A task whose attempt fails is retried 3 times by default, after a capped
exponential backoff with jitter; `retries` on the task says how often and how
long. A run out of retries fails, and a person may retry its failed tasks by
hand. See [retries.md](retries.md).

```yaml
upload:
  handler: myapp.tasks:upload
  retries: {limit: 5, delay: 2, max_delay: 120}
```

## Resolving references

What a reference to another task's output resolves to depends on the loops and
fan-outs around the referenced task, relative to the consumer:

| Where the referenced task is                  | What the consumer receives                                  |
| --------------------------------------------- | ----------------------------------------------------------- |
| In the consumer's own fan-out branch          | That branch's single value                                  |
| In a fan-out the consumer is outside of       | A list of every branch's result, ordered by index           |
| In a loop the consumer is inside of           | The loop's results so far, in order, current iteration last |
| In a loop the consumer comes after            | Every iteration's result, in order                          |
| In a loop the consumer is inside of, read with `past.` | The loop's results in the iterations before the consumer's own, in order |

Each enclosing fan-out the consumer is outside of, and each enclosing loop,
adds one list level, outermost first. A fan-out inside a loop, read from after
the loop, arrives as a list of iterations, each a list of branch results: the
`all_rounds` of the example.

`past.` changes one level: that of the innermost loop the consumer and the
referenced step share (see [The past iterations](#the-past-iterations)).
Read with `past.` from another step of the loop, a fan-out inside a loop
arrives as a list of the past iterations, each a list of branch results;
read from one of its own branches, as a list of that branch's results in the
past iterations.

## Sub-flows and versions

A flow can call another flow as a sub-flow, like `word_picker_rounds` calling
`word_picker` in [flow_example.py](flow_example.py). A sub-flow always runs the
latest version of the called flow: only the latest version of a flow can be
executed. Versions exist to disambiguate deployments and to query past runs.

Each run belongs to exactly one version. Uploading a new version of a flow
(see [workers-and-manager.md](workers-and-manager.md) for re-uploads of an
existing version) cancels that flow's runs in progress: tasks already in flight may finish, and no
new tasks are published for those runs.

Cancelling a run cancels its whole run tree: the top-level run and every
sub-flow run under it. Deploying a flow therefore cancels every run currently
inside it, including runs of flows that call it. Failures propagate across the
tree the same way. See [core.md](core.md), "Cancellation and failure".

