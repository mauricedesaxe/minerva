# Add your own tables

Your tables can share the file. Give `Library` a `Schema` that names your [Alembic](https://alembic.sqlalchemy.org/) folder and its newest revision:

- `env.py` imports `run_revisions` from `lazar_library.migrations.runner` and calls it.
- Your first revision runs `op.execute` on each statement in `lazar_library.library_tables.LIBRARY_TABLES`, then creates your tables.
- A later revision runs each statement in `CALLERS`, from the same module. It adds who made each save.
- The next one calls `set_aside_dependents(op.get_bind())`, then runs each statement in `WORKSPACES` and each it returned, from the same module. It keeps your views, triggers and indexes of `records`.

Before you move an app from 0.3 to 0.4.0, add the `CALLERS` revision and name it as your newest. The key of `requests` is now `caller` and `request_key` together. Add the workspaces revision the same way.

[`tests/host_migrations`](../tests/host_migrations) is a working example. The library refuses a store whose schema it does not know, so it never changes another program's file.

If your app runs its migrations at one step of its own and must never have a store migrated anywhere else, open it there with `store.open_current_session(data_dir, schema=...)` instead. It opens only a store that already exists at your newest revision. It never creates or migrates one, and it refuses any other without changing a byte of it. Its `after_write` runs after a session that wrote, so you know when to back the store up.
