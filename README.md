# Astral

Astral is a Windows desktop app for working on Git projects and Spawn worlds with the Codex CLI. Describe a change in **Overview**, then follow the work through verification, playtesting or a copyable Savi brief.

[Quick start](#quick-start) · [Example requests](#example-requests) · [Spawn setup](#spawn-setup) · [Savi handoffs](#savi-handoffs) · [Feedback and retries](#feedback-and-retries) · [Execution plans](#execution-plans) · [Memory](#memory) · [Models and usage](#models-and-usage) · [CLI](#cli) · [Troubleshooting](#troubleshooting)

## Development status

Standalone Astral Supervisor development is paused. This repository preserves the Windows desktop app and CLI, including private Savi handoffs, change reports and dev verification. Savi prompts still travel through private chat by manual transfer. See [the Phase 2 record](ASTRAL_DEVELOPMENT_PROGRESS.md) for delivered and deferred work and [the migration notes](SPAWN_CODEX_SKILL_MIGRATION.md) for components a future Spawn Codex skill can reuse.

## Quick start

You'll need **Windows**, **Python 3.10+ with Tkinter**, **Git** and a **signed-in Codex CLI** on your PATH. No third-party Python packages are required. JavaScript syntax checks also need Node.js.

Open PowerShell in the Astral folder and launch the desktop app.

```powershell
python -m astral ui
```

1. Open **Overview → Command Centre**.
2. Enter the full path to a clean Git repository in **Local project**, or [link a Spawn world](#spawn-setup).
3. In **What shall we build?**, try `Inspect the save button and explain what happens when I click it. Don't edit anything.`
4. Check the displayed target and select **Submit**. Follow the current stage and routing decision beside the input.
5. Open the result in **Tasks** to see what Astral found, what it checked and what needs your input.

> [!IMPORTANT]
> Astral automatically pushes eligible verified edits to **Spawn dev**. Builders decide when to publish to **live**. A Savi brief requires a separate manual handoff.

### Find your way around

| Screen | Go here to… |
| --- | --- |
| **Overview** | Start a request, attach files or images, and see current work. |
| **Agents** | Check model availability, routing decisions, usage and allowance resets. |
| **Spawn & Savi** | Switch worlds, check linked handles, copy prompts and update Lock-ins. |
| **Tasks** | Inspect an attempt, open dev, give feedback or retry. |
| **Memory** | Search earlier work in the selected project or world. |
| **Settings** | Change the supervisor and worker preferences for future work. |

## Example requests

Describe the outcome in Overview. Astral can choose the worker, or you can name a worker for the whole task or for specific parts. Asking Astral to decide keeps all four routes open.

| Route | Try this in Overview | What to expect |
| --- | --- | --- |
| **Direct** | Fix the boss taking damage twice. | Astral inspects the existing logic and checks any bounded edit. |
| **Savi** | Build a decorative garden beside the lobby. | Astral prepares a brief for you to share with Savi. |
| **Mixed** | Build an arena and integrate custom combat mechanics. | Astral checks what the game already supports and separates construction from any integration that needs its own work. |
| **Read-only** | Investigate the broken checkpoint without changing anything. | Astral reports findings without applying edits, preparing a handoff or deploying. |

Straightforward requests use local rules. For uncertain objectives the existing inspection can revise the route before editing or drafting. For example, a moving platform might need a single setting enabled, a new scene built, or both geometry and custom movement logic. Astral checks the implementation and relevant project history. It favours one worker when possible. Savi breaks ties for construction.

For a fixed sequence, name the worker at each change of responsibility. Try *“Savi build a blue gate named NorthGate then Astral integrate scoring then Savi build a scoreboard named ScoreSign.”* The first brief covers the gate. After the gate is verified and scoring is integrated, you get a separate scoreboard brief. Transfer each handoff privately. You can report Finished directly.

**Tasks → Attempt details** shows the reasoning, evidence and ordered responsibilities. When integration depends on new geometry, Astral waits for the delivered files before integrating. Model choice and reasoning effort are separate from worker assignments. With the default settings, low allowance favours focused calls. A reported balance of zero Lock-ins still permits ordinary Savi prompts.

### Attach supporting material

- **Add reference file…** accepts up to six documents totalling 24,000 characters. Use Markdown, TXT, DOCX, JSON, YAML, CSV, TSV, HTML, XML, RST, TOML or logs.
- **Attach images…** adds visual references. **Clear** removes pending documents and images before submission.
- Astral saves reference text with the attempt and supplies it as context to the worker or brief writer. Include only material you're comfortable sharing with the selected provider. Savi prompts carry the relevant requirements directly.

## Spawn setup

**First connection** · Install Bun, then install the [official Spawn client](https://www.spawn.co/llms.txt) in PowerShell.

```powershell
bun add -g https://www.spawn.co/agent/spawnco-client.tgz
```

1. Copy the full join message from Spawn.
2. Paste it into **Overview → What shall we build?** and select **Submit**.
3. Check the provider, handle and world returned by the identity check. Astral links one eligible provider per fresh invite, starting with Codex. Each provider keeps separate credentials.

**Returning to a world** · Choose the world in **Spawn & Savi**. Leave **Local project** empty and check the target in Overview. Astral remembers your selection after restart. To target a specific world, include its `@owner/world` address in the request.

Use one world address per request. If the address conflicts with the managed checkout, select the matching world before trying again. Check the creator and linked editor even when two worlds have similar names.

### Check a direct edit

Open the attempt in **Tasks** and look for three separate pieces of evidence.

| Evidence | What it tells you |
| --- | --- |
| Local verification | Which file, diff or syntax checks passed. |
| Confirmed dev deployment | The change reached Spawn dev. Use **Open Spawn dev** when a verified link is available. |
| Player Mode checks | What still needs testing in the game before publishing. |

A task can show **`needs_review` after a successful dev push**. Check the deployment result before retrying an edit.

Include *“local only”* in the original request to keep the edit off dev. This also works in the CLI `run` instruction. If deployment fails or confirmation is lost, compare the saved diff, local Git history and current dev revision before taking further action. The remote might already have accepted the commit. Astral blocks automatic replay of an unconfirmed push.

## Savi handoffs

**Ready to copy** means Astral prepared a brief. Only you can send the prompts and receive Savi's private replies. Copying text or images leaves monitoring off.

1. Open **Spawn & Savi**, select the world and confirm its linked handle.
2. Select the first prompt and choose **Copy prompt**. Paste it into Savi chat.
3. Check **Attach to** for that prompt number. Select the matching image, double-click to enlarge it, then use **Copy image** to paste the image itself.
4. After sending the handoff, choose **I have started Savi**. With automatic checks enabled and a verified baseline, Astral watches dev while the desktop app is open.
5. Work through the prompts in order. Check each prerequisite before sending the step that uses it. Astral checks the entire assigned brief, including later prompts. A subsequent handoff gets its own baseline and needs its own start action.

| Image label | What to do |
| --- | --- |
| Prompt numbers | Attach the image to those prompts. |
| **Context only** | Keep it as background for Astral. Images with no assigned prompts are omitted from the handoff gallery. |
| **Unreported** | Check the older brief manually for image instructions. |

**Generated references** use the signed-in Codex image tool. Astral can prepare up to three visuals when useful. If an image is missing, check the attempt diagnostic and use the remaining available images.

**Lock-ins** · Use **Update Lock-ins…** to record the remaining count for the selected world's owner, or include *“I have zero Lock-ins remaining”* in your request. Check the owner and update time when switching worlds. A zero, unknown or stale balance uses ordinary prompts. Refresh a positive count after seven days. Only you can activate a Lock-in in Savi chat.

### Check a Savi delivery

In **Spawn & Savi**, use **Savi has finished — Check dev**, **Check again** or **Revise handoff…** as needed. **Handoff baseline** is the starting revision. To see what changed, open the originating attempt and read **Attempt details**. The full action list is in **Tasks → Your feedback → Savi actions** for the active build.

| Action | Effect |
| --- | --- |
| **Savi has started / resume monitoring** | Records that you sent or started the handoff. Starts or resumes checks when the brief has an authenticated dev baseline. |
| **Savi has finished — Check dev** | Saves your report and checks now. Reporting completion cannot pass verification. |
| **Check dev again** | Reads dev again without adding a completion report. If saves are still settling, wait for the next check. |
| **Save Savi response or notes from feedback** | Stores the text you entered separately from verified results. A note cannot trigger integration. |
| **Pause monitoring** | Stops scheduled checks for this handoff. Manual checks remain available. |
| **Confirm construction at …** | Appears for reviewable, uncertain changes. Only use this after checking the construction against every prompt yourself. Astral rechecks that exact revision and the tracked files. This records creator confirmation separately and can release the planned integration. |
| **Revise handoff using feedback** | Drafts a new version with the correction you entered. The previous monitor can no longer advance the task. |

You can also send *“Savi has started”*, *“Savi finished the gate”*, *“Check dev again”*, *“Pause monitoring”* or *“Resume monitoring”* through **Continue task**. Older briefs without monitoring records retain the manual report workflow.

### Returning a change report

Copy from Overview or Spawn & Savi. Astral appends a versioned **ASTRAL RETURN** request to the transfer, leaving the saved assignments unchanged. Paste the optional response in Spawn & Savi and choose **Savi has finished — Check dev**. Started is optional. A report belongs to one task, phase, attempt and baseline. If several handoffs are waiting, select the task first. A tracked UTF-8 file named `astral-return-<ID>.txt` at the dev root can also carry the matching report (up to 12,000 bytes). Reports cannot authorise edits or prove delivery. Without a report Astral reconstructs evidence from checked files.

For a partial delivery, copy the repair from the same handoff. It asks only for missing items and carries a fresh return ID. Astral retains the original baseline for cumulative verification. After three distinct automatic revisions use **Revise handoff**. Checked files, revision and interfaces follow the next worker. The original assignment does not establish who made a change.

### What dev can establish

* **Reliable Git evidence.** Astral uses the existing Spawn identity check and authenticated Git transport. At drafting it saves the advertised `refs/heads/main` commit for the target world, even when the local copy is older. Scheduled checks revalidate the same provider, handle and editor access, then use `git ls-remote`. These checks use **zero AI calls** and fetch no project files. They cannot see private messages, identify Savi as the author, or establish that construction is finished.
* **Stable changes.** Two matching observations separated by the quiet interval are needed. Each new commit restarts that interval. Astral opens or safely fast-forwards the managed checkout only for a stable candidate during automatic monitoring. It checks ancestry, origin, local changes and the fetched revision, then compares tracked changes against the original brief baseline. A conflicting working tree or diverging history stops automatic integration. Reconcile it before checking again. A later dev edit cannot be force-pushed over another builder's work.
* **Construction evidence.** Astral looks for changed project data or source corresponding to named objects, features and interfaces. It checks required identifiers and applicable syntax. A narrowly specified request to add one named object can pass locally when the prompt matches the request and an existing root `world.json` or `scene.json` object list gains a matching enabled object with the requested name, type and finite 3D position. This checks that particular file structure only. Spawn projects can use different formats.
* **Semantic review.** For relevant changes that require interpretation, Astral uses one read-only inspection of up to 180 seconds, with at most three automatic inspections of distinct changes per handoff. It requires explicit readiness, matching tracked paths and an observation for each prompt. A mixed task can use that same inspection to plan integration. Ordinary authorised edits, reviews and verified dev deployment then use the existing workflow and its separate limits. Player Mode checks remain with the creator.
* **Limits.** Partial deliveries, absent identifiers, unrelated saves and uncertain inspections leave work pending. Asset-only or deletion-only changes, unusual schemas, ambiguous names, large changes and visual fidelity may need manual review or a revised brief. An unchanged revision does not repeat an inspection. A long pause between incremental saves can look stable. Review **Attempt details** before confirming uncertain work. No automated check signs off gameplay or publishes live.
* **Connection problems.** If no dev baseline could be authenticated when drafting, report completion manually. Astral can inspect a refreshed checkout with editor access, but cannot establish when the change reached dev. A local HEAD alone cannot establish a remote baseline. If ref advertising later fails, **Check dev again** can use an authenticated manual fetch. Repeat after the quiet interval if requested. Expired credentials require reconnecting the same linked editor.

The desktop app restores opted-in waits from SQLite after restart. Closing the app stops polling. The waiting deadline continues while closed. A task hold, interrupted worker, unconfirmed deployment or superseded brief cannot trigger a replay. A paused or timed-out monitor can be resumed from **Savi actions**.

Set these optional environment variables before launching Astral. Values are seconds. Connection errors double the polling delay up to 30 minutes. Identity requests time out after 15 seconds and ref reads after 20 seconds.

| Setting | Default | Range |
| --- | ---: | ---: |
| `ASTRAL_SAVI_POLL_SECONDS` | 90 | 30–900 |
| `ASTRAL_SAVI_STABLE_SECONDS` | 120 | 30–1,800 |
| `ASTRAL_SAVI_TIMEOUT_SECONDS` | 21,600 (6 hours) | 600–86,400 |

## Feedback and retries

Open **Tasks**, select the saved task and choose the action that matches your intent.

| I want to… | Action | What happens |
| --- | --- | --- |
| Record a correction for later | **Your feedback → Save feedback** | Saves the note without starting a run. |
| Answer a question or change the scope | **Your feedback → Continue task** | Uses your feedback and the latest saved context under the same task ID. |
| Correct a Savi brief | **Your feedback → Revise handoff** | Drafts a new version with your correction and prior references. |
| Repeat an eligible request unchanged | **Re-attempt task** | Adds another attempt. Leave the model override blank to reuse the prior selection where supported. |

For example, to fix a sequence, write *“Build the rooms in prompt one. Create the guardian in prompt two and test the full route only after it exists.”*

Open **Final answer** to see what needs your attention, the full findings, remaining work and checks. **Expand final answer** opens a larger, scrollable view with **Copy full answer**. Selecting an earlier attempt shows its saved result. Return to the latest attempt for current instructions. **Attempt details** includes the plan history and **Worker output** preserves the original response. Ordinary feedback cannot confirm a deployment or pass a check.

### Autonomous production from a game design document

Attach the GDD and production instructions. Give Astral explicit authority to implement the whole project, for example *“Build the full game from the attached GDD. Work autonomously through the production plan. Keep it private. Begin development.”* An attached document alone never grants that authority. Single changes, explicit worker assignments and read-only requests retain their usual workflows.

Astral follows consecutive numbered Markdown headings such as **## 01 | Playable baseline** in the production instructions. Without a numbered schedule it uses four passes covering the baseline, implementation, integration and regression review. Each pass receives the original request, documents, saved decisions and progress. **Tasks → Final answer** shows the current pass, checked passes, work history and remaining checks.

Astral chooses the next bounded change, checks it and deploys eligible edits to private Spawn dev using the existing workflow. It inspects the result again before moving on. A vague inspection or invalid proposal gets one read-only retry. A specific unresolved finding can also trigger one focused read-only investigation. That investigation can cover more files than the editor may change. If inspection remains inconclusive, **Continue** carries the saved issue into the next inspection.

An edit or a checked Savi delivery can satisfy part of a pass. To advance, the worker must report the current pass complete with findings, no remaining implementation and tracked files. Codex production inspections use a JSON schema that requires a pass number and a next action. Astral checks the paths and supported syntax. Design coverage still relies on the worker's judgement. These checks cannot establish gameplay quality or replace Player Mode.

Routine file selection, tuning and sequencing stay with Astral. Manual checks accumulate for final review. You still send private Savi prompts and indicate when work starts. A pasted *“Savi response: …”* records a note. Verified construction resumes production automatically. Astral stops for unresolved decisions, unavailable capabilities or access, conflicting changes, failed checks and unconfirmed deployments. A local project with unpublished edits needs a clean checkout before another step. Astral never publishes live.

Use **Pause after this step** to stop between operations. One run allows up to 60 further steps, each of which can include several model calls. To resume a checkpoint, or to pick up an older explicitly autonomous task stalled on a generic scope question, enter *“continue with the workflow”* in **Tasks → Your feedback → Continue task**. Astral reuses the saved documents and reassesses the project, keeping earlier attempts and verified work. Opening an old task alone never starts production.

### Execution plans

**Tasks** shows the next action and who owns it. **Attempt details** includes the current plan, the phases linked to the selected attempt and outstanding checks. A bounded edit can use one phase across several worker calls. Mixed work can include preparation, a brief, Savi construction, inspection and integration, dev deployment and creator playtesting. Astral uses the existing route and inspection results to plan this work. Opening a plan makes no model calls.

The original request authorises ordinary in-scope work. Astral continues through inspection, a bounded edit, applicable checks, shared-code review and eligible Spawn dev deployment. It prepares the next Savi brief when its prerequisites are complete. A missing patch can get one read-only planning retry. Astral stops for unresolved choices, missing information, expanded scope, conflicts or permission failures. It never publishes live.

Use **Continue task** to ask *“What next?”* or *“How did it go?”* for a saved status update. These replies work with unpublished changes and leave the attempt history untouched. Short replies in Overview use the pending task or the most recent task in the selected project or world. To start fresh, begin a new Overview request with `Start fresh`.

*“Looks good”*, *“go ahead”* and *“continue”* cannot answer an open design question, report Savi delivery or sign off gameplay. A plan-only or inspect-only request stays read-only until you explicitly request implementation. Use *“pause”* or *“stop”* on a saved task to hold further work and *“Resume task”* to release the hold. Status updates appear inline without a new completion notification.

After Savi finishes, use the [delivery controls](#check-a-savi-delivery) or describe the result through **Continue task**. A checked checkout cannot establish that an Astral push succeeded or that gameplay works.

When the plan is waiting for creator checks and all have passed, enter **all good** in **Your feedback** and choose **Continue task**. Astral records one creator confirmation for the whole list and uses the saved dev revision for a Spawn playtest. To record individual observations, copy the **Sign off checks** line from **Attempt details** and add one observation per check in order. A two-check playtest might read

```text
Sign off checks at abcdef123456
The gate opens only after both switches are active.
Crossing twice awards the point only once.
```

Use the revision shown for your task. This records creator sign-off against the checked attempt without launching another worker. If a check fails, describe the problem instead. Material corrections create a new plan version while retaining completed phases, earlier attempts and the reason for the change. **Save feedback** alone stores a note.

On startup Astral marks work from a known exited process as blocked. If the process might still be active, the attempt stays running. Astral blocks replay of an interrupted operation or unconfirmed deployment. Reconcile the working tree, the dev revision and any external effects before requesting further work. A saved local diff or a refreshed checkout cannot establish deployment. A previously enabled Savi monitor can resume checking and advance newly verified work.

The local SQLite migration adds `task_plans`, `plan_phases`, `phase_evidence` and `savi_schedule`. Existing history remains available without synthetic phases or verification. Python callers can use `get_task(app, task_id).plan` or `astral.plans.get_plan(app, task_id, version=None)`. These return `None` for tasks without a stored plan. Each new build phase carries its own `handoff` record. Its attempt number links to the exact saved prompts and image assignments. The task's numbered attempts remain the source of worker output, checks and diffs.

## Memory

Search stays local and makes no model calls. Check the scope at the top of **Memory**, search for a term such as `parkour`, then filter by **Task history**, **Savi briefs**, **Routing decisions** or **Verification**. Select a result and choose **Open attempt** to see the original evidence.

| When writing a new request in Overview | How to use context |
| --- | --- |
| Follow up on recent work | Say “Change that to use a normal jump.” |
| Refer to an older task | Include its task ID from the same project or world. |
| Ignore previous context | Begin with `Start fresh`, `New task` or `New topic`. |

Astral selects relevant excerpts from the current project or world. Your latest request and attachments take priority. Open **Attempt details** to see which sources contributed and why. To keep working under a specific task ID, use **Continue task** in Tasks.

## Models and usage

### What will run next?

Open **Settings** to preview routing examples. Use **Refresh available models**, choose your preferences, then select **Save changes** or **Discard unsaved edits**. The header and Agents share the saved supervisor choice.

| Preference | Where it applies |
| --- | --- |
| **Supervisor** | Inspection and review, with Astra 6.3 preferred when discovered. Astral falls back to an available model if 6.3 is absent from the catalog. Focused inspections can use the everyday worker when there's no explicit Codex supervisor model. |
| **Everyday worker** | Routine Codex edits and focused work. Clear it to allow automatic selection. |
| **Stronger worker** | Optional preference for CLI `run --complex` and automatic edits across three or more approved files when allowance permits. |

Save preferences before starting an operation. Later passes can read updated settings. Claude Code supervision requires a separately installed, signed-in CLI. Codex handles edits and image processing.

| Setting | What changes when you turn it off |
| --- | --- |
| **Automatically choose a worker** | Astral handles the request unless you assign Savi. |
| **Advance authorized saved phases** | Reply *Continue* at the checkpoint before a follow-on brief or the next production pass. Eligible edits can still deploy to dev. |
| **Automatically check Spawn dev** | Use the manual delivery controls after sending the brief. |
| **Conserve subscription allowance in Legacy mode** | Standard Legacy call limits apply. Reported exhaustion still stops dispatch. |

### Adaptive execution (opt-in)

Open **Settings → Adaptive resources**, turn on **Use adaptive Codex management**, and select **Save changes**. Start with **Balanced** and **Automatic** reasoning effort. Refresh available models from **Settings → Execution preferences** if discovery is empty or a saved model has become unavailable. Take a look at **Decision preview** before starting a new task.

| Profile | What Astral prioritizes |
| --- | --- |
| **Balanced** | Keeps a 5-percentage-point reserve in each window and weighs validated completion against usage. Automatic effort reaches High when supported. |
| **Economy** | Keeps 10 points in each window, favors cheaper routes with comparable results, and caps automatic effort at Medium. |
| **Performance** | Keeps 5 points in each window, prioritizes the strongest validated completion score, and allows High automatic effort under uncertain allowance. |
| **Custom** | Sets each reserve from 0 to 50 points, the maximum automatic effort, and zero or one correction per eligible failure. Use configured worker models or let Astral choose among compatible models. Turning off effort escalation caps automatic reasoning at the scope default as well as your ceiling. |

The desktop and CLI share preferences. A first opt-in preselects Balanced. Previously enabled configurations with zero reserve or corrections disabled open as Custom so those choices survive. Other older or missing settings start in Legacy unless adaptive management was already enabled. Invalid saved behavior values fall back to Legacy while retaining readable choices. Settings reports which values need attention. If `.astral/behavior.json` has malformed JSON, repair it or move it aside before saving a new copy.

To return to Legacy for new operations, turn off **Use adaptive Codex management** and save, or run `python -m astral management legacy`. Let active work finish under the settings it started with. Saved tasks, call history, model preferences and the last profile remain available.

The planner considers the assembled prompt, operation, scope, discovered capabilities, validated outcomes and headroom in each window. Choices can differ between inspection, implementation, review and recovery. An explicit CLI model override, an explicit Codex supervisor on its own route and fixed effort are binding. Presets also honor applicable configured worker models. Custom automatic selection uses compatible alternatives and can reconsider a previously automatic choice on retry. An unsupported pin stops before dispatch and shows the restriction.

Adaptive uses 9/16/32 task call ceilings by scope and 7/12/22 when either allowance is unknown. The same phase caps and immediate review slot apply. Profile reserves, a rounding margin and pending calls reduce headroom independently in each window. Legacy's 40% and 15% cutoffs apply only in Legacy mode. Fresh provider stops still prevent dispatch.

**Decision preview** compares the form's selected adaptive profile with the Legacy route. It uses cached discovery and allowance, or a simulated healthy, low-weekly or stale report. It reads local history, launches zero model calls and reserves zero allowance. The preview uses sample request length. Actual dispatch checks the assembled prompt, attachments, provider availability, phase limits and latest quota. A CLI preview runs in a fresh process and can use explicitly supplied hypothetical candidates.

**Recovery and continuation**

- Astral first checks for exact local changes, reusable evidence and unambiguous formatting fixes. Unsupported existing features can become explicit checks in dev when safe. This never establishes that the feature exists. A later build still cannot be used early.
- One read-only correction can supply a missing plan or repair one ambiguous image assignment. The latter receives the prompt texts and the relevant image description and purpose. Only `prompt_numbers` can change. The full draft must pass validation again. Other unsafe or unscoped corrections stop for review. A model error never authorizes an automatic second edit, deployment or external handoff.
- A Codex correction needs at least eight comparable resolved tasks, at least 50% observed success and a measured upper cost that fits both current windows. A first call with unknown cost can proceed under the task limits. A manual retry is a separate creator decision. Retries still consume the task budget and never reset an automatic correction already dispatched for the same scope.
- **Tasks → Re-attempt task** can resume a saved draft after an allowance stop. Changed scope, project revision, plan, attached document contents or image bytes invalidate reuse. Documents are the saved snapshots supplied to the task. Reattach a revised document to supply its new contents. A blocked, unexecuted local edit can also reuse a completed inspection on the same clean Git tree. Existing replay barriers, production checkpoints and creator approvals still apply.
- A failed attempt shows the validation error, local recovery result, reason for stopping and remaining work. Use feedback for a material change or missing evidence. Repeated failures can require feedback before further work.

### Legacy allowance rules (default)

In Legacy mode, Astral selects reasoning effort from the task scope, active phase, approved file set and scope of verification. It sends an effort setting only when the selected model advertises it. Lightweight questions normally use low effort. A complex task can use high effort when both windows have room. With Legacy conservation enabled, a reported window at 40% or less favours a focused automatic route. At 15% or less, Astral also skips automatic recovery calls. Unknown or stale allowance uses conservative limits. A fresh report that usage is unavailable stops Codex dispatch. A fresh zero balance also stops Legacy dispatch unless the provider explicitly reports ordinary usage is available.

| Allowance | Simple task | Standard task | Complex task |
| --- | ---: | ---: | ---: |
| Both windows above 40% | 9 calls | 16 calls | 32 calls |
| Limited, unknown or stale | 7 calls | 12 calls | 22 calls |
| Either window at 15% or less | 4 calls | 7 calls | 12 calls |

These ceilings count worker dispatches in the saved task, including unsuccessful calls. Autonomous production applies the ceiling per batch. Automatic steps share that budget. At the batch limit, enter *Continue* in **Tasks → Your feedback → Continue task** to start a new batch from the saved checkpoint. Earlier calls stay in usage history.

Editing is bounded to three calls per phase, inspection to two for simple or standard work and four for complex work. The first required review immediately after an edit has a reserved slot. A Savi brief gets up to two draft calls and up to three image calls per attempt within the phase and task limits. When a ceiling stops work, the saved attempt lists the remaining checks and ways to continue. Plan status, saved results and local checks remain available.

### Context passed to workers

- The current objective, creator corrections, approved paths and unresolved plan checks take priority. Explicit text attachments retain their existing 24,000-character combined content limit. Duplicate attachment content is supplied once, with the other filenames saved as aliases.
- Optional project history has a 6,000-character prompt budget. Recent preparation findings take priority. Delivery inspection receives the active brief separately so it can check later prompts too. A continuation keeps a short slice of the original background, distinct findings and up to 2,000 characters of the latest diff. A legacy Savi repair receives the validation error and up to 4,000 characters of its previous draft.
- Tool-free Claude supervision adds up to 16,000 characters from the checkout. It puts the active diff and files named in the objective ahead of the tracked-path listing.
- A repeated named-file inspection can reuse its saved result when the local Git tree is clean and its request, project and source context still match. File changes trigger a fresh inspection with a changed-path hint where Git can supply one. **Start fresh** bypasses recall and reuse. Spawn delivery evidence stays tied to its linked dev revision.
- Status questions, saved plans, syntax-only checks, repeat approvals with no pending action, and unchanged Savi revision probes run locally. The default workflow can apply an unambiguous literal replacement or append in a tracked Markdown or text file locally, then verify the exact result and Git diff. Wider edits and semantic acceptance checks keep their existing worker or creator verification. A checkout guide that requires the complete Spawn reference still receives it for applicable worker calls.

### What actually ran?

In **Agents**, select an attempt and choose **Open task & attempt** for the original result.

- **Workforce and routing** distinguish saved preferences, discovered models and models reported by runs. **Codex CLI default** means the CLI chose the model. **Unknown** means the actual value wasn't reported.
- **Five-hour and weekly allowances** show remaining percentages, reset times and stale status from the last Codex report. They refresh on opening Agents, every minute while visible and after a task. Routing treats a snapshot older than two minutes, a failed refresh, or an elapsed reset as unknown for the affected windows.
- **Resource dashboard** shows the active mode, estimated pressure in each window, seven days of dispatch counts, model and effort distributions, recovery frequency and observed validation results. Pressure is Elevated when projected demand reaches the available headroom and High when it reaches about three times that headroom. A stale balance or unknown reset can leave pressure unknown. The validation rate uses calls with a pass or fail result. Calls without a resolved validation are shown separately. The dashboard includes the latest estimate confidence when available.
- **Recent attempts and routing decisions** shows per-attempt reported tokens and, for tracked calls, the requested and provider-reported model and effort. Adaptive calls also show scope, selection rationale, comparable evidence, reserves, pending holds, planning ranges and restrictions. Scroll the selected attempt's details to read each call. A blocked attempt shows the reason even when no call was made. The table and its token totals cover the most recent 150 attempts. Prompt characters, tokens and account allowance are independent measurements.

## CLI

Run commands from the Astral folder in PowerShell. The desktop app and CLI share task history in `.astral/tasks.sqlite3`.

| Command | Purpose |
| --- | --- |
| `python -m astral ui` | Launch the desktop app. |
| `python -m astral smoke` | Make a read-only Codex test call. Success requires exit code 0 and the answer `ASTRAL_OK`. |
| `python -m astral show TASK_ID` | Read saved attempts, verification and diffs without starting Codex. |
| `python -m astral retry TASK_ID` | Retry an eligible failed edit with its saved verification rule. |
| `python -m astral management balanced` | Enable Balanced. Other choices are `economy`, `performance`, `custom` and `legacy`. Omit the choice to show the current mode. Edit Custom controls in Settings. |
| `python -m astral resources` | Read the active mode and local seven-day dashboard without polling the account. |
| `python -m astral preview --scenario healthy --candidate example-model:low,medium "Check the menu"` | Simulate an inspection using an explicitly hypothetical model and compare the Legacy route. `--operation 'CLI work'` also accepts `--complex` and `--model`. |

<details>
<summary><strong>Run a verified single-file edit</strong></summary>

Choose a clean Git worktree. The target path is relative to its root and can be a new file. The expected line must be absent before the run.

```powershell
python -m astral run --project 'C:\Projects\example' --expect-file 'notes.txt' --expect-line 'Ready for review' 'Append Ready for review to notes.txt.'
```

Astral checks that only the expected file changed and that it contains the exact line. Replace `TASK_ID` with the printed ID to inspect the result.

```powershell
python -m astral show TASK_ID
```

- Use `run --complex` to request the stronger route.
- Add `--model ID` to `run` or `retry` to override the model for that invocation.
- Use `--timeout 300` with `smoke` or `run` to change the default of 120 seconds.

</details>

<details>
<summary><strong>Run the test suite</strong></summary>

From the repository root, run the full suite or just the offline creator journeys. The journeys use disposable Git repositories, temporary databases and simulated providers.

```powershell
python -m unittest discover -s tests -v
python -m unittest discover -s tests -p "test_creator_journeys.py" -v
python -m unittest discover -s tests -p "test_adaptive.py" -v
```

</details>

## Model-call history

`astral.call_history.list_model_calls(workspace, task_id=None, attempt_number=None)` returns one row per Astral provider dispatch, ordered by call ID. Each row includes execution and validation outcomes, the owning attempt outcome, the latest task outcome and the current plan state. The task fields can change when a later attempt runs or the creator signs off.

The ledger starts collecting on upgrade. Existing Usage reports continue to read the attempt aggregates. Count usage from one source to avoid counting a dispatch twice. Missing observations are SQL `NULL`. Token fields preserve the provider-reported input count alongside comparable input, cache-read and uncached counts where the provider supplies enough detail. Allowance fields are timestamped Codex snapshots taken from existing quota checks, in percent remaining, with reset times in Unix seconds.

## Offline resource estimates

`astral.allowance.estimate_resources` returns a token forecast and separate five-hour and weekly Codex forecasts. It has no effect on model selection, settings, dispatch or safety limits. It reads only its arguments and makes no provider calls.

Pass the **complete** result of `list_model_calls(workspace)` as the second argument so that activity from other tasks is visible. Supply an aware `now`, an existing `Quota` as `quota`, and optionally earlier `Quota` reports as `snapshots`. Use reports from one account and plan. The ledger has no account identity. For a token-only query, call `astral.estimation.estimate_usage(operation, rows)` with oldest-first rows.

### Simulated example

This example uses a fictional model, no ledger rows and two simulated weekly reset times. All rates use percentage points of the named window per hour.

```python
from datetime import datetime, timedelta, timezone
from astral.allowance import WindowPlan, estimate_resources
from astral.estimation import Operation
from astral.quota import Allowance, Quota

now = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
operation = Operation("sim-v2", "medium", "answer", "standard", 2000)
for hours in (2, 120):
    short = Allowance(80, int((now + timedelta(hours=3)).timestamp()))
    week = Allowance(15, int((now + timedelta(hours=hours)).timestamp()))
    result = estimate_resources(operation, [], now=now, quota=Quota(short, week, now),
                                weekly=WindowPlan(reserve=5))
    print(hours, result.weekly.sustainable_points_per_hour, result.weekly.pressure, result.five_hour.pressure)
```

| Weekly remaining | Until reset | Sustainable weekly points/hour | Weekly pressure | Five-hour pressure |
| --- | --- | --- | --- | --- |
| 15% | 2 hours | 4.75 | 0.174 | 0.326 |
| 15% | 5 days | 0.079 | 0.927 | 0.326 |

Both forecasts have low confidence. With no history, `result.usage.overall.input_tokens` has a planning value of 2,024 tokens and a range of 0–8,096. The output prior is 2,048 tokens with a range of 0–8,192. Cache, reasoning and per-operation subscription cost remain unknown.

### Interpreting a forecast

- **Token estimates** use the most recent 64 matching completed calls. Matching uses the provider, full model ID including version, effort, category, complexity, recovery flag and similar prompt length. Reported identifiers take precedence over requested ones. Each field has its own sample count, median and planning range based on the interquartile spread with a minimum uncertainty margin. One or two readings get wide ranges and the overall input and output estimates borrow from the cold-start assumptions. These ranges have no guaranteed statistical coverage.
- **Outcomes** include failed-call measurements in `usage.overall`. Inspect `successful`, `unsuccessful` and the `unresolved` count for execution and validation differences. Missing measurements stay distinct from zero. The fields are marginal estimates. Avoid adding cache counts to input or reasoning to output since provider totals can include them.
- **Available points** subtract a half-point rounding buffer, a scenario reserve (default 5), external commitments and a configurable hold (default 1) per in-flight or recently completed Codex call. The sustainable rate divides this amount by hours to the reported reset. A missing, stale or elapsed reading gives unknown pressure. With an unknown reset only a depleted budget has a known pressure. No refill is inferred. The provider's ordinary-usage flag is returned separately.
- **Demand** starts from active hours times a planning rate (12 points/hour for five-hour, 1 for weekly). Each `WindowPlan` accepts `active_hours`, `points_per_active_hour`, `reserve`, `committed_points` and `points_per_pending_call`. By default the forecast assumes continuous activity until there are at least eight distinct working days spanning two weeks in the past 28 days, with recent activity. It then uses smoothed UTC start-hour frequencies and assumes the next hour is active. A compatible account trend, including outside activity, gradually gains weight with observation duration. `observed.low` and `observed.high` allow one point of rounding error across the two readings.
- **Pressure** is projected demand divided by demand plus available points. At 0.5 projected demand matches the usable balance. At 1 there is no usable balance. Treat `None` as unknown. These are advisory measurements only.

### Limits of subscription calibration

Each window's `operation_points` estimates the account change associated with comparable Codex calls. It uses up to 32 isolated pairs with a confirmed model and effort, an unchanged unelapsed reset and a positive ending balance. A pair needs a fresh opening report attached to the call and a second reading within 30 minutes. Concurrent calls, adjacent idle declines, conflicting snapshots and insufficient reporting time disqualify samples. The 60-second reporting guard is a heuristic. Longer delays or outside activity can still distort the result.

The estimator retains rounded zero changes and limits unusually large drops using the median absolute deviation. A typical value requires at least three samples and two positive changes. The range always allows zero and confidence is capped at medium. For example, the simulated SQLite test in `tests/test_estimation.py` observes five-hour changes of 2, 2, 2, 2 and 32 points. The resulting association is about 2.2 points with a 0–4 planning range and low confidence. The weekly readings are flat, so weekly cost remains unknown. No token-to-allowance conversion is used.

## Offline model and effort selection

`astral.selection.preview` compares a baseline route with a proposed Codex model, reasoning effort and optional correction. Adaptive dispatch uses this same selector once the scope and provider are known. The preview reads only its arguments. It cannot fetch quota, launch a provider, reserve a call or update history.

### Try a simulation

Run this Python example from the repository root. Both the catalogue and the account report are fictional.

```python
from dataclasses import asdict
from datetime import datetime, timezone
from astral.codex_catalog import CatalogModel
from astral.estimation import Operation
from astral.quota import Allowance, Quota
from astral.selection import BALANCED, Task, preview

now = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
catalog = (CatalogModel("fixture-a", ("low", "medium")),
           CatalogModel("fixture-b", ("medium", "high"), ("text", "image")))
quota = Quota(Allowance(85, int(now.timestamp()) + 3600),
              Allowance(85, int(now.timestamp()) + 21600), now, True)
task = Task(Operation(None, None, "inspection", "simple", 1200),
            request="Inspect the attached screenshot", images=True)
result = preview(task, catalog, [], now=now, quota=quota, policy=BALANCED)
print(result.legacy, result.rationale, result.restrictions)
if result.selected:
    first = result.selected.first
    print(first.model, first.effort, result.confidence, result.pressure)
    print(first.resources.usage.overall, result.selected.tokens_per_success)
report = asdict(result)
```

The recommendation is `fixture-b / medium`. Only that model advertises image input. With no observations the token planning ranges are visible, confidence is low and tokens per success are unknown.

Run `.\.venv\Scripts\python.exe -m unittest tests.test_selection -v` to replay the synthetic histories, including a disposable SQLite ledger. These results describe the fixtures only.

| Scenario | Result |
| --- | --- |
| Low effort uses 100 tokens and passes 6 of 10 times. High uses 140 and passes 10 of 10. A 300-token repair passes 9 of 10. | High wins. Low plus repair expects 220 tokens and 96% completion, or about 229 tokens per success. High expects 140. |
| A different model can repair the same failures for 50 tokens with 10 of 10 passes. | Low plus that targeted correction expects 120 tokens per success. Pinning the first model removes this path. |
| Both efforts pass every time and only comparable token counts are available. | Low wins at 100 versus 140. An eligible new model with the same pass rate at 70 wins until removed from the catalogue. |
| The initial call and correction have upper estimates of 2 and 5 points. One window has 5.5 usable points. | Only the first call fits. A repeated call without a specific correction is also declined. |
| Weekly balance stays at 50%. Low passes 18 of 20 at 90 tokens and high passes 19 of 20 at 140. | Balanced favours high with 2.4 hours until reset and low with five days left. Strict validation keeps high. |

### How decisions are made

1. **Eligibility.** Enumerate the advertised efforts of every visible model. Enforce pins, required capabilities, image support, task effort floor, policy ceiling, remaining call slots and fresh exhaustion signals. A future model ID needs no ranking entry. An unknown effort is ineligible until the runner and policy support it. Extra high requires a manual pin or `automatic_xhigh=True`. A pin never gets silently downgraded.
2. **Comparable outcomes.** Use the latest resolved observation per distinct task, up to 64 tasks per combination. Apply the estimator's exact provider, version, effort, operation, complexity, recovery and prompt-size matching. Require confirmed model and effort, successful execution and a validation pass or a specific rejected output (`unexpected_answer`, `missing_plan`, `invalid_brief`, `unexpected_changes`). Exclude clarification requests and ambiguous or external failures, including `invalid_output` and `verification_failed` which can cover local errors. Exclusions remain visible in `evidence.excluded`. All calls still matter for account pressure and the original usage forecasts.
3. **Evidence threshold.** Eight distinct comparable tasks are required for a measured pass rate. Token comparisons need paired input and output on at least eight tasks and 75% coverage. Sum the two counts once per observation, replace each extreme with its nearest neighbour, then average. Missing data stays unknown. For a cold start use an eligible legacy model and scope-based effort, accounting for technical difficulty, files, dependencies, validation, images and allowance pressure. No exploration calls are scheduled.
4. **Completion cost.** For observed first-pass probability `p`, correction probability `q` and costs `a` and `b`, one targeted correction gives `P = p + (1-p)q` and `C = a + (1-p)b`. Compare `C/P` with the single-call alternative `a/p`. A correction needs a spare slot, a specified correction prompt size, its own measured pass rate meeting the quality floor and current headroom for the **sum of upper estimates** in both windows. Unknown allowance cost can yield a low-confidence first recommendation, never an affordable automatic correction.
5. **Quality and sustainability.** The default excludes measured completion below 50%. A custom `minimum_success` requires evidence even at cold start. Rank quality using the one-standard-error Wilson lower score for each pass rate, combined by the same completion formula. Within the profile's quality margin of the best score, minimise the largest pressure-weighted share of usable window points per success. Only compare windows with positive pressure and at least eight calibrated samples for every competing step. Use comparable tokens per success as the tie-breaker or when no window qualifies. If costs are incomplete, prefer stronger success evidence. No prices, model speed rankings or token-to-quota exchange rates are assumed.

| Policy from `astral.selection` | Reserve per window | Allowed difference from best quality score |
| --- | ---: | ---: |
| `BALANCED` | 5 points | 5 percentage points |
| `ECONOMY` | 10 points | 12 percentage points |
| `PERFORMANCE` | 5 points | 0 points |
| `CUSTOM` or `Policy(...)` | Separate `five_hour` and `weekly` WindowPlan values | Configurable `quality_margin` |

These are policy choices. The margin halves for demanding work and scales by 1.5 when either window reaches break-even pressure. For example, `Policy(weekly=WindowPlan(reserve=15), ceiling="medium", max_recoveries=0, minimum_success=.8)` requires a measured 80% completion rate, limits effort and disables recovery. Import `WindowPlan` from `astral.allowance`.

### Milestone 4 dispatch and accounting

| Workflow | Resource handling |
| --- | --- |
| Objective planning, answers, inspection, verification, single and multi-file edits, integration, review, feedback and production passes | `objectives.py` resolves ownership and permissions first. Each Codex operation is selected independently. A focused investigation of a new unresolved finding is a separate inspection. |
| CLI edit, smoke and eligible retries | `tasks.py` preserves explicit model choices, the saved verification rule and the four-call CLI phase limit. CLI smoke uses the application preferences. Adaptive smoke shares the application ledger and reservations. Legacy smoke records to the current directory. |
| Savi drafting, revision, correction and reference images | `savi.py` and `savi_image.py` share the task and five-call handoff phase limit. Reference generation needs an image-capable catalogue entry. The actual built-in image tool can still be unavailable. |
| Claude Code | The separately signed-in supervisor keeps its model, provider limits and token accounting. Its dispatches count against Astral’s call ceilings. Its spending is excluded from Codex forecasts. |
| Savi construction, Lock-ins, Spawn and local work | Copying a brief and spending a Lock-in remain creator actions. The reported Lock-in balance is independent. Git, Spawn refreshes and probes, syntax checks, sign-off, cached results and local rendering use no model slots. |

`ModelCall.run` invokes `astral.adaptive.Dispatch.reserve` after prompt assembly. The gate uses the latest cached catalogue and quota reader, requesting a fresh allowance for automatic corrections. In one SQLite `BEGIN IMMEDIATE` transaction it checks the running attempt, plan hold, phase and task slots, outstanding usage and correction identity. It commits the attempt counters, start row and `call_reservations` row together before launching the provider. The workspace lock still serializes checkout work. A pause stops the next dispatch and does not terminate an in-progress write. Legacy dispatch continues through `reserve_call`. Both use the same slot calculation.

Each Codex window holds the upper estimate with a one-point minimum or a provisional point if unmeasured. Unmeasured work cannot overlap another running Codex call. A finished call stays reserved until a usable report at least 60 seconds after completion. These planning holds replace the estimator’s generic pending-call deduction. Reservations cover processes sharing the history database. Other installations, outside activity, reporting delays and account changes remain outside that guarantee.

Adaptive routing uses 90 days of local call history plus outstanding dispatches. A decision stores a bounded summary alongside the existing call row. Forecast and preview inputs stay local. Call rows store metadata, prompt lengths and usage figures. The existing history database also stores task text, answers and eligible local draft checkpoints. Keep `.astral` private. Preview requests and hypothetical model entries are held in memory. Older call records remain available through task history.

A bounded `brief_checkpoints` row in the same local database holds a partially validated draft, failure and SHA-256 fingerprint. The key includes the drafting contract, actual scope and context, plan phase, available revision evidence and input image digests. Drafts with unknown fields or detected credentials are ineligible. A checkpoint is untrusted and cannot establish delivery. Successful adaptive drafting clears it. Keep the local database private. Disabling adaptive execution leaves existing history intact.

**Limits.** Success here means validated completion of the scoped operation, possibly after one correction. A mutable final project state cannot reliably attribute a later deployment, human sign-off or unrelated failure to a particular model. Recovery history distinguishes recovery calls but does not identify the preceding failed combination or the exact repair strategy. The conditional estimate pools comparable corrections. History also lacks per-call image counts, validator versions and account identity. Selection bias, outside usage, stale discovery and rounded account readings can affect estimates. Confidence is capped at medium.

## Troubleshooting

| Symptom | First thing to check |
| --- | --- |
| Wrong world selected | Clear **Local project**, check for an explicit world address and reselect the world in **Spawn & Savi**. |
| Spawn edit blocked | Check editor access and the saved diagnostic. Astral preserves local changes and stops if the checkout cannot safely advance to dev. |
| Approval or sandbox failure | Read **Attempt details** before retrying. Inspection is read-only. A blocked edit doesn't establish that a change reached dev. |
| No prompt to copy | Check the draft failure in **Tasks**. Use **Revise handoff** if eligible or **Re-attempt task** after addressing the cause. |
| Retry unavailable | Check the blocking reason beside the action. For a CLI edit, check that the repo is clean and the expected line is still absent. |
| Stage timed out | Overview allows 5 minutes for answers, 10 for edits and 15 each for inspection and review. CLI timeouts are separate. |

[Back to top](#astral)
