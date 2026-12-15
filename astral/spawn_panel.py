"""Offline Spawn link evidence and the creator's Savi handoff workspace."""

from collections import OrderedDict
from datetime import datetime
import os
from pathlib import Path
from queue import Empty, Queue
import sqlite3
import subprocess
from threading import Thread
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from .image_clipboard import open_image_preview, preview_image, windows_image
from .preferences import load_behavior
from .savi import PROMPT_SEPARATOR, transfer_text, handoff_history, handoff_image_paths, lock_in_balance
from .savi_assets import image_assignment, image_prompt_numbers, image_purpose
from .spawn import CREDENTIAL, saved_links
from .tasks import get_task
from .workflow_view import PHASE_NAMES, STATE_COLORS, available_handoff, confirmed_dev, phase_outcome


UNASSIGNED = "World not recorded"


def brief_key(brief):
    return (brief["task_id"], brief["number"]) if brief is not None else None


def utc_label(value):
    return value[:19].replace("T", " ") + " UTC" if value else "Unknown"


def local_time(seconds):
    return datetime.fromtimestamp(seconds).astimezone().strftime("%d %b %Y, %H:%M:%S %Z")


class HandoffText(simpledialog.Dialog):
    def __init__(self, parent, title, instruction, text_area, notes=()):
        self.instruction = instruction
        self.text_area = text_area
        self.notes = notes
        super().__init__(parent, title)

    def body(self, parent):
        ttk.Label(parent, text=self.instruction, wraplength=480, justify="left").pack(anchor="w")
        if self.notes:
            ttk.Label(parent, text="Latest saved note", style="Muted.TLabel").pack(anchor="w", pady=(6, 0))
            frame, previous = self.text_area(parent, height=3)
            frame.pack(fill="x")
            previous.insert("1.0", self.notes[-1])
            previous.configure(state="disabled")
        frame, self.entry = self.text_area(parent, height=6)
        self.entry.configure(width=56)
        frame.pack(fill="both", pady=(6, 0))
        return self.entry

    def buttonbox(self):
        super().buttonbox()
        self.unbind("<Return>")
        self.bind("<Control-Return>", self.ok)

    def validate(self):
        self.result = self.entry.get("1.0", "end-1c").strip()
        return bool(self.result)


