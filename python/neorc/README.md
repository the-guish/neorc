# neorc

A next generation orchestration system: flows of tasks, defined in YAML files,
run by workers wherever the work is. This is the reference implementation on
top of [`neorc-core`](https://pypi.org/project/neorc-core/) — a manager
service, the scheduler and worker commands, and adapters for HTTP, Postgres
and SQLite.

Every dependency is optional, so a host installs only what its role needs:

    pip install neorc                       # nothing extra
    pip install 'neorc[http]'               # scheduler and worker hosts
    pip install 'neorc[manager,postgres]'   # the manager host

## Running it

Try a directory of flow files in one process, with nothing to deploy:

    neorc run examples/wordplay --flow word_picker \
        --inputs '{"sentence": "potato tomate", "preferred_letter": "t"}'

A deployment runs a manager, a scheduler, and a worker per queue wherever the
work is:

    export NEORC_DATABASE_URL=postgresql://localhost/neorc
    export ONEBERTH_CONFIG=oneberth.toml   # the sign-in, the roles, the callers
    neorc manager start --create-schema
    neorc queues declare default --kind worker

    export NEORC_MANAGER_ADDRESS=https://manager.internal
    NEORC_API_TOKEN=<ci>        neorc flows upload myapp/flows
    NEORC_API_TOKEN=<scheduler> neorc scheduler start
    NEORC_API_TOKEN=<worker-1>  neorc worker start --code-location myapp

The manager is one web application on
[oneberth-access](https://github.com/open-shipyard/oneberth/tree/main/python/oneberth-access),
which signs people in with OpenID Connect. A request needs a signed-in person
or a caller behind it. A caller is a program listed in `oneberth.toml`, and
sends its secret as `Authorization: Bearer`. A secret is sent only over HTTPS
or to a loopback address. The roles of `roles.toml` give the permissions,
such as `neorc/queues/default:work` for a worker of `default`. The manager's
API is under `/neorc/` at its address.

A manager on one machine keeps its data in a SQLite file with `neorc manager
start --database-file neorc.db`. The file is created at the first start.

Each task in a flow file names its handler by import path, `module:function`,
resolved from the worker's code location first. Handlers are plain or `async`
functions taking the task's inputs as keyword arguments; plain ones run in a
thread, and they need not import neorc. A handler that attaches metadata to
its task, such as what it spent, returns a `TaskResult` or raises a
`TaskFailedError`.

## What is in it

- `neorc` — `Scheduler`, `Worker` and friends, re-exported from `neorc-core`
- `neorc.http` — `HttpManagerClient` and `HttpQueueClient`, the
  long-polling clients the scheduler and workers use
- `neorc.manager` — `build_app`, the manager's FastAPI application on
  oneberth-access, and `run`, which serves it
- `neorc.postgres` — the store, the LISTEN/NOTIFY notifier, and the schema
- `neorc.sqlite` — the store in one SQLite file, on the standard library

See the [repository](https://github.com/open-shipyard/neorc) for the full
picture, and
[CONTRIBUTING.md](https://github.com/open-shipyard/neorc/blob/main/CONTRIBUTING.md)
to get started.
