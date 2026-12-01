# Raw SQLite and a single tick loop

The agent runs as one process using the stdlib `sqlite3` driver and a single-threaded tick loop, with no ORM and no async framework. The workload is a handful of pollers firing on staggered timers, so threads, an event loop, or Postgres would add interleaving bugs and operational surface without benefit. A reasonable reader would reach for Postgres + asyncio, so this is a deliberate deviation, not an omission; revisit it only if the number of monitored calendars grows beyond one.

**Considered options**

- Postgres in Compose — rejected: a second container buys multi-worker support we don't need for a single calendar.
- asyncio + `aiosqlite` + `httpx` async — rejected: correct ordering across pollers needs an event loop and more moving parts; a synchronous tick loop that fires due pollers sequentially is simpler to reason about.
- Thread-per-poller — rejected: reintroduces shared-SQLite locking issues the tick loop avoids.
