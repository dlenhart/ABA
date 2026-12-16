# ABA Plan 8: Security Fixes Before Release — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (Native, then one fresh review on Opus). The user's rules: **tests after implementation, never TDD; never commit.**

**Goal:** Close the security gaps deferred from Plans 3 and 4, which the user made a release requirement: what an agent (or a test it wrote) inside the workbench could do to the host, the services, or ABA's own judgment.

**Architecture:** All changes are in the runtime (stage 4: how containers start, how ABA reads what they wrote, how service credentials are made) plus the one place verify reads a report. No new modules.

**Spec:** `docs/superpowers/HANDOFF.md` "Still-open deferred minors" (the security ones) and work list item 4; design §3 (guardrails).

## The fixes

| # | Gap | Fix |
|---|---|---|
| 1 | The workbench runs with Docker's default capabilities and can gain privileges through setuid programs | `--security-opt no-new-privileges` and `--cap-drop ALL`, adding back only what builds as root need: `CHOWN DAC_OVERRIDE FOWNER FSETID KILL SETGID SETUID NET_BIND_SERVICE`. Drops `NET_RAW` (raw sockets, spoofing), `MKNOD`, `SYS_CHROOT`, `SETPCAP`, `SETFCAP`, `AUDIT_WRITE`. Postgres and Redis containers get `no-new-privileges` (their entrypoints only drop privileges, which it allows) |
| 2 | `read_report` follows symlinks on the host: a test could make its report a link to `~/.ssh/id_rsa`, and ABA would read that file into the feedback it hands agents | Open reports with `O_NOFOLLOW` and require a regular file; anything else fails the gate with `the report at <name> isn't a regular file (refused)` |
| 3 | The credentials file is created with the default mode and `chmod`ed after, so it is briefly readable by others | Create it with `os.open(..., O_CREAT \| O_EXCL \| O_WRONLY, 0o600)` |
| 4 | The app connects to Postgres as the superuser, which can run programs in the service container (`COPY ... TO PROGRAM`) and read its files | After Postgres is healthy, ABA (as the superuser, whose password never leaves the credentials file) creates an `app` role with no superuser rights and makes it owner of the `app` database and its `public` schema. `DATABASE_URL` uses `app`. Idempotent; a second password key is added to an existing credentials file |

## Calls made in this plan (check these)

- **Capabilities by allowlist** rather than dropping a few: a new default capability in a future Docker doesn't quietly reach agents. The kept set is what package installs, file ownership, and killing processes (quiesce) need as root. If a real build breaks, the Docker suite and the end-to-end run will show which capability, and it is added with a reason.
- **Existing Postgres volumes keep the old owner.** Tables created before this change stay owned by the superuser, so `app` can't alter them. No real build has used Postgres yet; the fix applies to new volumes, and the README says to remove an old volume (`docker volume rm aba-<repo>-postgres-data`) if one exists.
- **Not in this plan** (for the release list, or later): pinning the base image by digest and checking the gitleaks download's checksum (supply chain, see the release plan's decisions); quiescing service containers; the old-image pile-up.

## Review Focus

1. A Playwright browser in the workbench with the reduced capabilities (Chromium's sandbox). Expected fine: Playwright runs Chromium without its sandbox as root. The Docker suite and an end-to-end web build confirm.
2. `apt-get install` inside the workbench (an app's `workbench.Dockerfile` runs at image build, not under these flags; but a coder might run `apt-get` at run time): needs `SETUID`/`SETGID` (apt drops to `_apt`), which are kept.
3. A report that is a symlink to a file inside the reports folder itself: still refused (no symlinks at all).
4. The `app` role on a database whose `app` role already exists: no error, password unchanged.
5. A credentials file that already exists with other keys: kept, new key appended, mode stays `0600`.

---

### Task 1: Containers (fix 1)
**Files:** `aba/runtime.py` (`WORKBENCH_CAPABILITIES`, `SECURITY_ARGUMENTS`; `DockerWorkbench.start`, `ServiceManager` run arguments). **Tests:** `tests/test_runtime.py` asserts the flags on the workbench and both services' `docker run`; `tests/test_runtime_docker.py` adds `test_workbench_cannot_open_raw_sockets` (`python3 -c "import socket; socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)"` fails with a permission error) and `test_workbench_root_can_still_chown_and_kill`.

### Task 2: Reports (fix 2)
**Files:** `aba/runtime.py` (`DockerWorkbench.read_report`, new `UnsafeReport(ValueError)`), `aba/verify.py` (the two callers turn `UnsafeReport` into a failed gate / scan finding). **Tests:** `test_runtime.py`: a symlinked report (to a file outside, and inside, the reports folder) raises `UnsafeReport`; a FIFO raises; a normal file reads. `test_verify.py`: a gate whose report is unsafe fails with the refusal text and doesn't contain the target's contents.

### Task 3: Credentials and the Postgres role (fixes 3, 4)
**Files:** `aba/runtime.py` (`load_or_create_credentials`, `ServiceManager` start and `service_environment`). **Tests:** `test_runtime.py`: new file is created `0600` with no window (assert `os.open` flags via a spy, and the final mode); an existing file gains `POSTGRES_APP_PASSWORD` and keeps its keys; the role SQL is run after the health check and is idempotent (`CREATE ROLE` guarded by `NOT EXISTS`); `DATABASE_URL` uses `app`. `test_runtime_docker.py`: `test_postgres_app_role_is_not_superuser` (`SELECT rolsuper FROM pg_roles WHERE rolname = 'app'` is false; `app` can create a table).

### Task 4: Docs
README "Security model" gets these four (written fully in the release plan); HANDOFF moves them from "deferred" to done; design §3 notes the flags. **Run** `uv run pytest -q`, then `ABA_RUN_DOCKER_TESTS=1 uv run pytest tests/test_runtime_docker.py -v` (real Docker, no Claude usage; builds the image if needed).

## Verification by the user (final testing session)

One end-to-end build (costs usage; Sonnet) of a small web app with Postgres, so the reduced capabilities, a browser, and the `app` role are exercised together.
