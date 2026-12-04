# SQLite implementation

The store for one machine, in `neorc.sqlite`. It keeps a manager's flows, runs,
tasks, events and queues in one file, on the standard library's `sqlite3`.
It needs no extra.

## Shape

- One process opens the file. A manager on SQLite runs inside that process.
- The manager tells waiting workers and schedulers about new work in memory,
  with `MemoryTaskNotifier`. SQLite has no notifications across processes.
- The store passes the store contract, `StoreContract`, as the memory and
  Postgres stores do.
- The store keeps no credentials. The session lives in a cookie of
  oneberth-access, and the callers' secrets live in the environment.

## The event loop

- One connection and one thread serve the store.
- Each operation is a plain function that runs as one transaction on that
  thread. The event loop awaits it and stays free.
- The thread runs one operation at a time. The operations are atomic towards
  each other, as under the memory store's one lock.
- A writing operation begins with `BEGIN IMMEDIATE`. It takes the file's write
  lock first and waits for another process's lock without failing half way.

## The file

- The file is created with its tables at the first open.
- The file holds neorc's `application_id` and the schema version in
  `user_version`. The store refuses a file of another version, or of another
  application, before it changes anything in it.
- The schema version is 3. Version 2 kept no metadata on a task, and the
  store brings a file of version 2 to version 3 at the open, in the
  transaction that checks it: it adds the column, and the tasks already
  there have none. Version 1 kept no tags on a run, and is refused.
- The journal is the write-ahead log. A crash leaves the last commit whole,
  and the next open recovers it.
- Every commit is synced to disk, `synchronous = FULL`. A task that a worker
  was told is finished stays finished after a power cut.
- A statement waits up to five seconds for a lock another connection holds.
  This covers a command such as `neorc queues declare` that opens the file
  beside a running manager.

## Tables

- The tables mirror the Postgres ones and hold values in the same text forms.
- Ids are UUIDs as text.
- Times are integers: microseconds since the Unix epoch, in UTC.
- Runs, tasks and events are ordered by an `AUTOINCREMENT` key. One connection
  writes, so the order of the keys is the order of the commits.
- A run's tags are a JSON array as text. A listing by tag reads the array with
  `json_each`.
- A task's metadata is JSON text, `NULL` for none.
- The `CHECK` constraints are written from the enums of `neorc_core`.

## Commands

```
neorc manager start --database-file neorc.db --config oneberth.toml
neorc queues declare default --kind worker --database-file neorc.db
neorc queues list --database-file neorc.db
```

`--config` names the sign-in configuration of oneberth-access. The manager
creates the file at its first start. `neorc queues` opens a file that exists
already.
