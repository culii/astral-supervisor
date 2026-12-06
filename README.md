# Astral

Astral is a local Python supervisor for the signed-in Codex CLI on Windows.
Run these commands from the Astral folder in PowerShell with Python 3.10+ and
a signed-in Codex CLI on `PATH`.

```powershell
python -m astral ui
```

Use **Overview & Tasks** to choose a local Git repo, fill in the edit and its
exact-line verification rule, and review the route before running. Select a
saved task and attempt to inspect its verification, answer, and diff. The UI
uses the same Astral history as the command line.

```powershell
python -m astral smoke
python -m astral show 'TASK_ID'
```

Replace `TASK_ID` with the printed task ID. The read-only smoke test passes
when Codex exits with code 0 and its trimmed final answer is `ASTRAL_OK`.

For an edit, choose a clean Git worktree and a UTF-8 file within it. The
expected line must be absent, and the path is relative to the repo root. The
file may be new.

```powershell
python -m astral run --project 'C:\Projects\example' --expect-file 'notes.txt' --expect-line 'Ready for review' 'Append Ready for review to notes.txt.'
python -m astral show 'TASK_ID'
```

The edit runs with workspace-write permissions in the selected repo. It passes
when Codex exits with code 0, writes a final answer, and changes only the
expected file, which must contain the exact line. Astral leaves the working
tree available for diagnosis when verification fails. Edit records and Git
diffs are saved in `.astral/tasks.sqlite3` under the Astral folder. `show`
reopens those results without launching Codex.

Retry a failed or incomplete edit with its original task ID.

```powershell
$taskId = 'TASK_ID'
python -m astral retry $taskId
python -m astral show $taskId
```

Retry uses the saved request and verification rule. It requires a clean repo
and the expected line to be absent. If either check blocks the retry, the
worktree and attempt history are preserved. `show` lists each attempt in order
with its outcome, verification, and diff.

## Model selection

Use `run --model ID` to select a model for one edit, or
`retry TASK_ID --model ID` to change the model for a retry. A retry without an
override reuses the previous request, including delegation to the Codex CLI
default. Each attempt records the requested model and selection reason.
`show` displays the actual model and token counts if Codex reports them.

To set local defaults, first test each intended ID with your signed-in CLI from
the Astral folder. Replace `VERIFIED_MODEL_ID` with the ID you want to check.

```powershell
$modelId = 'VERIFIED_MODEL_ID'
codex exec --sandbox read-only --model $modelId 'Reply with exactly ASTRAL_OK.'
```

Put the verified IDs in `.astral/models.json` under the Astral folder. The file
stores model preferences. Codex continues to manage its sign-in separately.

```json
{
  "everyday_model": "VERIFIED_EVERYDAY_ID",
  "stronger_model": "VERIFIED_STRONGER_ID"
}
```

Omit either setting if you have no verified ID for it. New single-file edits use
the everyday model. Add `--complex` to `run` to select the stronger model when
configured. If it is unset, Astral uses the everyday model or delegates to the
CLI default. An explicit `--model` takes precedence over routing. `smoke`
continues to use the Codex CLI default.

Runs default to a 120-second timeout. Use `--timeout 60` with `smoke` or `run`
to change it for that invocation.
Astral saves the final answer and reported token counts. Raw subprocess logs
and sign-in credentials stay out of the task database.

Run the tests with `python -m unittest discover -s tests -v`. Astral has no
third-party Python dependencies.
