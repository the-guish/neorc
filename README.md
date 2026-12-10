# neorc

A next generation orchestration system: flows of tasks, defined in YAML files
under version control, run by workers wherever the work is.

This repository is a monorepo. The packages it publishes:

| Package                           | Description                             |
| --------------------------------- | --------------------------------------- |
| [`neorc`](python/neorc)           | Manager service, scheduler and worker commands, Postgres, SQLite and HTTP adapters |
| [`neorc-core`](python/neorc-core) | The mechanism: flow definitions, the planner, ports, and the manager, scheduler and worker logic |

## How it works

A flow file names its tasks, the queue each runs on, the function that runs it,
and where its inputs come from: the flow's inputs, or other tasks' results. A
**manager** service holds the flows and their runs. A **scheduler** moves runs
forward as tasks finish. **Workers** on other hosts receive the next task on
their queue by long-polling the manager, claim it, run its handler, and report
back.

    scheduler > http > manager > database
    worker    > http > manager > database

Receiving a task takes a *lease*, and the worker claims the task before running
it: the worker heartbeats while it runs, and a task whose lease lapses goes back
to the queue, so nothing is lost when a worker dies. Delivery is at-least-once, so handlers should be idempotent.

A task whose handler fails is retried, 3 times by default, after a capped
exponential backoff with jitter. A run whose task is out of retries fails, and
a person may retry it by hand: its failed tasks start over with all of their
retries ([retries.md](docs/specs/retries.md)).

## Quick start

Try a directory of flow files in one process, with nothing to deploy:

    uv run neorc run examples/wordplay --flow word_picker \
        --inputs '{"sentence": "potato tomate berry watermelon", "preferred_letter": "t"}'

A deployment installs what each host needs — the base install pulls in nothing:

    pip install 'neorc[manager,postgres]'   # the manager host
    pip install 'neorc[http]'               # scheduler and worker hosts

