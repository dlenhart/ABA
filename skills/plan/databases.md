# Choose and describe the app's database

Shared by `/aba:plan` and `/aba:feature`. Read it when the app stores data, or needs a service such as a
cache, a queue, or a search engine.

## Ask the user

The database is the user's choice. Recommend one for this app, say why in a sentence, and ask. If they
already named one, use it and don't argue; raise a real problem once, then do as they say. Offer what fits:

- **No database**, when nothing has to survive a restart.
- **SQLite**, one file and no server: good for one user or a command-line tool.
- **Postgres** (and **Redis** for a cache or queue), which ABA has built in.
- **MySQL, MariaDB, or MongoDB**, with the recipes below.
- **Anything else with a Docker image.** Say that this works too.

A **hosted database** (Supabase, DynamoDB, Firestore, ...) is built against a local equivalent: a local image of
the same database (Postgres for Supabase's database) or the vendor's local emulator. The app reads the address
from a variable, so the user sets the real one when they deploy. With no local equivalent, say that ABA can't
build it, because the tests would need the user's account.

## Built in

```yaml
services:
  - {name: postgres, version: "16"}    # sets DATABASE_URL
  - {name: redis, version: "7"}        # sets REDIS_URL
```

## Recipes

Copy one into `services` in `aba/plan.yaml`. Each is started by ABA's tests.

```yaml
services:
  - name: mysql
    image: mysql:8.4
    port: 3306
    data: /var/lib/mysql
    environment:
      MYSQL_DATABASE: app
      MYSQL_USER: app
      MYSQL_PASSWORD: "{password}"
      MYSQL_ROOT_PASSWORD: "{admin_password}"
    health: [mysql, -h, 127.0.0.1, -uapp, "-p{password}", app, -e, "SELECT 1"]
    connection:
      DATABASE_URL: "mysql://app:{password}@{host}:{port}/app"
```

```yaml
services:
  - name: mariadb
    image: mariadb:11.4
    port: 3306
    data: /var/lib/mysql
    environment:
      MARIADB_DATABASE: app
      MARIADB_USER: app
      MARIADB_PASSWORD: "{password}"
      MARIADB_ROOT_PASSWORD: "{admin_password}"
    health: [mariadb, -h, 127.0.0.1, -uapp, "-p{password}", app, -e, "SELECT 1"]
    connection:
      DATABASE_URL: "mysql://app:{password}@{host}:{port}/app"
```

```yaml
services:
  - name: mongodb
    image: mongo:8.0
    port: 27017
    data: /data/db
    environment:
      MONGO_INITDB_ROOT_USERNAME: app
      MONGO_INITDB_ROOT_PASSWORD: "{password}"
    health: [mongosh, --quiet, --host, "{host}", -u, app, -p, "{password}", --eval, "db.adminCommand('ping').ok"]
    connection:
      MONGODB_URL: "mongodb://app:{password}@{host}:{port}/app?authSource=admin"
```

## Write one for any other image

Work from the image's own documentation, not from memory.

| Key | What it holds |
|---|---|
| `name` | A short name, after the database, because the stored data is kept under it. Not `postgres` or `redis`, and not starting with `trial` |
| `image` | The image and a version tag, never `latest`. Prefer the official one |
| `port` | The port it listens on inside its container |
| `data` | The folder where it keeps data, so data survives between runs. Leave it out only when nothing needs keeping |
| `environment` | What the image needs at startup. Create a limited account for the app when the image can, rather than using its administrator |
| `command` | Arguments for the image, if it needs any |
| `health` | A command in the container that succeeds only once the database accepts the app's login. Run a real query: `mysqladmin ping`, for one, succeeds even when the login is refused. Connect to `127.0.0.1` or `{host}`, not a local socket: many images run a temporary server during setup. MongoDB's answers on `127.0.0.1` too, so its recipe uses `{host}`. Leave it out when the image has no client: ABA always waits for the port as well |
| `connection` | The variables the app and its tests read. Two services can't set the same one |

ABA fills in `{password}`, `{admin_password}`, `{host}`, and `{port}`. Never write a password of your own: the plan
is committed. Postgres with extensions (pgvector, PostGIS) is written this way too, with a name such as `pgvector`.

A database that needs several containers (a cluster, a replica set) isn't supported: use its single-node mode, or
say so and stop.

## Prove it works

Run `aba check . --start-services`. It starts each service in Docker, waits until it answers, and removes it. It uses
no Claude usage, but the first download can take minutes, so run it in the background and tell the user.
If it fails, it shows the service's last output: fix the recipe and run it again. Never offer `approve` for a plan
whose services haven't started: nobody is there to fix them during the build. If Docker isn't running, ask the user
to start it.

## What else the plan must say

- **Architecture:** the variable the app reads, and which module owns the data.
- **The first item's description:** `docker-compose.yml` runs the same image and version, keeps its data in a named
  volume, publishes no port for it, and starts the app only once the database is healthy. Passwords there come from
  variables with a default for local use (`${DB_PASSWORD:-local-only}`), because the file is committed.
- **A command-line client** for the database is in the workbench only for Postgres and Redis. Tests should use the
  app's own driver. If one is really needed, install it in `aba/workbench.Dockerfile`.
- **SQLite:** no entry in `services`. The app reads the file's path from `DATABASE_PATH`, with a default such as
  `data/app.db`. `data/` is in `.gitignore`, so the app creates the folder when it starts. In `docker-compose.yml`, `DATABASE_PATH` points into a named volume
  that the image's non-root user can write to.
- **A new version of the same database** in a finished app may not read the data the old one wrote, and
  `--start-services` can't show that, because it starts empty. Check the image's upgrade notes, and keep the version
  unless the user wants the new one.
- **Changing the database of a finished app:** the stored data doesn't move by itself. Ask whether to move it, and if
  so give that its own item and scenario.
