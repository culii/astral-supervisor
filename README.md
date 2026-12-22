# Astral Supervisor

Astral is a Windows desktop app and command-line tool for supervising AI coding tasks. It records what the user asked for, routes the work to Codex, and checks the resulting Git changes against the task requirements. Each attempt leaves a local record you can inspect after a restart.

**Python 3.10+ · Tkinter · SQLite · Git · Codex CLI**

[Try the offline demo](#try-the-offline-demo) · [Development history](#development-history) · [Explore the code](#engineering-decisions) · [Read the user guide](docs/guide.md) · [Browse the tests](tests/)

## How a verified edit works

Suppose you ask Astral to add `Ready for review` to `notes.txt`. In single-file mode, Astral checks that the worktree is clean and the line is absent before it starts Codex. Afterwards, it checks the changed paths and reads the file. If Codex also edited the README, verification fails even if the requested line is present.

```mermaid
flowchart LR
    A[Desktop or CLI] --> B[Plan task]
    B --> C[Select model and effort]
    C --> D[Run Codex]
    D --> E{Verify Git changes}
    E -->|Pass| F[Show verified result]
    E -->|Fail| G[Show evidence for review]
    F --> H[(SQLite history)]
    G --> H
```

These checks establish that the edit met the specified rule. Behavioural changes still need tests or a playthrough.

## Try the offline demo

On Windows with Python and Git installed, run the following in PowerShell. The preview uses a hypothetical model and simulated allowance. It makes no model calls and needs no account.

```powershell
git clone https://github.com/culii/astral-supervisor.git
cd astral-supervisor
python -m astral preview --scenario healthy --candidate example-model:low,medium "Check the menu"
```

Look for the proposed effort level and the explanation below it. On a fresh checkout, Astral reports low confidence because it has no comparable past runs. Run the same command with `--scenario low-weekly`. The simulated weekly balance drops from 72% to 8%. Compare the weekly pressure estimate and the reason Astral gives for keeping effort low.

## Engineering decisions

| Problem | Implementation |
| --- | --- |
| How do you check an agent’s work? | [Edit verification](astral/edit.py) compares the worktree with the declared file and content constraints. [Multi-file checks](astral/multi_edit.py) handle broader changes. |
| How much reasoning effort should a task use? | The optional [adaptive selector](astral/selection.py) weighs supported effort levels, allowance and evidence from comparable tasks. [Budget checks](astral/budget.py) limit calls. |
| What survives an interrupted session? | [SQLite storage](astral/storage.py) keeps numbered attempts and task history. A separate workspace reservation serialises checkout operations across processes. |
| What if a deployment loses its confirmation? | [End-to-end tests](tests/test_creator_journeys.py) cover interrupted pushes, restart recovery and safeguards against repeating an unconfirmed edit. |

## Development history

The [commit history](https://github.com/culii/astral-supervisor/commits/main/) follows Astral from a command-line prototype to a desktop supervisor. These changes show how the design evolved.

| Milestone | What changed |
| --- | --- |
| [First working prototype](https://github.com/culii/astral-supervisor/commit/741d44ebd23d490a39c0c4ed161765e5e3e9f196) | Run a task, check the result and retry manually. |
| [Desktop interface](https://github.com/culii/astral-supervisor/commit/c40070f77a4cc6a65a12d579a5a81d0493178f13) | Browse saved tasks and launch work from a Tkinter window. |
| [Persistent execution plans](https://github.com/culii/astral-supervisor/commit/8aefa96fe0d91fcb1a0928dc2bd9cde05ce81981) | Save progress across steps and check whether interrupted work can resume. |
| [Adaptive routing](https://github.com/culii/astral-supervisor/commit/e7fed3ad0a19a6c8fd6b1ce9f280e4774774e142) | Use resource limits and execution history to guide model and effort selection. |

## Run the desktop app

Use Python with Tkinter and a signed-in Codex CLI on your PATH. Astral uses the Python standard library. JavaScript syntax checks also require Node.js.

```powershell
python -m astral ui
```

In **Overview**, select a clean Git project. Start with a read-only request such as *“Explain how this project starts. Don’t edit anything.”* Open **Tasks** to inspect the result.

Astral also supports [Spawn game projects](docs/guide.md#spawn-setup). It can prepare a build brief for manual transfer to Savi, then check the returned changes against the development revision.

> [!IMPORTANT]
> Eligible verified edits to linked Spawn worlds are automatically pushed to **dev**. Publishing to **live** remains a manual decision.

## Run the tests

```powershell
python -m unittest discover -s tests -v
```

The [creator journey tests](tests/test_creator_journeys.py) exercise complete workflows using temporary Git repositories, disposable databases and simulated providers.

## Project status

This public edition preserves the original development dates and code changes. Private planning notes and personal email addresses have been omitted. Standalone development is paused. The [user guide](docs/guide.md) covers setup, execution plans, retries, model selection and troubleshooting.