class SpawnPanel(ttk.Frame):
    def __init__(self, parent, app, open_attempt, update_balance, copy, text_area, set_text,
                 *, copy_reference, scroll_page, dispatch, scope_changed,
                 selected_world=None, select_world=lambda world: None):
        super().__init__(parent, style="App.TFrame")
        self.app = app
        self.copy = copy
        self.copy_reference = copy_reference
        self.copying_image = False
        self.set_text = set_text
        self.text_area = text_area
        self.dispatch = dispatch
        self.scope_changed = scope_changed
        self.world = tk.StringVar(self, selected_world or "")
        self.select_world = select_world
        self.links, self.handoffs, self.histories = [], {}, {}
        self.pinned = {}
        self.handoff = self.phase = None
        self.displayed_world = None
        self.displayed_prompt = -1
        self.paths = []
        self.prompts = ()
        self.balance = tk.StringVar(self)
        self.link_status = tk.StringVar(self)
        self.brief_status = tk.StringVar(self)
        self.busy = False

        header = ttk.Frame(self, style="Card.TFrame", padding=(10, 8))
        header.pack(fill="x", pady=(0, 8))
        header.columnconfigure(4, weight=1)
        ttk.Label(header, text="World").grid(row=0, column=0, padx=(0, 6))
        self.world_picker = ttk.Combobox(header, textvariable=self.world, state="readonly", width=22)
        self.world_picker.grid(row=0, column=1, sticky="ew")
        self.world_picker.bind("<<ComboboxSelected>>", self.show_world)
        ttk.Label(header, text="Handoff").grid(row=0, column=3, padx=(12, 6))
        self.handoff_picker = ttk.Combobox(header, state="readonly", width=16)
        self.handoff_picker.grid(row=0, column=4, sticky="ew")
        self.handoff_picker.bind("<<ComboboxSelected>>", self.select_handoff)
        self.context_button = ttk.Button(header, text="World & dev", style="Compact.TButton",
                                         command=self.toggle_context)
        self.context_button.grid(row=0, column=5, padx=(8, 0))
        ttk.Button(header, text="Refresh", style="Compact.TButton", command=self.refresh).grid(
            row=0, column=6, padx=(8, 0))

        self.page = scroll_page(self)
        self.page.pack(fill="both", expand=True)
        body = self.page.body
        body.columnconfigure(0, weight=1)

        brief = ttk.Frame(body, style="Card.TFrame", padding=(12, 9))
        brief.grid(row=0, column=0, sticky="new")
        title = ttk.Frame(brief)
        title.pack(fill="x")
        ttk.Label(title, text="Savi handoff", style="Heading.TLabel").pack(side="left")
        self.state_badge = ttk.Label(title, style="Next.TLabel")
        self.state_badge.pack(side="left", padx=12)
        self.open_task = ttk.Button(title, text="Open originating attempt", style="Compact.TButton",
                                    command=lambda: open_attempt(*brief_key(self.handoff)))
        self.open_task.pack(side="right")
        self.task_detail = ttk.Label(brief, style="Muted.TLabel", justify="left")
        self.task_detail.pack(fill="x", pady=(1, 4))

        summary = ttk.Frame(brief)
        summary.pack(fill="x", pady=(0, 5))
        summary.columnconfigure((0, 1), weight=1, uniform="summary")
        ttk.Label(summary, text="Original objective", style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(summary, text="Savi responsibility", style="Muted.TLabel").grid(row=0, column=1, sticky="w", padx=(6, 0))
        objective_frame, self.objective = text_area(summary, height=2)
        objective_frame.grid(row=1, column=0, sticky="ew", padx=(0, 6))
        responsibility_frame, self.responsibility = text_area(summary, height=2)
        responsibility_frame.grid(row=1, column=1, sticky="ew", padx=(6, 0))

        actions = ttk.Frame(brief)
        actions.pack(fill="x")
        self.prompt_picker = ttk.Combobox(actions, state="readonly", width=16)
        self.prompt_picker.pack(side="left")
        self.prompt_picker.bind("<<ComboboxSelected>>", self.show_prompt)
        self.copy_prompt = ttk.Button(actions, text="Copy prompt", style="Submit.TButton",
                                      command=self.copy_selected_prompt)
        self.copy_prompt.pack(side="left", padx=6)
        self.ordering = ttk.Label(brief, style="Muted.TLabel", justify="left")
        self.ordering.pack(fill="x", pady=(3, 0))
        prompt_frame, self.prompt = text_area(brief, height=3)
        prompt_frame.pack(fill="x", pady=(3, 5))

        image_header = ttk.Frame(brief)
        image_header.pack(fill="x", pady=(0, 3))
        ttk.Label(image_header, text="Reference images").pack(side="left")
        self.copy_image = ttk.Button(image_header, text="Copy image", style="Compact.TButton",
                                     command=self.copy_selected_image)
        self.copy_image.pack(side="right")
        file_list = ttk.Frame(brief)
        file_list.pack(fill="x")
        preview_box = ttk.Frame(file_list, width=126, height=76)
        preview_box.pack(side="right", padx=(8, 0))
        preview_box.pack_propagate(False)
        self.preview = ttk.Label(preview_box, text="Select an image", anchor="center", wraplength=124)
        self.preview.pack(fill="both", expand=True)
        self.preview.bind("<Double-1>", self.open_preview)
        self.preview_photo = self.preview_path = self.preview_key = self.preview_loading = None
        self.enlarged = None
        self.preview_cache = OrderedDict()
        self.preview_results = Queue()
        self.preview_job = None
        self.bind("<Destroy>", self.cancel_preview_poll, add="+")
        files = ttk.Frame(file_list)
        files.pack(side="left", fill="x", expand=True)
        self.references = ttk.Treeview(files, columns=("file", "status", "prompts"), show="headings",
                                       selectmode="browse", height=2)
        self.references.heading("file", text="File · double-click to enlarge")
        self.references.heading("status", text="Availability")
        self.references.column("file", width=90, minwidth=60)
        self.references.column("status", width=84, stretch=False)
        self.references.heading("prompts", text="Attach to")
        self.references.column("prompts", width=108, minwidth=60, stretch=False)
        self.references.tag_configure("missing", foreground="#f2afad")
        self.references.tag_configure("assigned", foreground="#c9baff")
        scroll = ttk.Scrollbar(files, orient="vertical", command=self.references.yview)
        scroll.pack(side="right", fill="y")
        self.references.configure(yscrollcommand=scroll.set)
        self.references.pack(fill="x")
        self.references.bind("<<TreeviewSelect>>", self.show_preview)
        self.references.bind("<Double-1>", self.open_preview)
        self.purpose = ttk.Label(brief, style="Muted.TLabel", justify="left")
        self.purpose.pack(fill="x", pady=(3, 0))

        self.report_frame = ttk.Frame(brief)
        ttk.Label(self.report_frame, text="Savi change report (optional)").pack(anchor="w")
        frame, self.return_report = text_area(self.report_frame, height=2)
        frame.pack(fill="x")
        self.return_report.configure(state="normal")
        self.action_row = ttk.Frame(brief)
        self.action_row.pack(fill="x", pady=(4, 0))
        self.primary = ttk.Button(self.action_row, style="Submit.TButton", padding=(8, 5))
        self.primary.pack(side="left")
        self.finish = ttk.Button(self.action_row, text="Savi has finished — Check dev",
                                 command=lambda: self.invoke("finish"))
        self.revise = ttk.Button(self.action_row, text="Revise handoff…", command=lambda: self.invoke("revise"))
        self.secondary = ttk.Menubutton(self.action_row, text="More actions")
        self.action_menu = tk.Menu(self.secondary, tearoff=False)
        self.secondary.configure(menu=self.action_menu)
        self.secondary.pack(side="left", padx=(6, 0))

        self.context = ttk.Frame(body, style="App.TFrame")
        lifecycle = ttk.Frame(self.context, style="Card.TFrame", padding=(12, 8))
        lifecycle.pack(fill="x")
        ttk.Label(lifecycle, text="Delivery & dev monitoring", style="Heading.TLabel").pack(anchor="w")
        self.monitor_message = ttk.Label(lifecycle, justify="left")
        self.monitor_message.pack(fill="x", pady=(2, 0))
        self.monitor_detail = ttk.Label(lifecycle, style="Muted.TLabel", justify="left")
        self.monitor_detail.pack(fill="x", pady=(2, 0))

        details = ttk.Frame(self.context, style="App.TFrame")
        details.pack(fill="x", pady=(8, 0))
        details.columnconfigure(0, weight=3, uniform="world")
        details.columnconfigure(1, weight=2, uniform="world")
        self.connection = ttk.Frame(details, style="Card.TFrame", padding=(12, 8))
        ttk.Label(self.connection, text="Linked world", style="Heading.TLabel").pack(anchor="w")
        self.connection_list = ttk.Frame(self.connection)
        self.connection_list.pack(fill="x")
        self.connection_evidence = ttk.Label(self.connection, textvariable=self.link_status,
                                             style="Muted.TLabel", justify="left")
        self.connection_evidence.pack(fill="x", pady=(3, 0))
        self.destination = ttk.Label(self.connection, justify="left")
        self.destination.pack(fill="x", pady=(3, 0))

        self.resources = ttk.Frame(details, style="Card.TFrame", padding=(12, 8))
        ttk.Label(self.resources, text="Lock-in resources", style="Heading.TLabel").pack(anchor="w")
        self.balance_label = ttk.Label(self.resources, textvariable=self.balance, justify="left")
        self.balance_label.pack(fill="x", pady=4)
        self.update_balance = ttk.Button(self.resources, text="Update Lock-ins…", style="Compact.TButton",
                                         command=lambda: update_balance(self.creator))
        self.update_balance.pack(anchor="w")
        self.wide = None
        self.layout_width = None
        self.connection_wrap = 240
        self.permission_labels = []
        self.page.canvas.bind("<Configure>", self.layout_cards, add="+")

    def layout_cards(self, event):
        width = event.width
        if width == self.layout_width:
            return
        self.layout_width = width
        wide = width >= 820
        brief_width = width * 2 // 3 if wide else width
        context_width = width - brief_width - 8 if wide else width
        # Base wrap lengths on the viewport. Using a label's own width here
        # lets its requested size change the next layout pass.
        self.connection_wrap = max(80, (context_width if wide else context_width * 3 // 5) - 36)
        balance_width = context_width if wide else context_width * 2 // 5
        for labels, available in (
            ((self.task_detail, self.ordering, self.purpose), brief_width - 32),
            ((self.monitor_message, self.monitor_detail), context_width - 32),
            ((self.connection_evidence, self.destination, *self.permission_labels), self.connection_wrap),
            ((self.balance_label,), balance_width - 36),
        ):
            for label in labels:
                label.configure(wraplength=max(80, available))
        if self.wide == wide:
            return
        self.wide = wide
        if wide:
            self.context_button.grid_remove()
        else:
            self.context_button.grid()
        body = self.page.body
        body.columnconfigure(0, weight=2 if wide else 1, uniform="cards" if wide else "")
        body.columnconfigure(1, weight=1 if wide else 0, uniform="cards" if wide else "", minsize=270 if wide else 0)
        self.context.grid(row=0 if wide else 1, column=1 if wide else 0, sticky="new",
                          padx=(8, 0) if wide else 0, pady=0 if wide else (8, 0))
        self.connection.grid(row=0, column=0, columnspan=2 if wide else 1, sticky="nsew",
                             padx=0 if wide else (0, 4))
        self.resources.grid(row=1 if wide else 0, column=0 if wide else 1, columnspan=2 if wide else 1,
                            sticky="nsew", padx=0 if wide else (4, 0), pady=(8, 0) if wide else 0)

    def toggle_context(self):
        canvas = self.page.canvas
        _, bottom = canvas.yview()
        canvas.yview_moveto(0 if bottom == 1 else 1)

    @property
    def creator(self):
        world = self.world.get()
        return world[1:].split("/", 1)[0] if world.startswith("@") else None

    @property
    def scope(self):
        return self.world.get(), brief_key(self.handoff), self.prompt_picker.current()

    def refresh(self, *, keep_brief=False):
        try:
            self.links = saved_links()
            self.handoffs = handoff_history(self.app)
            self.histories = {}
            worlds = list(dict.fromkeys([world for world in self.handoffs if world] +
                                        [link[0] for link in self.links]))
            if None in self.handoffs:
                worlds.append(UNASSIGNED)
            self.world_picker.configure(values=worlds)
            if self.world.get() not in worlds:
                self.world.set(worlds[0] if worlds else "")
                if self.world.get().startswith("@"):
                    self.select_world(self.world.get())
            self.show_world(keep_brief=keep_brief)
        except (OSError, sqlite3.Error):
            self.brief_status.set("Could not read saved Spawn or Savi records.")
            self.state_badge.configure(text=self.brief_status.get())

    def history(self, task):
        if task not in self.histories:
            self.histories[task] = get_task(self.app, task)
        return self.histories[task]

    def active_brief(self, brief, world):
        history = self.history(brief["task_id"])
        handoff = available_handoff(history) if history else None
        return handoff is not None and handoff.attempt == brief["number"] and handoff.world == world

    def show_handoff(self, attempt, objective):
        """Open a saved brief pinned to its exact originating attempt."""
        key = brief_key(attempt)
        world = next((world for world, rows in self.handoffs.items() if any(brief_key(row) == key for row in rows)),
                     attempt["savi_world"])
        self.world.set(world or UNASSIGNED)
        if world:
            self.select_world(world)
        self.pinned[self.world.get()] = key
        self.show_world(handoff={**dict(attempt), "prompt": objective})

    def select_handoff(self, _event=None):
        index = self.handoff_picker.current()
        if index >= 0:
            self.pinned[self.world.get()] = brief_key(self.world_briefs[index]) if index else None
            self.show_world()

    def show_world(self, _event=None, *, handoff=None, keep_brief=False):
        world = self.world.get()
        if _event is not None and world.startswith("@"):
            self.select_world(world)
        changed_world = self.displayed_world != world
        if changed_world:
            self.page.canvas.yview_moveto(0)
        self.displayed_world = world

        owner = None if world == UNASSIGNED else world
        briefs = self.handoffs.get(owner, []) if world else []
        default = next((row for row in briefs if self.active_brief(row, owner)), briefs[0] if briefs else None)
        self.world_briefs = [default, *briefs] if default is not None else []
        if keep_brief and not changed_world and brief_key(self.handoff) != brief_key(default):
            self.pinned[world] = brief_key(self.handoff)
        pin = self.pinned.get(world)
        index = next((i for i, row in enumerate(briefs, 1) if brief_key(row) == pin), 0)
        selected = handoff if handoff is not None else (self.world_briefs[index] if self.world_briefs else None)
        labels = []
        for row in briefs:
            label = ("Active" if self.active_brief(row, owner) else
                     "Superseded" if self.superseded(row, briefs) else "Saved")
            objective = " ".join(row["prompt"].split())
            labels.append(f"{label} · Attempt {row['number']} · {row['task_id'][:8]} · {objective[:68]}")
        automatic = next((label.partition(" · ")[2] for label, row in zip(labels, briefs) if row is default), "")
        self.handoff_picker.configure(values=[f"Current · {automatic}", *labels] if labels else (),
                                      state="readonly" if labels else "disabled")
        if labels:
            self.handoff_picker.current(index)
        else:
            self.handoff_picker.set("No saved handoffs")
        self.show_brief(selected, briefs, changed_world)
        self.show_link(world, briefs)

    def show_link(self, world, briefs):
        for child in self.connection_list.winfo_children():
            child.destroy()
        self.permission_labels.clear()
        links = [entry for entry in self.links if entry[0] == world]
        for _, provider, handle, permission, checked in links:
            ttk.Label(self.connection_list, text=f"{provider} · {handle or 'Unknown handle'}").pack(anchor="w")
            recorded = ttk.Label(self.connection_list, text=f"Permission: {permission or 'Unknown'}\n"
                                                           f"Last verified: {utc_label(checked)}",
                                 justify="left", wraplength=self.connection_wrap)
            recorded.pack(fill="x")
            self.permission_labels.append(recorded)
        self.link_status.set(f"{world} · Previously verified · Saved offline" if links else
                             "No saved link. Paste a Spawn invite in Overview to connect.")
        destination = ""
        for task in dict.fromkeys(row["task_id"] for row in briefs):
            history = self.history(task)
            plan = history.plan if history else None
            if not plan or plan.world != world:
                continue
            evidence = confirmed_dev(history)
            baseline = next((p.handoff.baseline for p in reversed(plan.phases)
                             if p.status != "superseded" and p.handoff and p.handoff.world == world
                             and p.handoff.baseline), None)
            if evidence or baseline:
                revision = evidence[1] if evidence else baseline
                label = "Checked revision" if evidence else "Handoff baseline"
                destination = f"Destination  {world}@dev\n{label}  {revision[:12]}"
                break
        self.destination.configure(text=destination)
        balance = lock_in_balance(self.app, self.creator) if self.creator else None
        self.balance.set(f"@{balance.account} · {balance.remaining} last reported\n"
                         f"Source: {balance.source}\nUpdated: {utc_label(balance.checked_at)}"
                         + (" · Refresh before use" if balance.remaining and not balance.fresh else "")
                         if balance else (f"@{self.creator} · " if self.creator else "") +
                         "Remaining: Unknown\nSource: No creator report\nUpdated: Unknown")
        self.update_balance.configure(state="normal" if self.creator else "disabled")

    def superseded(self, brief, briefs):
        phase = self.saved_phase(brief)
        if phase is not None:
            return phase.status == "superseded"
        return any(
            row["task_id"] == brief["task_id"] and row["number"] > brief["number"]
            and row["outcome"] == "handoff_recommended" for row in briefs)

    def saved_phase(self, brief):
        history = self.history(brief["task_id"])
        if history and history.plan:
            return next((p for p in reversed(history.plan.phases)
                         if (p.handoff and p.handoff.attempt == brief["number"]
                             or p.kind == "brief" and brief["number"] in p.attempts
                             and brief["outcome"] == "brief_failed")), None)

    def show_brief(self, brief, briefs, changed_world):
        previous_key = brief_key(self.handoff)
        previous_index = self.prompt_picker.current()
        same = not changed_world and previous_key == brief_key(brief)
        if not same:
            self.close_preview()
            self.preview_key = None
            self.preview_path = None
            self.set_preview(None, "Select an image")
        self.handoff = brief
        self.phase = self.saved_phase(brief) if brief is not None else None
        if self.phase and self.phase.handoff and not self.phase.handoff.return_id:
            from .savi_returns import bind
            bind(self.history(brief["task_id"]).plan, self.phase)
        self.attachments = brief["savi_attachments"] if brief is not None else None
        ready = brief is not None and brief["outcome"] == "handoff_recommended"
        self.prompts = tuple(brief["final_answer"].split(PROMPT_SEPARATOR)) if ready else ()
        from .savi_repairs import pending_repair
        self.repair = pending_repair(self.phase.handoff if self.phase else None)
        if getattr(self, "report_scope", None) != (brief_key(brief), (self.repair or {}).get("id")):
            self.return_report.delete("1.0", "end")
            self.return_report.edit_reset()
        self.report_scope = (brief_key(brief), (self.repair or {}).get("id"))
        if self.repair:
            self.prompts = (self.repair["text"],)
        self.prompt_picker.configure(values=[f"Prompt {i} of {len(self.prompts)}" for i in range(1, len(self.prompts) + 1)],
                                     state="readonly" if self.prompts else "disabled")
        if self.prompts:
            self.prompt_picker.current(min(max(previous_index, 0), len(self.prompts) - 1) if same else 0)
        else:
            self.prompt_picker.set("No prompt")
        history = self.history(brief["task_id"]) if brief is not None else None
        plan = history.plan if history else None
        self.show_lifecycle(plan, briefs)
        phase_name = PHASE_NAMES[self.phase.kind] if self.phase else "Phase unrecorded"
        self.task_detail.configure(text=f"Task {brief['task_id']}  ·  {phase_name}  ·  Attempt {brief['number']}"
                                   if brief is not None else "")
        self.open_task.configure(state="normal" if brief is not None else "disabled")
        self.set_text(self.objective, brief["prompt"] if brief is not None else "")
        scope = (self.phase.deliverable if self.phase and self.phase.kind == "build"
                 else brief["request_text"] if brief is not None else None)
        self.set_text(self.responsibility, scope or ("Unrecorded" if brief is not None else ""))
        try:
            self.paths = [Path(path) for path in handoff_image_paths(brief)
                          if isinstance(path, str) and path and not CREDENTIAL.search(path)] if ready else []
        except (TypeError, ValueError):
            self.paths = []
        self.show_prompt()
        self.show_references(keep_selection=same)
        self.scope_changed(self.scope)

    def show_lifecycle(self, plan, briefs):
        phase = self.phase
        handoff = phase.handoff if phase else None
        active = bool(handoff and plan and phase is plan.current and self.active_brief(
            self.handoff, None if self.world.get() == UNASSIGNED else self.world.get()))
        monitoring = True
        monitor_note = ""
        if active and handoff.started is not None:
            try:
                monitoring = load_behavior(self.app).monitor_savi
                if not monitoring:
                    monitor_note = "Automatic monitoring is off in Settings. Check dev manually."
            except (OSError, ValueError):
                monitoring = False
                monitor_note = "Monitoring settings unavailable. Check Settings before the next scheduled check."
        message = detail = ""
        if self.handoff is None:
            status = "No prepared brief for this world."
        elif self.superseded(self.handoff, briefs):
            status = "Superseded"
            message = "An earlier brief kept with its originating attempt."
        elif phase and phase.status == "completed" and handoff:
            status = "Verified"
            message = handoff.message or phase_outcome(phase)
            if plan and plan.current:
                message += f" Next: {PHASE_NAMES[plan.current.kind]}."
        elif self.handoff["outcome"] == "brief_failed":
            status = "Brief generation failed · Open originating attempt"
        elif not handoff:
            status = "Ready to copy · Lifecycle unrecorded"
            message = "This older brief has no saved delivery state. Open its attempt for task actions."
        elif (plan and plan.hold) or any(e.kind == "interrupted" for e in phase.evidence):
            status = "Blocked"
            message = plan.hold or phase_outcome(phase) or handoff.message
        elif handoff.review:
            status = "Verification required"
            message = handoff.message
        elif phase.status in ("blocked", "failed"):
            status = "Blocked"
            message = phase_outcome(phase) or handoff.message
        elif handoff.candidate and handoff.candidate != handoff.checked:
            status = "Changes detected"
            message = handoff.message
        elif handoff.next_poll is not None and monitoring:
            status = "Monitoring dev"
            message = handoff.message
        elif handoff.started is not None:
            reported_finished = any(e.kind == "creator_report" for e in phase.evidence)
            status = "Verification required" if reported_finished else "Awaiting Savi"
            message = handoff.message
        else:
            status = "Draft ready to copy · Delivery unconfirmed"
            message = "Awaiting creator transfer. Paste the prompt and its assigned images into Savi, then report that Savi has started."
        if handoff and status != "Superseded":
            observations = [f"Last check  {local_time(handoff.last_check) if handoff.last_check is not None else 'None recorded'}"]
            if handoff.candidate:
                observations.append(f"Observed dev  {handoff.candidate[:12]}")
            if monitor_note:
                observations.append(monitor_note)
            elif handoff.next_poll is not None and active:
                observations.append(f"Next check  {local_time(handoff.next_poll)}")
            elif active and handoff.started is not None:
                observations.append("Next  Check dev or resume monitoring" if handoff.baseline
                                    else "Next  Report the result for a manual check")
            if handoff.review and active:
                observations.append(f"Review revision  {handoff.review[:12]}")
            detail = "  ·  ".join(observations)
        self.brief_status.set(status)
        self.state_badge.configure(text="Ready to copy" if status.startswith("Draft ready") else
                                   "Blocked" if status.startswith("Brief generation failed") else status)
        state_color = {"Verified": "completed", "Blocked": "blocked", "Monitoring dev": "running",
                       "Changes detected": "running", "Verification required": "needs_review",
                       "Awaiting Savi": "awaiting_savi", "Superseded": "superseded"}
        self.state_badge.configure(foreground=STATE_COLORS.get(state_color.get(self.state_badge.cget("text")),
                                                             "#b9a9ff"))
        self.monitor_message.configure(text=message)
        self.monitor_detail.configure(text=detail)
        self.actionable = active
        self.update_actions()

    def set_busy(self, busy):
        self.busy = busy
        if hasattr(self, "actionable"):
            self.update_actions()

    def update_actions(self):
        self.report_frame.pack_forget()
        self.action_row.pack_forget()
        self.finish.pack_forget()
        self.revise.pack_forget()
        self.action_menu.delete(0, "end")
        if not self.actionable:
            return
        self.report_frame.pack(fill="x", pady=(3, 0))
        self.action_row.pack(fill="x", pady=(5, 0))
        handoff = self.phase.handoff
        if handoff.started is None:
            main, label = "start", "I have started Savi"
        else:
            main, label = "check", "Check again"
        self.primary.configure(text=label, command=lambda: self.invoke(main),
                               state="disabled" if self.busy else "normal")
        self.finish.pack(side="left", after=self.primary, padx=(6, 0))
        self.revise.pack(side="left", after=self.finish, padx=(6, 0))
        for button in (self.finish, self.revise):
            button.configure(state="disabled" if self.busy else "normal")
        items = [("note", "Add Savi response or notes…")]
        if handoff.next_poll is not None:
            items.insert(0, ("pause", "Pause monitoring"))
        elif handoff.started is not None and handoff.baseline:
            items.insert(0, ("start", "Resume monitoring"))
        if handoff.review:
            items.insert(0, ("confirm", f"Confirm construction at {handoff.review[:12]}…"))
        for action, title in items:
            self.action_menu.add_command(label=title, command=lambda action=action: self.invoke(action))
        self.secondary.configure(state="disabled" if self.busy else "normal")

    def invoke(self, action):
        if self.busy or not self.actionable:
            return
        scope = self.scope
        phase = self.phase
        handoff = phase.handoff
        text = self.return_report.get("1.0", "end-1c").strip() if action == "finish" else ""
        if action in ("note", "revise"):
            title, instruction = (
                ("Add Savi response or notes", "Paste Savi’s response or enter your notes about this handoff.")
                if action == "note" else
                ("Revise handoff", "Describe what the next Savi brief should change.")
            )
            text = HandoffText(self, title, instruction, self.text_area,
                               handoff.notes if action == "note" else ()).result
            if not text:
                return
        if action == "confirm" and not messagebox.askyesno(
                "Confirm construction", f"Did you review and confirm the construction at dev revision {handoff.review}?",
                parent=self):
            return
        if self.scope == scope:
            self.dispatch(scope, phase.phase_id, action, text, handoff.review)

    def show_prompt(self, event=None):
        index = self.prompt_picker.current()
        if self.displayed_prompt != index:
            self.close_preview()
        self.displayed_prompt = index
        text = self.prompt_text(index) if index >= 0 else ""
        if self.prompt.get("1.0", "end-1c") != text:
            self.set_text(self.prompt, text)
        else:
            self.prompt.configure(state="disabled")
        self.copy_prompt.configure(state="normal" if index >= 0 else "disabled")
        handoff = self.phase.handoff if self.phase else None
        records = handoff.prompts if handoff and not self.repair else []
        record = next((row for row in records if row.get("number") == index + 1), {})
        details = ["Repair only · original prompts " + ", ".join(map(str, self.repair["prompts"]))] if self.repair else []
        if len(self.prompts) > 1:
            details.append("Use prompts in order" if index == 0 else f"After prompt {index}")
        if record.get("requires"):
            details.append("Requires " + ", ".join(record["requires"]))
        if record.get("provides"):
            details.append("Provides " + ", ".join(record["provides"]))
        if records and records[0].get("stage_reason"):
            details.append(records[0]["stage_reason"])
        self.ordering.configure(text="  ·  ".join(details))
        if event is not None:
            self.show_references(keep_selection=False)
            self.scope_changed(self.scope)

    def copy_selected_prompt(self):
        index = self.prompt_picker.current()
        if index >= 0:
            self.copy(self.prompt_text(index),
                      f"Savi prompt {index + 1} copied. Paste it in Savi chat.")

    def prompt_text(self, index):
        return transfer_text(self.app, self.prompts[index], self.world.get(), self.handoff["user_feedback"],
                             self.phase.handoff if self.phase else None, index, len(self.prompts))

    def show_references(self, *, keep_selection=True):
        previous = self.preview_path if keep_selection else None
        number = self.prompt_picker.current() + 1
        assigned, unreported = [], []
        self.references.delete(*self.references.get_children())
        for index, path in enumerate(self.paths):
            numbers = image_prompt_numbers(self.attachments, path)
            if (set(self.repair["prompts"]) if self.repair else {number}).intersection(numbers or ()):
                assigned.append(index)
            elif numbers is None:
                unreported.append(index)
            exists = path.is_file()
            self.references.insert("", "end", iid=str(index),
                                   values=(path.name, "Available" if exists else "Missing",
                                           image_assignment(self.attachments, path).replace("Assignment unreported", "Unreported")),
                                   tags=("missing",) if not exists else ("assigned",) if index in assigned else ())
        if not self.paths:
            self.references.insert("", "end", iid="empty", values=("No saved paths", ""))
        first = next((str(index) for index, path in enumerate(self.paths)
                      if path == previous and path.is_file()), None)
        candidates = assigned or unreported
        if first is None and candidates:
            first = str(next((index for index in candidates if self.paths[index].is_file()), candidates[0]))
        if first is not None:
            self.references.selection_set(first)
            self.references.see(first)
        self.show_preview()

    def selected_path(self):
        selected = self.references.selection()
        return self.paths[int(selected[0])] if selected and selected[0] != "empty" else None

    def show_preview(self, _event=None):
        path = self.selected_path()
        self.purpose.configure(text=image_purpose(self.attachments, path) if path else "")
        try:
            info = path.stat() if path and path.is_file() else None
        except OSError:
            info = None
        self.preview_path = path if info else None
        self.copy_image.configure(state="normal" if info and not self.copying_image else "disabled")
        if info is None:
            self.preview_key = None
            if path:
                row = self.references.selection()[0]
                self.references.set(row, "status", "Missing")
                self.references.item(row, tags=("missing",))
            self.set_preview(None, "Image missing" if path else "Select an image")
            return
        key = self.preview_key = (path, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if key in self.preview_cache:
            self.preview_cache.move_to_end(key)
            self.set_preview(self.preview_cache[key])
        elif os.name == "nt":
            self.set_preview(None, "Loading preview…")
            self.load_preview()
        else:
            try:
                self.set_preview(preview_image(self, path, 104, 74))
            except (tk.TclError, OSError):
                self.set_preview(None)

    def set_preview(self, photo, message="Preview unavailable"):
        self.preview_photo = photo
        self.preview.configure(image=photo or "", text="" if photo else message)

    def load_preview(self):
        if self.preview_key is None or self.preview_loading is not None:
            return
        key = self.preview_loading = self.preview_key
        results = self.preview_results

        def decode():
            try:
                data = windows_image(key[0], "preview", 104, 74)
            except (OSError, subprocess.SubprocessError):
                data = None
            results.put((key, data))

        Thread(target=decode, daemon=True).start()
        self.preview_job = self.after(25, self.poll_preview)

    def poll_preview(self):
        try:
            key, data = self.preview_results.get_nowait()
        except Empty:
            self.preview_job = self.after(25, self.poll_preview)
            return
        self.preview_job = self.preview_loading = None
        if data:
            try:
                self.preview_cache[key] = tk.PhotoImage(master=self, data=data, format="png")
            except tk.TclError:
                pass
            if len(self.preview_cache) > 8:
                self.preview_cache.popitem(last=False)
        if key == self.preview_key:
            self.set_preview(self.preview_cache.get(key))
        elif self.preview_key is not None and self.preview_key not in self.preview_cache:
            self.load_preview()

    def cancel_preview_poll(self, event):
        if event.widget is self and self.preview_job is not None:
            self.after_cancel(self.preview_job)
            self.preview_job = None

    def open_preview(self, event=None):
        if event and event.widget is self.references:
            row = self.references.identify_row(event.y)
            if not row or row == "empty":
                return
            self.references.selection_set(row)
        path = self.selected_path() if event and event.widget is self.references else self.preview_path
        if path is None or not path.is_file():
            return
        try:
            self.close_preview()
            self.enlarged = open_image_preview(self, path)
            return self.enlarged
        except (tk.TclError, OSError, subprocess.SubprocessError):
            self.copy(None, "Could not open that image.")
            return

    def close_preview(self):
        if self.enlarged is not None and self.enlarged.winfo_exists():
            self.enlarged.destroy()
        self.enlarged = None

    def copy_selected_image(self):
        path = self.selected_path()
        if path and path.is_file():
            self.copy_reference(path, f"Copied {path.name}. {image_assignment(self.attachments, path)}.")
        else:
            self.copy(None, "Could not copy the selected image.")
            self.show_preview()

    def set_copying_image(self, copying):
        self.copying_image = copying
        path = self.selected_path()
        self.copy_image.configure(text="Copying…" if copying else "Copy image",
                                  state="normal" if not copying and path and path.is_file() else "disabled")