The manager is one web application. [oneberth-access](https://github.com/open-shipyard/oneberth/tree/main/python/oneberth-access)
signs people in with OpenID Connect, at Okta or Keycloak, and finds who is
asking. Its file, `oneberth.toml`, names the manager's public URL, the
identity provider, the roles file and the callers: the programs that reach
the manager with a secret of their own. `ONEBERTH_CONFIG` names that file.
[examples/manager](examples/manager) holds a whole one, with its
`roles.toml`:

```toml
# oneberth.toml
public_url = "https://manager.internal"   # where people open the UI
session_secret_env = "NEORC_SESSION_SECRET"
roles = "roles.toml"

[identity_provider]
issuer = "https://id.example.com/realms/main"
client_id = "neorc"
client_secret_env = "NEORC_CLIENT_SECRET"

[callers.worker-1]
secret_env = "NEORC_CALLER_WORKER_1_SECRET"   # 32 characters or more
```

Start the manager, and declare the queues:

    export NEORC_DATABASE_URL=postgresql://localhost/neorc
    export ONEBERTH_CONFIG=oneberth.toml
    neorc manager start --create-schema
    neorc queues declare default --kind worker

Each role of `roles.toml` holds permissions, and the groups of the identity
provider or the callers that hold it ([roles.md](docs/specs/roles.md)):

| Role                 | Held by                   | May                                                                   |
| -------------------- | ------------------------- | --------------------------------------------------------------------- |
| `ci`                 | CI                        | upload flows; declare the queues they name                            |
| `scheduler`          | the scheduler             | read flows, runs and events; publish tasks, start sub-runs, end runs  |
| `worker-<queue>`     | the workers of a queue    | fetch, receive, claim, heartbeat and finish the tasks of that queue   |
| `responder-<queue>`  | the responders of a queue | list and complete the pending tasks of that queue                     |
| `user`               | the people of a group     | read flows, runs, events and queues; start, cancel and retry runs; complete tasks |
| `reader`             | the people of a group     | read flows, runs, events and queues                                   |
| `external-trigger`   | a webhook                 | start runs                                                            |

A worker's role names its queue in its permission:

```toml
# roles.toml
[roles.worker-default]
permissions = ["neorc/queues/default:work"]
applications = ["worker-1"]
```

A secret is sent only over HTTPS, or to a loopback address: serve the
manager behind a proxy that terminates TLS. The manager serves its API under
`/neorc/`.

A manager on one machine can keep its data in a SQLite file instead of
Postgres. The file is created at the first start
([sqlite-implementation.md](docs/specs/sqlite-implementation.md)).

    neorc manager start --database-file neorc.db
    neorc queues declare default --kind worker --database-file neorc.db

Write the work, as plain functions that need not import neorc:

```python
# myapp/tasks.py
def greet(name):
    print(f"hello {name}")
```

Describe it in a flow file:

```yaml
# flows/hello.yaml
name: hello
version: 1.0.0
inputs: {name: string}
steps:
  greet:
    handler: myapp.tasks:greet
    params: {name: inputs.name}
```

An input is a `string`, `number`, `boolean` or `datetime`, or a list of
strings, numbers or dicts: `list[string]`, `list[number]`, `list[dict]`
([flows.md](docs/specs/flows.md#inputs)).

Upload the flows, start the scheduler, and a worker on any host that can reach
the manager, with the code the handlers import from, each with the secret of
its caller in `NEORC_API_TOKEN`:

    export NEORC_MANAGER_ADDRESS=https://manager.internal
    NEORC_API_TOKEN=<github-actions> neorc flows upload flows
    NEORC_API_TOKEN=<scheduler>      neorc scheduler start
    NEORC_API_TOKEN=<worker-1>       neorc worker start --code-location .

A worker runs one task at a time. `--concurrency 4` lets it run up to four at
once ([workers-and-manager.md](docs/specs/workers-and-manager.md#concurrency)).

A `queues.toml` beside the flow files names each queue with its kind, and the
upload declares those queues first. A queue declared already keeps its kind
([task-completion.md](docs/specs/task-completion.md)):

```toml
[queues.editors]
kind = "external"
```

Start a run from anywhere, as a caller that may:

    curl -X POST https://manager.internal/neorc/flows/hello/runs \
        -H "authorization: Bearer <bookings-webhook>" \
        -H 'content-type: application/json' -d '{"inputs": {"name": "world"}}'

A run takes tags beside its inputs, `"tags": ["project:web"]`, and
`GET /neorc/runs?tag=project:web` lists the runs with that tag
([docs/specs/core.md](docs/specs/core.md), "Tags").

Or from the web UI the manager serves at `https://manager.internal/ui/`:
the flows, each with its steps drawn as a graph, the runs and every task of
each, live, as an outline or as a zoomable graph of the run's steps, with a
form to start a run and a button to cancel one. People sign in to it at the
identity provider.

A flow can give that form its own fields, a list of values, radio buttons, a
check box, laid out in rows and cards, in a file next to the flow's: [docs/architecture/forms.md](docs/architecture/forms.md),
and [examples/code_task](examples/code_task) to try one.

[examples/hello](examples/hello) and [examples/wordplay](examples/wordplay)
walk through both ways of running, step by step.

## Tasks for a person or another system

Some tasks are done outside a neorc worker: an approval a person gives, or
work another system does. Such a task waits on an *external* queue until a
*responder* completes it by its id, with no lease to keep
([task-completion.md](docs/specs/task-completion.md)).

Declare the queue external, and give a caller its `respond` permission:

    neorc queues declare editors --kind external

```toml
# roles.toml
[roles.responder-editors]
permissions = ["neorc/queues/editors:respond"]
applications = ["inbox-app"]
```

A step names that queue. Its handler is a text for the responder:

```yaml
approve_draft:
  queue: editors
  handler: approve-draft
  params: {draft: tasks.write_draft}
```

The responder lists the pending tasks of its queue, each with its inputs
filled in, and completes one with a result, or with an error that fails it:

    curl https://manager.internal/neorc/queues/editors/tasks/pending \
        -H "authorization: Bearer <inbox-app>"
    curl -X POST https://manager.internal/neorc/tasks/<task id>/complete \
        -H "authorization: Bearer <inbox-app>" \
        -H 'content-type: application/json' -d '{"result": {"approved": true}}'

A task is completed once: a second completion answers 409. Workers are kept
off an external queue. A responder of a worker queue completes a task there
until a worker receives it.

A person completes such a task on the queue's page of the web UI. A step can
name a form for it, as a flow does. The form can show the task's inputs, a
card for each item of a list in them with a choice in each, and buttons that
complete the task: [docs/architecture/forms.md](docs/architecture/forms.md),
and [examples/review_loop](examples/review_loop) to try one.

Every queue is declared before it is used, a worker queue with `--kind
worker`. An upload naming a queue nobody declared is refused. `neorc queues list` shows the declared queues. `neorc run`
declares the queues of its flow files as worker queues and starts no
responder, so a run with a task for a person waits there.

## Signing in

oneberth-access signs people in with OpenID Connect, and keeps the session in
an encrypted cookie. The `[identity_provider]` table of `oneberth.toml` is the
whole difference between Okta and Keycloak. Register
`{public_url}/auth/callback` with the identity provider as the redirect URI,
here `https://manager.internal/auth/callback`.

A group of the identity provider gives a role of `roles.toml`, and
`default_role` names a role of every person signed in.
[examples/identity-provider](examples/identity-provider) is a Keycloak for
the examples, with three people, and
[examples/manager](examples/manager/README.md#signing-in-to-the-ui) says how
to sign in with it. The manager names its
shell, title and icon in `oneberth.toml`, for oneberth's shell, which shows
several applications in frames. oneberth-access's README describes the files
in full.

## Documentation

- [docs/specs/core.md](docs/specs/core.md) — the components and what they owe
  each other
- [docs/specs/flows.md](docs/specs/flows.md) — flow files: tasks, loops,
  fan-outs, switches, sub-flows and references
- [docs/specs/switch.md](docs/specs/switch.md) — a switch runs one of several
  named cases; [examples/vip_booking](examples/vip_booking) to try one
- [docs/specs/task-completion.md](docs/specs/task-completion.md) — tasks a
  person or another system completes: queue kinds, pending tasks, responders
- [docs/specs/postgres-implementation.md](docs/specs/postgres-implementation.md)
- [docs/specs/sqlite-implementation.md](docs/specs/sqlite-implementation.md)
  — how the reference persistence layer receives, leases and recovers
- [docs/specs/roles.md](docs/specs/roles.md) — who is asking, neorc's
  permissions, and the roles of a deployment
- [docs/working-notes/web-ui-plan.md](docs/working-notes/web-ui-plan.md) — the
  web UI: what it shows, how it is built and shipped, and why
- [CONTRIBUTING.md](CONTRIBUTING.md) — repository layout and development setup

Licensed under the [Apache License 2.0](LICENSE).
