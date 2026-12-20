<p align="center">
  <img src="ascii-logo.png" alt="ABA: App Builder Automation" width="291"><br>
  <em>(App Builder Automation)</em>
</p>

<p align="center">
  <a href="https://github.com/dlenhart/ABA/actions/workflows/test.yml"><img src="https://github.com/dlenhart/ABA/actions/workflows/test.yml/badge.svg" alt="tests"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
</p>

<p align="center"><strong>Plan an app with Claude. Approve the plan. Walk away while it gets built.</strong></p>

ABA turns a conversation into a working, tested app. You describe what you want in Claude Code, and answer
some questions. Then a team of AI agents writes the code, reviews it, and tests it, until everything you
agreed on works.

**You only take part in the planning.** The agents handle the rest, and stop only if they need something from
you, like a password, or get truly stuck.

## What you can build

| Kind | Examples |
|---|---|
| **Web apps** | Notes, a recipe box, a habit tracker, a small dashboard |
| **APIs** | A link shortener, a webhook receiver, a backend for another app |
| **Command-line tools** | A file renamer, a CSV converter, a report generator |

**You pick the database:** Postgres, MySQL, MongoDB, Redis, SQLite, or any other with a Docker image.

Apps come packaged to run with Docker. Later, you can ask ABA to add, change, or remove features.

**What it can't do:**

- **Work on your existing projects.** It can only change apps that ABA built.
- **Make phone or desktop apps. (yet)**
- **Put your app online.** It runs on your Mac, and hosting it somewhere is up to you.

## How it works

1. **You plan.** Claude asks about your idea, offers a few ways to build it, and writes down exactly what
   "working" means.
2. **You approve.** Nothing is built until you type `approve`.
3. **The agents build.** For each piece of the app, one agent writes the code, a second reviews it, and a third
   tests it. Problems go back to be fixed.
4. **ABA checks.** It runs the tests itself, instead of taking the agents' word for it, and tests the
   finished, packaged app too.
5. **You get a report,** and an app you can run.

## Get started

### What you need

- A Mac
- [Docker Desktop](https://www.docker.com/products/docker-desktop/), running
- [uv](https://docs.astral.sh/uv/), a tool manager ABA is installed with (`brew install uv`)
- [Claude Code](https://claude.com/claude-code), signed in with a Claude subscription

> [!IMPORTANT]
> ABA runs Claude many times, unattended, on your own subscription. Read
> [Before your first build](#before-your-first-build).

### 1. Install the plugin

In Claude Code, type these one at a time:

```
/plugin marketplace add dlenhart/ABA
```

```
/plugin install aba@aba
```

### 2. Make a folder for your app

In a terminal:

```
mkdir my-app
cd my-app
git init
claude
```

### 3. Describe your app

In Claude Code:

```
/aba:plan a web page to add short notes and list them, newest first
```

The first time, it gives you one command to run in a terminal, which finishes the setup. After that, just
answer its questions.

### 4. Approve it

When the plan is ready, Claude shows you a summary. To build it, type:

```
approve
```

Keep Claude Code and Docker open while it builds. You'll get a notification when it's done. The first build
takes several minutes longer, because it downloads about 4 GB of tools.

### 5. Run your app

In another terminal, in your app's folder:

```
aba start .
```

For a web app, open the address shown in `aba/REPORT.md`. Press `Ctrl+C` to stop it. For a command-line
tool, the report gives you the command to use instead.

## Change your app later

Open Claude Code in your app's folder and say what you want:

```
/aba:feature let notes be up to 500 characters
```

Before you approve, it shows you **what the change would alter, remove, or break**. After that, the agents
build it, retest the whole app, and update any old tests that no longer fit.

## If it stops

Open Claude Code in your app's folder and type:

```
/aba:resume
```

It tells you what happened and what to do next. Finished work is always saved.

| Why it stopped | What to do |
|---|---|
| You closed Claude Code or your laptop | Resume, and it carries on |
| You reached your Claude usage limit | Resume once your limit resets |
| Docker isn't running | Start Docker Desktop, then resume |
| The agents are stuck | Resume, and Claude helps you sort it out |

## What it costs

Builds count against your Claude plan's usage limits. To build with Claude Sonnet, type `approve sonnet`.
These are ABA's estimates for real builds on Sonnet, at API prices:

| Build | Estimate |
|---|---|
| A one-piece command-line tool | $0.33 |
| A word counter (command line, 3 pieces) | $0.84 |
| A tip calculator (command line, 3 pieces) | $2.06 |
| A notes web app with a database (3 pieces) | $2.51 |
| Adding a delete button to that notes app | $0.70 |
| Raising its note length limit | $0.26 |
| Adding pinned notes to it | $0.76 |

## Before your first build

**Is it allowed on your plan?** Anthropic's consumer terms restrict automated use of a personal subscription,
and nothing we found settles whether unattended runs like ABA's are fine. Please
[read what the terms say](docs/reference.md#usage-and-terms) and decide for yourself.

**Can it spend extra money?** If you've turned on extra usage for your Claude plan, a build keeps going past
your limit and is billed. If you haven't, it stops and waits.

**Is it safe?** Agents run their commands inside a Docker container, not on your Mac, and can change only
your app's folder. But be aware:

- Agents **can reach the internet and your local network**, so data they can see could leave your Mac.
- They install public packages that **nobody has vetted**.
- Agents read your global `CLAUDE.md`, so **don't keep secrets in it**.
- The finished app is written by AI. **Review it before you put it online or trust it with real data.**

The [security model](docs/reference.md#security-model) explains what is and isn't protected.

## Commands

Inside Claude Code:

| Command | What it does |
|---|---|
| `/aba:plan` | Plan and build a new app |
| `/aba:feature` | Add, change, or remove something in an app ABA built |
| `/aba:resume` | See where a build stands, and continue it |
| `/aba:help` | List every command |

In a terminal, from your app's folder:

| Command | What it does |
|---|---|
| `aba doctor` | Check that your Mac is ready |
| `aba status .` | See where the build stands |
| `aba run .` | Build, or continue a build, without Claude Code open |
| `aba start .` | Run your finished app |
| `aba help` | List every command |

The [reference](docs/reference.md) has the rest, including how to write a plan by hand.

## Learn more

- [Reference](docs/reference.md): commands, the plan format, files, Docker cleanup, and security in detail
- [Design](docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md): how ABA works inside, and why
- [How it was built](docs/superpowers/): every plan and handoff note, written with Claude Code
- [Working on ABA](docs/reference.md#working-on-aba-itself): set up a copy, run the tests, find your way around

**Status:** v0.2. Mac only. [MIT license](LICENSE).
