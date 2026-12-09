# Astral

Astral is a local Python supervisor for the signed-in Codex CLI on Windows.
Run these commands from the Astral folder in PowerShell with Python 3.10+ and
a signed-in Codex CLI on `PATH`.

```powershell
python -m astral ui
```

Start in **Command Centre** with a question or an objective. For example,
`Change "Save" to "Publish" in button.py` or `Append Ready for review to README.md`.
Astral inspects uncertain requests before editing. It checks the resulting
text and Git diff, checks Python syntax where applicable, and records each
stage under the same task. Shared behavior and outstanding checks can require
human review. A workflow runs at most three worker stages.

Use **Add reference file…** in Overview to attach exports from other AI chats.
Markdown, TXT, JSON, YAML, CSV/TSV, HTML, XML, RST, TOML, logs and DOCX are supported.
Attach up to six documents with 24,000 characters in total. Their text is saved
with the attempt and supplied as quoted context to the worker or Savi brief
writer. **Clear** removes the attached files and images before submission.
Savi briefs include the relevant requirements directly. Source-document names
and Astral's stored context stay in task history, while image filenames identify
the visual references to attach in Savi chat.

Paste a fresh Spawn world join prompt into **What shall we build?** and select
**Submit** to link an eligible local provider. Install Bun and the
[official Spawn client](https://www.spawn.co/llms.txt) first with
`bun add -g https://www.spawn.co/agent/spawnco-client.tgz`.
Astral gives Codex first choice and keeps each provider’s credential in its
own directory under the user’s local application data. The Command Centre
shows the account and world standing returned by Spawn’s identity check.

Choose a world in **Spawn & Savi** to set the active world for new objectives.
Overview shows the active world, and Astral restores it after reopening.
An explicit `@owner/world` address in the request takes precedence. With the local
project field empty, a code objective uses this selection or the sole linked
world. Astral checks editor access and opens
or creates the working copy under `.astral/worlds`. Astral automatically
sends verified edits from linked Spawn working copies to Spawn dev for playtesting.
Builders decide when to publish the tested build to live.
Before an objective or manual re-attempt uses a linked Spawn checkout, the
supervisor verifies editor access and fetches dev with that provider's saved
credential. A clean checkout is advanced only by a fast-forward. Dirty trees,
divergent local commits, and files that would be overwritten block the run and
remain available for inspection. The checked dev revision is saved in the
attempt diagnostic. Dev advancing again during execution still blocks a stale
push through the existing deployment check.

The supervisor also retrieves the complete required Spawn reference and includes
it in the worker prompt, including when AGENTS.md names only `spawn ref`.
Workers use the prepared local files. Authentication, remote checks, refresh,
and deployment stay with the supervisor. Inspection remains read-only and an
explicit approval or sandbox failure still stops the attempt.

Command Centre chooses direct work, a Savi handoff, or a mixed workflow by scope
across projects. Bounded code changes, debugging, integration and verification
prefer Astral. Substantial game content, art, level design and engine construction
prefer Savi. Explicit worker choices override these preferences. Savi preference
is a tie-breaker, with no quota or attempt counter. Existing bounded verifiers
can keep a task direct when that is more effective.

Focused objectives use the everyday worker for inspection when the supervisor
has no explicit model override. They skip an extra model review when only
manual or Player Mode checks remain; those checks stay visible and the outcome
is `needs_review`. Shared code dependencies still receive a review stage.
Focused Savi assignments receive one short brief. Follow-up worker assignments
cover the new request, with prior work retained as context rather than assigned
again. Savi is asked to build and report checks, not to delegate work onward.

Agents shows the signed-in Codex account's reported five-hour and weekly
remaining percentages and reset times. It refreshes when opened, every minute
while visible, and after a task. When Codex does not expose a window, Astral
shows Unknown. Reported low allowance biases automatic model selection toward
the focused route. An explicit supervisor choice remains in effect; a backend
report that ordinary usage is unavailable stops a new model stage. These
subscription percentages are separate from per-attempt token usage.

Mixed tasks keep one task ID. Astral prepares and checks its portion first;
failed preparation stops the handoff. Only Savi's construction scope becomes a
brief, with the preparation findings and pending post-build checks retained.
Routing decisions are saved per attempt and shown in Tasks, Agents and CLI
`show`. Historical routes stay unchanged. A local project never inherits an
unrelated last-linked world for a handoff.
When you give feedback on an unfinished task, Astral keeps the original
request and records the latest substantive scope under the same task ID.
A simple "continue" uses that saved scope. A new or expanded instruction is
inspected again. A coordinated edit to two to four existing tracked source
files can then run in one writable stage; Astral checks the Git diff, syntax,
and unexpected files before a Spawn dev push. Dirty workspaces are preserved
for inspection.
Overview and Task History summarize the saved finding, what Astral verified,
and the next action in plain language. The main result stands on its own;
worker JSON and full diagnostics remain available in **Worker output** and
**Attempt details**. The saved SQLite result is unchanged.
When an existing inspection reveals a mixed scope, it can refine the split in
that same call. Explicit worker assignments remain authoritative. Pending checks
that require Savi's finished build stay separate from completed preparation.

Use **Attach images** to add visual references. Astral drafts copyable prompts,
then you paste them and attach the selected files in Savi chat. **Ready to copy**
means a handoff was prepared. It does not mean the work was delivered, built or
verified. Post-build checks remain outstanding until the actual result is checked.

Use **Update Lock-ins** to record the remaining count shown for your Spawn
account. Astral uses the last reported count to recommend a regular prompt or
a deeper Lock In for larger builds. Spawn confirms availability and you start
Lock In in Savi chat.

Open **Spawn & Savi** to see saved provider links and the latest handoff for a
world. Select a prompt to copy it again. Select a reference to preview it,
double-click it to enlarge it, or use **Copy image** to paste it into Savi chat.
Task History's **Images** tab links to the reference images saved for each
attempt. Revised handoffs retain earlier attempts' generated files separately.
New handoffs assign each generated image to the prompts that need it and include
its filename and purpose in those prompts. The image list's **Attach to** column
shows the prompt numbers. Supplied images used only as background are marked
**Context only**. Older images without saved assignments show **Unreported**.
Distinct build stages can use up to eight ordered prompts. An invalid drafting
response gets one correction attempt, then a specific saved failure if it still
cannot be used.
The Lock-in card uses the creator report for the selected world's owner.
The desktop app uses a read-only Codex call to draft a task-specific brief and
describe up to three visual references when useful. Reference images use the
signed-in Codex CLI's built-in image tool and are saved with the handoff.
The image path uses the existing Codex sign-in. Missing tool access, timeouts,
and image retrieval failures appear in the diagnostic. Image-call usage is
saved separately in the attempt details when reported.

Overview searches the selected world or project's saved history using local word
matching. It ranks relevant attempts by shared terms and recency, includes recent
context for follow-ups such as “change that,” and looks for newer feedback on
matched tasks. Mention a task ID to look up that task within the same scope.
Direct work and Savi drafting receive up to 6,000 characters of quoted recall,
including source citations and excerpts of up to 420 characters each (before
quoting). The current request and attachments take priority. **Attempt details**
shows why each excerpt was selected and links to the exact source attempt.
Explicitly reused reference documents have a separate attachment budget and
show their source in the receiving attempt. Large model inputs travel over
stdin to stay within Windows command-line limits. Failed
brief generation appears as a failure and disables prompt copying.
Follow-ups such as “I forgot to say this needs to be a Lock-in” revise a saved
Savi handoff under the same task ID, preserving reference documents and images.
This works after reopening. Start a request with **New task** or **New topic**
to begin with fresh context. Switching worlds scopes context to the newly
selected world. Astral assesses initial builds and substantial game foundations
for Lock In, using the creator's reported balance. Copying a Lock In prompt
leaves activation in the creator's Savi chat.

Start new work in **Overview → Command Centre**. In **Tasks**, select a saved
task to inspect each attempt’s verification, answer, and diff. The UI uses the
same Astral history as the command line.

Use **Your feedback → Save feedback** to save a correction on a finished task
without starting a run. Relevant corrections can be recalled for related work.
For a Savi handoff, **Revise handoff** drafts another attempt under the same
task ID with the correction and prior references. Astral checks declared phase
dependencies before offering a multipart brief. It can use a clean local world
checkout when its commit matches Spawn dev. Otherwise the brief asks Savi to
check uncertain prerequisites in dev.

When a task is awaiting review or clarification, choose **Continue task with feedback…** in
Tasks (or open **Your feedback**), enter your answer or requested adjustment,
and click **Continue task**. This continues the latest result under the same
task ID using its saved request, findings, and reference context. Earlier
attempts and the original objective are preserved. Your feedback is saved on
the new attempt and appears in its details and CLI `show` output. Feedback
does not by itself mark checks passed or confirm deployment. Existing execution
and verification limits still apply. **Re-attempt task** separately repeats the
saved request without adding review feedback.

Direct objectives can now move from read-only inspection to a writable edit
without asking the creator to supply literal source text. Inspection proposes
an exact patch to one existing tracked source/text file; Astral validates its
scope and current contents, then runs the Codex Edit stage with workspace-write
permissions. The resulting file must match the planned result and Git changes
must stay within that file. Python, JSON, and JavaScript get fixed syntax checks
(JavaScript requires Node.js). Unexpected changes, missing edits, failed checks,
and execution blockers preserve the workspace and prevent deployment. Real
clarification questions and explicit inspect-only requests still wait for your
feedback. Player Mode checks remain separate from local verification and a
confirmed dev push.

The history shows each task’s project, latest status, and last update in UTC.
Select a failed or incomplete edit and use **Re-attempt task** to run the saved request
and verification rule again. Leave the model override blank to reuse the
previous selection. Each retry appears as a new attempt under the original
task. Explicit sandbox startup and approval failures appear in the saved
diagnostic alongside the Git verification result.

In **Tasks**, select a task and choose **Re-attempt task** below its timeline.
Savi briefs, objective workflows and smoke tests can create another numbered
attempt under the same task ID. The original request and saved references are
reused. Eligible verified edits use the existing retry checks. The button
shows a blocking reason for active attempts or records that cannot be replayed.
Savi and edit retries reuse the previous model unless an override is entered.
When the creator reports zero Lock-ins, briefs and clipboard copies use regular
prompts, including when an older saved brief was prepared with a Lock-in.

**Agents → Agents & Usage** shows the configured Codex routes and reported tokens for
each saved attempt, including failures and retries. Select a row to see its
cached input and reasoning counts, then use **Open task & attempt** to inspect
the original result. The totals include reported values, and the missing-data
count includes attempts without an input or output count.
The provider workforce groups configured preferences, discovered models, and
models reported by saved runs. **Refresh discovery** uses Codex's model catalog.
The main Agents view shows **Active routing rules** alongside the workforce.
Provider, requested model, reported model, and stage are the first usage columns.
The newest attempt is selected initially so its full decision is visible below.
An explicit request for Astral or Codex to do the work bypasses the automatic
Savi handoff, including a follow-up saying to do the work yourself.
Codex model reporting reads lifecycle events and, when available, the matching
run's local turn metadata. A missing report stays **Unknown**; historical model
choices are never reconstructed from current preferences.
The **Routing preferences & totals** tab contains supervisor controls and usage
totals. Provider availability describes local CLI evidence and discovery results.

**Settings** edits the supervisor provider and model plus the everyday and stronger
Codex worker preferences. **Save changes** validates the whole form.
Both worker dropdowns use the discovered Codex catalog. **Refresh available
models** updates it without inference. You can also type a verified ID, or clear
the field to remove the preference. The optional stronger preference currently
applies to CLI `run --complex`; objective inspection and review use the supervisor.
**Discard unsaved edits** restores saved values. The saved behavior panel uses
the execution routing rules and cached model discovery. Changes apply to the
next task or retry. A running objective keeps its settings for all remaining
stages, and manual retry normally reuses the previous attempt's model.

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

When worker model IDs are unset, Astral reads the model list from your signed-in
Codex CLI. Focused work starts with Luna when available. Sol and Terra cover
general and visual worker routes. Inspection and review use the supervisor,
which defaults to Astra when available. Change the provider or enter a model ID
under **Agents & Usage**, then choose **Save supervisor**. Clear the model field
to use the selected provider’s default.

Claude Code can supervise from a bounded set of project excerpts and the working
diff. It requires a separately installed and signed-in native CLI. The Codex
worker handles edits and image processing. Provider adapters are registered in
`astral/providers.py`. Attempt history records the requested model and its
provider in the routing reason.

Command Centre gives answers up to 5 minutes, edits up to 10 minutes, and
inspections and reviews up to 15 minutes per stage.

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
