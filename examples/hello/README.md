# hello

Run a flow in one process, with nothing to deploy, from the repository root
after `uv sync`:

    uv run neorc run examples/hello --flow a

The worker prints `a`, and the command prints the run's output, `null`: these
flows have none. `--flow b` prints `b`.

## Deployed

A manager, a scheduler, a worker with two handlers (`a` prints `a`, `b` prints
`b`), and flow runs started on demand with `curl`. Every task belongs to a
flow, so each handler gets a single-task flow in `flows/`, which names its
function in `tasks.py` by import path. `tasks.py` does not import neorc. Run
each step from the repository root in its own terminal, after `uv sync`.

1. Postgres (skip if you have one; set `NEORC_DATABASE_URL` to it instead):

       uv run python examples/hello/postgres.py

   It prints an `export NEORC_DATABASE_URL=...` line; copy it for step 2.

2. The manager, on the sign-in of [examples/manager](../manager), and the
   queue:

       export NEORC_DATABASE_URL=...   # from step 1
       set -a; . examples/manager/demo.env; set +a
       uv run neorc manager start --config examples/manager/oneberth.toml \
           --host 127.0.0.1 --create-schema --no-ui

       export NEORC_DATABASE_URL=...   # in another terminal
       uv run neorc queues declare default --kind worker

   In each terminal below, `set -a; . examples/manager/demo.env; set +a`,
   then `export NEORC_API_TOKEN=$NEORC_CALLER_<NAME>_SECRET` first, with the
   caller the step names: the manager answers no request without one, and a
   role may do only what [roles.md](../../docs/specs/roles.md) lists. A
   secret is sent over plain `http` only to a loopback address, as here.

   `--no-ui` because a checkout holds no built web UI; the `neorc-ui` wheel
   does, and `neorc manager start` serves it at `/ui/` unless told not to.
   To serve it from a checkout, build it and put it where the manager
   looks (`npm ci && npm run build` in `ts/neorc-ui`, then copy `dist/` to
   `python/neorc-ui/src/neorc_ui/static/`), and drop `--no-ui`. Then open
   `http://127.0.0.1:8420/ui/`, sign in as `ada`, password `ada`, at the
   identity provider of [examples/manager](../manager/README.md#signing-in-to-the-ui),
   and watch the runs below, start more
   and cancel them.

3. Upload the flows, as CI/CD would, as the caller `ci`:

       uv run neorc flows upload --manager-address 127.0.0.1:8420 \
           examples/hello/flows

4. The scheduler, as the caller `scheduler`:

       uv run neorc scheduler start --manager-address 127.0.0.1:8420

5. The worker, as the caller `worker`, serving the `default` queue its role
   names with the code in this directory:

       uv run neorc worker start --manager-address 127.0.0.1:8420 \
           --code-location examples/hello

6. Start runs, as often as you like, as the caller `starter`. The worker
   prints `a` or `b`:

       curl -X POST 127.0.0.1:8420/neorc/flows/a/runs \
           -H "authorization: Bearer $NEORC_API_TOKEN" \
           -H 'content-type: application/json' -d '{"inputs": {}}'

       curl -X POST 127.0.0.1:8420/neorc/flows/b/runs \
           -H "authorization: Bearer $NEORC_API_TOKEN" \
           -H 'content-type: application/json' -d '{"inputs": {}}'

   Each response carries the run's `id`. The caller `starter` may start runs
   and read nothing; the caller `scheduler` reads a run, with
   `curl -H "authorization: Bearer $NEORC_CALLER_SCHEDULER_SECRET" 127.0.0.1:8420/neorc/runs/<id>`.

[python/neorc/tests/test_end_to_end.py](../../python/neorc/tests/test_end_to_end.py)
runs these steps, on a Postgres of its own, and asserts what the worker
prints.
