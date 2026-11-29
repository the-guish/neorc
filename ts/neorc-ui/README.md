# neorc-ui

Dependencies follow [contributing/js-dependencies.md](../../contributing/js-dependencies.md):
read it before adding, removing or updating a package, and
[AGENTS.md](AGENTS.md) if you are a coding agent. What ships here runs in a
browser with a signed-in person's session, able to do whatever they may.

neorc's interface: React, TypeScript and Vite. It is built into the
`neorc-ui` Python distribution under `python/neorc-ui`, and `neorc manager
start` serves it at `/ui/`. Nothing here runs where neorc runs; only the
built assets ship.

## The page

- The page asks the manager who is signed in, through oneberth-access's page
  helper, `/auth/oneberth.js`. The helper is the manager's, loaded at run
  time, and the bundle holds none of it.
- A person who is not signed in sees a "Sign in" button. The button calls the
  helper's `signIn()`, which opens a new window inside oneberth's shell.
- A person signed in sees neorc: its left panel of runs, flows and queues, and
  its pages. The panel ends with the person's name and "Sign out".
- A 401 from the manager shows the sign-in again.
- The routes are in the hash, such as `#/runs/7`.
- The styles start from `tokens.css`, the palette. Every class starts with
  `neorc-`.

## Working on it

Node.js at the version in `.nvmrc`, installed as
[contributing/dev-environment.md](../../contributing/dev-environment.md) says.
Then:

    nvm install
    npm ci
    npm run dev

`npm run dev` serves the page at the URL it prints and proxies the API and
`/auth` to a `neorc manager start --no-ui` on `127.0.0.1:8420`: this dev
server is the UI. The manager's `oneberth.toml` names the dev server's
address as its `public_url`, so the sign-in comes back to the dev server.

The API types in `src/api/schema.d.ts` are generated from `openapi.json`,
the manager's committed schema, by `npm run generate`; every script runs it
first. When the routes change, `uv run python scripts/export_openapi.py` at
the repository root refreshes the snapshot.

Checks, as CI runs them: `npm run lint`, `npm run typecheck`, `npm test`,
`npm run build`. The build fails on a bundled package outside the license
allowlist or over the size budget, and writes `bundled-packages.txt`, which
is committed.
