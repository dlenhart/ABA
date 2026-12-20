# ABA Plan 12: Any Database — Implementation Plan

> **Status: built and reviewed 2026-12-20; no real app build yet (step 7).** The user's rules: **tests after implementation, never TDD; never commit.**

**Goal:** `/aba:plan` asks which database the app should use, and ABA builds with the answer. A database ABA has
never heard of needs no change to ABA.

## What the user sees

Planning asks one question, with a recommendation for this app and the reason:

| Answer | What ABA does |
|---|---|
| None | No service |
| SQLite (a file) | No service. The app reads the file's path from `DATABASE_PATH` |
| Postgres or Redis | As today |
| MySQL, MariaDB, or MongoDB | Uses a ready-made recipe |
| Anything else with a Docker image | Claude writes the same kind of recipe from the image's documentation |
| A hosted database (Supabase, DynamoDB, ...) | Builds against a local equivalent; the real address is set when the app is deployed. With no local equivalent, planning says ABA can't build it |

Before `approve` is offered, ABA starts the chosen database for real and checks that it answers. A wrong recipe is
fixed during planning, so it can't stop the build afterwards.

## Design

### 1. Plan contract (`aba/plan.py`, `schema/plan.schema.json`)

`services` accepts two shapes. Today's `{name: postgres, version: "16"}` is unchanged. The new one describes any image:

```yaml
services:
  - name: mysql
    image: mysql:8.4                 # a tag is required, and not `latest`
    port: 3306
    data: /var/lib/mysql             # kept in a volume between runs; optional
    environment:                     # what the image needs at startup
      MYSQL_DATABASE: app
      MYSQL_USER: app
      MYSQL_PASSWORD: "{password}"
      MYSQL_ROOT_PASSWORD: "{admin_password}"
    command: []                      # optional arguments for the image
    health: [mysql, -h, 127.0.0.1, -uapp, "-p{password}", app, -e, "SELECT 1"]   # optional, see below
    connection:                      # what the app and its tests read
      DATABASE_URL: "mysql://app:{password}@{host}:{port}/app"
```

- ABA fills in `{password}`, `{admin_password}`, `{host}`, and `{port}`. Any other placeholder is refused.
- With no `health`, ABA waits until the port accepts connections, because some images contain no client or shell.
- Refused: an unknown key, a relative `data` path, two services setting the same variable, a variable ABA or the
  workbench relies on (`ABA_*`, `PATH`, `NODE_OPTIONS`, ...), and the names `postgres`, `redis`, and `workbench`.
- There are no keys for mounts, host ports, or privileges, so a plan can't ask for them.

### 2. Starting services (`aba/runtime.py`)

- A **Strategy** per kind of service: Postgres (with its restricted `app` role), Redis, and the described image. Each
  supplies its run arguments, health check, and connection variables. `ServiceManager` keeps the shared steps.
- Passwords are generated per service in `services.env` and blanked out of reports, as today.
- Service containers get a label, and cleanup goes by the label. Today it only knows the names `postgres` and `redis`.
- Described images get a process and memory limit.

### 3. Trying the database during planning (`aba/cli.py`)

`aba check --start-services` starts each service with a temporary name, network, and volume, waits for its health
check, reports the container's last log lines if it fails, and removes everything. It uses no Claude usage. The first
time, it downloads the image. Plain `aba check` still needs no Docker.

`aba approve` lists each described image, so the user sees what will run.

### 4. Planning and prompts

- `skills/plan/databases.md` (new): the question, the recipes, how to write one, SQLite, and hosted databases. The
  skill reads it only when the app stores data. `/aba:feature` uses it too.
- `SKILL.md` and `architecture.md` stop saying "Postgres and Redis only".
- The coder and QA prompts name the variables this plan sets, in place of the fixed `$DATABASE_URL` and `$REDIS_URL`.
- A command-line client beyond Postgres's and Redis's goes in `aba/workbench.Dockerfile`, only if the app needs it.

### 5. Docs

`README.md` (one plain sentence), `docs/reference.md` (contract, security model, cleanup commands), `HANDOFF.md`.

## Security: what changes

| | Postgres today | Described image |
|---|---|---|
| Private network, no host ports, no new privileges | Yes | Yes |
| Generated password, kept outside the repo | Yes | Yes |
| The app's account can't run programs in the database container | Yes, the `app` role | **Not guaranteed.** The MySQL and MariaDB recipes use a limited account; others depend on the image |

If an agent did get into a database container, it would be in a container with no host mounts, ports, or added
privileges, on the same network the workbench is on. The reference will say so.

## Edge cases

| Case | Handling |
|---|---|
| Plans already approved with `postgres` or `redis` | Unchanged: the approval hash covers the file's text, and that shape stays valid. A test checks it |
| Changing the database of a finished app | Allowed through `/aba:feature`. The old data isn't moved unless the plan has an item that does it; planning asks |
| A new major version with an old data volume | Can fail to start. `--start-services` uses an empty volume, so it can't catch this; the error names the volume |
| The image has no build for this Mac's processor | The check fails during planning with Docker's message |
| pgvector, PostGIS | Described images with their own names |
| SQLite | The file must be in `.gitignore` (ABA keeps ignored files when it discards a step) and in a named volume when packaged |
| Two databases | Each names its own variables |

## Decisions to confirm

1. **Keep Postgres and Redis built in, and describe everything else.**
   - *Recommended.* Existing plans keep working, Postgres keeps its restricted role, and a new database is a text
     recipe, not an ABA release.
   - *A built-in preset per database:* shorter plans, but "any database" would still mean "any that ABA added".
   - *Describe everything, Postgres included:* one code path, but it loses the restricted role or needs setup scripts
     in the plan.
2. **Start the database during planning.** Recommended: otherwise the first real test of a recipe comes after
   `approve`, when nobody is there to fix it. The cost is an image download while planning.
3. **Accept the weaker account guarantee** for described images, documented as above.

## Steps

1. Plan contract, its rules, and the schema.
2. Service strategies, credentials, labels, limits.
3. `aba check --start-services`, and the images listed by `aba approve`.
4. Prompts, skills, recipes.
5. Tests: unit tests for each rule and strategy; every recipe in `databases.md` is loaded through the plan model;
   with real Docker, MySQL, MariaDB, and MongoDB start, accept a login from the workbench, and keep data across a
   restart; a broken recipe leaves nothing behind.
6. Docs, then one fresh-context review, and fix what it finds.
7. One real build on Sonnet with MySQL or MongoDB, only after asking: it spends the user's usage.

## Not included

Databases that need several containers (a replica set, a cluster), and moving data between databases automatically.
