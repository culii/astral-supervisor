"""Local Tkinter interface for planning edits and reviewing saved attempts."""

from collections import Counter
from contextlib import closing
import json
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import sqlite3
import subprocess
import time
from textwrap import shorten
from threading import Event, Thread
import tkinter as tk
from tkinter import filedialog, simpledialog, ttk
import webbrowser

from .codex_catalog import available_models, cached_models
from .mission import pause_requested
from .models import retry_model
from .storage import active_world, connect, read_history, read_task_rows, requested_model_label
from .tasks import EDIT_RUNNER, PROMPT, Runner, get_task
from .usage import UsageTab
from .decision_view import call_decision_text
from .resource_management import recent_call_details
from .runner import run_codex
from .savi import PROMPT_SEPARATOR, transfer_text, handoff_image_paths, lock_in_balance, save_lock_in_balance
from .replay import continue_block_reason, continue_task, read_work_route, replay_block_reason, replay_task, save_task_feedback
from .savi_assets import image_assignment, image_purpose
from .spawn import SpawnError, WORLD, enroll, parse_join, saved_worlds
from .spawn_layout import is_spawn_workspace
from .spawn_panel import SpawnPanel
from .image_clipboard import copy_image, open_image_preview
from .settings_panel import SettingsPanel
from .conversation import converse
from .routing import work_route_label
from .references import TEXT_FORMATS, read_references
from .presentation import answer_sections, dev_confirmed, playtest_pending, task_result
from .memory_panel import MemoryPanel
from .plan_recovery import recover_interrupted
from .plans import describe_plan
from .progression import Information
from .savi_monitor import Probe, handoff_action, probe_due, verify_probe
from .workflow_view import (
    PHASE_NAMES, STATE_COLORS, activity_sections, available_handoff, confirmed_dev, next_step,
    phase_outcome, phase_sections, progress, state_label, worker_label, workflow_state,
)


BACKGROUND = "#0e1424"
CHROME = "#121c2e"
PANEL = "#18243a"
INPUT = "#10192a"
TEXT = "#edf2fa"
MUTED = "#a9b9cf"
ACCENT = "#b9a9ff"
BORDER = "#36455d"


def wrapped_label(parent, **options):
    label = ttk.Label(parent, justify="left", **options)

    def wrap(event):
        width = max(1, event.width)
        if int(label.cget("wraplength") or 0) != width:
            label.configure(wraplength=width)

    label.bind("<Configure>", wrap)
    return label


def card_frame(parent, padding=12):
    return ttk.Frame(parent, style="Card.TFrame", padding=padding)


class ScrollPage(ttk.Frame):
    """Keep the form and dashboard accessible when their content exceeds the viewport."""

    def __init__(self, parent):
        super().__init__(parent, style="App.TFrame")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(self, background=BACKGROUND, highlightthickness=0)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.canvas.configure(yscrollcommand=scroll.set)
        self.body = ttk.Frame(self.canvas, style="App.TFrame", padding=(0, 0, 5, 2))
        window = self.canvas.create_window(0, 0, window=self.body, anchor="nw")
        self.body.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda event: self.canvas.itemconfigure(window, width=event.width))
        self.bind_all("<MouseWheel>", self.wheel, add="+")

    def wheel(self, event):
        widget = event.widget
        if isinstance(widget, (tk.Text, ttk.Treeview, ttk.Combobox)):
            return
        while widget is not None and widget != self:
            widget = getattr(widget, "master", None)
        if widget is self and self.canvas.yview() != (0.0, 1.0):
            self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")


def set_text(widget: tk.Text, value: str) -> None:
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", value)
    widget.configure(state="disabled")


def show_answer(widget, sections, *, preserve_scroll=False, compact=False):
    offset = widget.yview()[0] if preserve_scroll else 0
    widget.configure(state="normal", spacing2=2, spacing3=2, undo=False)
    widget.delete("1.0", "end")
    widget.tag_configure("heading", foreground=ACCENT, font=("Segoe UI", 11, "bold"))
    if compact:
        for state, color in STATE_COLORS.items():
            widget.tag_configure(state, foreground=color, font=("Segoe UI", 10, "bold"))
    for index, (heading, body) in enumerate(sections):
        if index:
            widget.insert("end", "\n" if compact else "\n\n")
        if heading:
            status = next((state for state in STATE_COLORS if heading.endswith(" · " + state_label(state))), None)
            widget.insert("end", heading + "\n", status if compact and status else "heading")
        widget.insert("end", body, ())
    widget.configure(state="disabled")
    widget.yview_moveto(offset)


def text_area(parent, *, height: int, wrap: str = "word"):
    frame = ttk.Frame(parent)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    text = tk.Text(
        frame, height=height, width=1, wrap=wrap,
        background=INPUT, foreground=TEXT, insertbackground=TEXT, selectbackground=BORDER,
        font=("Consolas" if wrap == "none" else "Segoe UI", 10),
        padx=9, pady=7, borderwidth=0, highlightthickness=1,
        highlightbackground=BORDER, highlightcolor=ACCENT, undo=True,
    )
    text.grid(row=0, column=0, sticky="nsew")
    scroll = ttk.Scrollbar(frame, orient="vertical", command=text.yview)
    scroll.grid(row=0, column=1, sticky="ns")
    text.configure(yscrollcommand=scroll.set)
    if wrap == "none":
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=text.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        text.configure(xscrollcommand=horizontal.set)
    return frame, text


def configure_style(root: tk.Tk) -> None:
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(
        ".", background=PANEL, foreground=TEXT, fieldbackground=INPUT,
        font=("Segoe UI", 10), bordercolor=BORDER, lightcolor=PANEL, darkcolor=PANEL,
        arrowcolor=MUTED, selectbackground="#4d3f75", selectforeground=TEXT,
    )
    style.configure("App.TFrame", background=BACKGROUND)
    style.configure("Chrome.TFrame", background=CHROME)
    style.configure("Chrome.TLabel", background=CHROME)
    style.configure("Wordmark.TLabel", background=CHROME, font=("Segoe UI", 17, "bold"))
    style.configure("Caption.TLabel", background=CHROME, foreground=MUTED, font=("Segoe UI", 9))
    style.configure("Badge.TLabel", background="#153629", foreground="#86e4b2", padding=(9, 4))
    style.configure("Nav.TButton", background=CHROME, anchor="w", padding=(13, 10), borderwidth=0)
    style.map("Nav.TButton", background=[("selected", "#2c3452"), ("active", "#232e46")])
    style.configure("Title.TLabel", background=BACKGROUND, font=("Segoe UI", 25, "bold"))
    style.configure("Status.TLabel", background=BACKGROUND, foreground=MUTED)
    style.configure("Heading.TLabel", font=("Segoe UI", 13, "bold"))
    style.configure("Card.TFrame", borderwidth=1, relief="solid")
    style.configure("Muted.TLabel", foreground=MUTED, font=("Segoe UI", 9))
    style.configure("Next.TLabel", foreground=ACCENT, font=("Segoe UI", 10, "bold"))
    style.configure("Count.TLabel", foreground=ACCENT, font=("Segoe UI", 16, "bold"))
    style.configure("Phase.Horizontal.TProgressbar", background="#9a80ea", troughcolor=INPUT,
                    bordercolor=INPUT, lightcolor="#9a80ea", darkcolor="#9a80ea", thickness=6)
    style.configure("TEntry", padding=5, insertcolor=TEXT)
    style.configure("TButton", padding=(10, 5))
    style.configure("Compact.TButton", padding=(5, 4))
    style.configure("Submit.TButton", background="#6853ad", foreground="#ffffff",
                    padding=(12, 9), font=("Segoe UI", 10, "bold"))
    style.map("Submit.TButton", background=[("disabled", BORDER), ("active", "#7964bf")])
    style.map("TButton", background=[("disabled", INPUT), ("active", BORDER)],
              foreground=[("disabled", MUTED)])
    for orientation in ("Vertical", "Horizontal"):
        scrollbar = f"{orientation}.TScrollbar"
        style.configure(scrollbar, background=BORDER, troughcolor=INPUT, gripcount=0)
        style.map(scrollbar, background=[("disabled", PANEL), ("active", ACCENT)])
    style.configure("Treeview", background=INPUT, rowheight=29)
    style.configure("Treeview.Heading", background=PANEL, foreground=MUTED, padding=5)
    style.map("Treeview", background=[("selected", "#4d3f75")], foreground=[("selected", TEXT)])
    style.configure("TNotebook.Tab", padding=(8, 5))
    style.map("TNotebook.Tab", background=[("selected", INPUT)])
    style.map("TCombobox", fieldbackground=[("readonly", INPUT)], foreground=[("readonly", TEXT)])


class AstralWindow:
    def __init__(self, root: tk.Tk, app_root: Path, runner: Runner = EDIT_RUNNER, objective_runner=run_codex,
                 *, savi_writer=None):
        self.root = root
        self.app_root = app_root
        recover_interrupted(app_root)
        self.runner = runner
        self.objective_runner = objective_runner
        self.savi_writer = savi_writer
        self.pending_objective = None
        self.spawn_paste = None
        worlds = sorted(saved_worlds())
        selected_world = active_world(app_root)
        self.spawn_context = selected_world if selected_world and WORLD.fullmatch(selected_world) else (
            worlds[0] if len(worlds) == 1 else None
        )
        self.spawn_build = False
        self.images = ()
        self.references = ()
        self.savi_images = ()
        self.events: SimpleQueue[tuple[str, str]] = SimpleQueue()
        self.active = False
        self.probing = False
        self.next_probe = time.monotonic() + 5
        self.image_copy_active = False
        self.history = None
        self.pinned_attempts = {}
        self.displayed_attempt = None
        self.running_task = None
        self.spawn_worker_scope = None
        self.feedback_worker_task = None
        self.objective_target = None
        self.spawn_footer = None
        self.follow_worker = False
        self.overview_history = None
        self.status = tk.StringVar(root, "Ready")
        self.project = tk.StringVar(root)
        self.retry_override = tk.StringVar(root)
        self.retry_info = tk.StringVar(root)
        self.feedback_drafts = {}
        self.inline_reply = None
        self.feedback_images = {}
        self.feedback_task = None
        self.feedback_info = tk.StringVar(root)

        root.title("Astral")
        root.geometry("1220x850")
        root.minsize(900, 730)
        root.configure(background=BACKGROUND)
        configure_style(root)
        root.columnconfigure(1, weight=1)
        root.rowconfigure(1, weight=1)
        header = ttk.Frame(root, style="Chrome.TFrame", padding=(16, 11))
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 1))
        header.columnconfigure(2, weight=1)
        brand = ttk.Frame(header, style="Chrome.TFrame")
        brand.grid(row=0, column=0, sticky="w")
        ttk.Label(brand, text="ASTRAL", style="Wordmark.TLabel").pack(anchor="w")
        ttk.Label(brand, text="DEVELOPMENT CONTROL SYSTEM", style="Caption.TLabel").pack(anchor="w")
        orchestrator = ttk.Frame(header, style="Chrome.TFrame")
        orchestrator.grid(row=0, column=1, padx=(36, 12))
        ttk.Label(orchestrator, text="Orchestrator", style="Chrome.TLabel").pack(side="left", padx=(0, 8))
        self.pause_production = Event()
        self.pause_button = ttk.Button(header, text="Pause after this step", command=self.pause_after_step)

        sidebar = ttk.Frame(root, style="Chrome.TFrame", padding=(10, 16), width=184)
        sidebar.grid(row=1, column=0, sticky="ns")
        sidebar.grid_propagate(False)
        sidebar.columnconfigure(0, weight=1)
        ttk.Label(sidebar, text="WORKSPACE", style="Caption.TLabel").grid(
            row=0, column=0, sticky="w", padx=10, pady=(0, 8),
        )
        content = ttk.Frame(root, style="App.TFrame", padding=(18, 13, 18, 12))
        content.grid(row=1, column=1, sticky="nsew")
        content.columnconfigure(0, weight=1)
        content.rowconfigure(1, weight=1)
        self.page_title = tk.StringVar(root)
        ttk.Label(content, textvariable=self.page_title, style="Title.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 8),
        )
        self.command = ScrollPage(content)
        overview = self.command.body
        overview.columnconfigure(0, weight=3, uniform="overview")
        overview.columnconfigure(1, weight=2, uniform="overview")
        card = card_frame(overview)
        card.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        card.columnconfigure(0, weight=1)
        ttk.Label(card, text="What shall we build?", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        objective_frame, self.objective_input = text_area(card, height=3)
        self.objective_input.bind("<<Paste>>", self.paste_objective)
        self.objective_input.bind("<KeyRelease>", lambda _: self.show_target())
        self.objective_input.configure(undo=False)
        objective_frame.grid(row=1, column=0, columnspan=2, sticky="ew", pady=10)
        self.spawn_status = tk.StringVar(root, f"Active Spawn world: {self.spawn_context}" if self.spawn_context
                                         else "Select a world in Spawn & Savi." if worlds else "")
        self.spawn_label = ttk.Label(card, textvariable=self.spawn_status)
        self.spawn_label.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(7, 2))
        self.project.trace_add("write", lambda *_: self.show_target())
        ttk.Label(card, text="Local project (optional for Spawn)").grid(row=2, column=0, sticky="w")
        ttk.Entry(card, textvariable=self.project).grid(row=3, column=0, sticky="ew")
        ttk.Button(card, text="Browse…", command=self.browse).grid(row=3, column=1, padx=(6, 0))
        self.objective_button = ttk.Button(card, text="Submit", style="Submit.TButton", command=self.submit_objective)
        self.objective_button.grid(row=8, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        extras = ttk.Frame(card)
        extras.grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Button(extras, text="Attach images…", command=self.attach_images).pack(side="left")
        self.reference_button = ttk.Button(extras, text="Add reference file…", command=self.attach_references)
        self.reference_button.pack(side="left", padx=6)
        ttk.Button(extras, text="Clear", command=self.clear_attachments).pack(side="left")
        self.image_status = tk.StringVar(root, "No references attached")
        self.image_label = ttk.Label(card, textvariable=self.image_status)
        self.image_label.grid(row=7, column=0, columnspan=2, sticky="ew")
        workflow = card_frame(overview)
        workflow.grid(row=0, column=1, sticky="nsew", padx=(3, 0))
        workflow.columnconfigure(0, weight=1)
        workflow.rowconfigure(3, weight=1)
        workflow_header = ttk.Frame(workflow)
        workflow_header.grid(row=0, column=0, sticky="ew")
        ttk.Label(workflow_header, text="Current workflow", style="Heading.TLabel").pack(side="left")
        ttk.Button(workflow_header, text="Refresh", style="Compact.TButton",
                   command=self.refresh_history).pack(side="right")
        self.overview_state = wrapped_label(workflow, style="Muted.TLabel")
        self.overview_state.grid(row=1, column=0, sticky="ew", pady=(4, 2))
        self.overview_next = tk.StringVar(root)
        next_label = wrapped_label(workflow, textvariable=self.overview_next, style="Next.TLabel")
        next_label.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        self.route = tk.StringVar(root, "No saved workflow.")
        route_frame, self.route_text = text_area(workflow, height=6)
        route_frame.grid(row=3, column=0, sticky="nsew")
        self.workflow = tk.StringVar(root, "Ready for an objective.")
        actions = ttk.Frame(workflow)
        actions.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        actions.columnconfigure((0, 1), weight=1, uniform="workflow_actions")
        self.workflow_buttons = [
            ttk.Button(actions, text=label, style="Compact.TButton",
                       command=lambda key=key: self.open_workflow_action(key))
            for key, label in (("task", "Open task"), ("handoff", "Savi handoff"),
                               ("feedback", "Feedback"), ("check", "Check dev"),
                               ("dev", "Verified dev world"))
        ]
        copy_actions = ttk.Frame(workflow)
        copy_actions.grid(row=5, column=0, sticky="ew")
        self.savi_brief = ""
        self.savi_origin = None
        self.savi_brief_world = None
        self.savi_brief_feedback = None
        self.savi_prompt_index = 0
        self.copy_brief = ttk.Button(copy_actions, text="Copy Savi brief", command=self.copy_savi_brief)
        self.copy_references = ttk.Button(copy_actions, text="Copy reference image",
                                          command=self.copy_reference_image)
        card.bind("<Configure>", self.resize_command)
        self.build_recent_tasks()
        self.build_overview_resources()
        self.history_page = ttk.Frame(content, style="App.TFrame")
        self.history_page.columnconfigure(0, weight=1)
        self.build_history(self.history_page)
        self.usage_tab = UsageTab(content, app_root, self.open_saved_attempt, self.check_models)
        self.usage_tab.build_header_selector(orchestrator)
        self.usage_tab.quota.trace_add("write", lambda *_: self.show_overview_allowance())
        self.usage_tab.supervisor_status.trace_add("write", lambda *_: self.update_overview_workflow())
        self.workflow.trace_add("write", lambda *_: self.update_overview_workflow())
        self.route.trace_add("write", lambda *_: self.update_overview_workflow())
        self.show_overview_allowance()
        self.spawn_page = SpawnPanel(content, app_root, self.open_saved_attempt, self.update_lock_ins,
                                     self.copy_spawn_prompt, text_area, set_text,
                                     copy_reference=self.copy_spawn_image,
                                     scroll_page=ScrollPage,
                                     dispatch=self.submit_spawn_handoff,
                                     scope_changed=self.clear_spawn_result,
                                     selected_world=self.spawn_context, select_world=self.select_spawn_world)
        self.settings_page = SettingsPanel(content, app_root, self.usage_tab.reload_supervisor, self.check_models,
                                           scroll_page=ScrollPage)
        self.memory_page = MemoryPanel(content, app_root, self.open_saved_attempt, text_area, set_text)
        self.usage_tab.bind("<<SupervisorSaved>>", lambda _: self.settings_page.supervisor_changed())
        destinations = {
            self.command: ("Overview", "Command Centre"),
            self.usage_tab: ("Agents", "Agents & Usage"),
            self.spawn_page: ("Spawn & Savi", "Spawn & Savi"),
            self.history_page: ("Tasks", "Task Orchestrator"),
            self.memory_page: ("Memory", "Memory"),
            self.settings_page: ("Settings", "Settings"),
        }
        self.page_titles = {view: title for view, (_, title) in destinations.items()}
        self.nav_buttons = {}
        for row, (view, (label, _)) in enumerate(destinations.items(), start=1):
            button = ttk.Button(sidebar, text=label, style="Nav.TButton", command=lambda view=view: self.show_page(view))
            button.grid(row=row, column=0, sticky="ew", pady=(0, 4))
            self.nav_buttons[view] = button
        self.current_page = None
        self.show_page(self.command)
        footer = ttk.Label(root, textvariable=self.status, style="Status.TLabel", padding=(16, 6))
        footer.grid(row=2, column=0, columnspan=2, sticky="ew")
        footer.bind("<Configure>", lambda event: footer.configure(wraplength=max(1, event.width - 32)))
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.poll_job = root.after(70, self.poll_events)

    def resize_command(self, event):
        self.spawn_label.configure(wraplength=max(1, event.width - 36))
        self.image_label.configure(wraplength=max(1, event.width - 36))

    def show_target(self):
        request = self.objective_input.get("1.0", "end-1c")
        project = self.project.get().strip()
        use_spawn = self.spawn_build or "spawn" in request.lower()
        explicit = WORLD.search(request.lower()) if use_spawn or not project else None
        if explicit:
            self.spawn_status.set(f"Target Spawn world: {explicit[0]}")
        elif self.spawn_context and (use_spawn or not project):
            self.spawn_status.set(f"Active Spawn world: {self.spawn_context}")
        elif project:
            self.spawn_status.set(f"Target project: {project}")
        else:
            self.spawn_status.set("Select a project or Spawn world when needed.")

    def build_recent_tasks(self):
        panel = card_frame(self.command.body)
        panel.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(10, 0))
        ttk.Label(panel, text="Recent tasks", style="Heading.TLabel").pack(anchor="w")
        self.recent_status = tk.StringVar(self.root)
        ttk.Label(panel, textvariable=self.recent_status).pack(anchor="w")
        table = ttk.Frame(panel)
        table.pack(fill="both", expand=True, pady=(6, 0))
        self.recent_tasks = ttk.Treeview(table, columns=("request", "status", "result", "workflow"), show="headings",
                                         height=3, selectmode="browse")
        self.recent_tasks.heading("request", text="Request")
        self.recent_tasks.heading("workflow", text="Status")
        self.recent_tasks.configure(displaycolumns=("request", "workflow", "result"))
        self.recent_tasks.heading("result", text="Latest result")
        self.recent_tasks.column("request", width=250)
        self.recent_tasks.column("workflow", width=137, stretch=False)
        self.recent_tasks.column("result", width=300)
        scrollbar = ttk.Scrollbar(table, orient="vertical", command=self.recent_tasks.yview)
        scrollbar.pack(side="right", fill="y")
        self.recent_tasks.configure(yscrollcommand=scrollbar.set)
        self.recent_tasks.pack(fill="both", expand=True)
        self.recent_tasks.bind("<<TreeviewSelect>>", self.open_recent_task)
        self.recent_attempts = {}

    def build_overview_resources(self):
        resources = ttk.Frame(self.command.body, style="App.TFrame")
        resources.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        resources.columnconfigure((0, 1, 2), weight=1, uniform="resources")
        allowance, lock_ins, activity = (card_frame(resources) for _ in range(3))
        for index, (panel, title) in enumerate((
            (allowance, "Codex allowance"), (lock_ins, "Savi Lock-ins"), (activity, "System activity"),
        )):
            panel.grid(row=0, column=index, sticky="nsew", padx=(0, 6) if index < 2 else 0)
            ttk.Label(panel, text=title, style="Heading.TLabel").pack(anchor="w")
        self.allowance_summary = ttk.Label(allowance, justify="left", wraplength=200)
        self.allowance_summary.pack(fill="x", pady=(4, 5))
        ttk.Button(allowance, text="Refresh allowance",
                   command=lambda: self.usage_tab.refresh_quota()).pack(anchor="w")
        self.lock_in_status = tk.StringVar(self.root)
        lock_in_summary = ttk.Label(lock_ins, textvariable=self.lock_in_status, justify="left", wraplength=200)
        lock_in_summary.pack(fill="x", pady=(4, 5))
        ttk.Button(lock_ins, text="Update Lock-ins…", command=self.update_lock_ins).pack(anchor="w")
        self.show_lock_ins()
        self.activity_summary = ttk.Label(activity, justify="left", wraplength=200)
        self.activity_summary.pack(fill="x", pady=(4, 0))

        def wrap_resources(event):
            # The equal-width cards share the viewport. Wrapping from a
            # label's measured width can shift the requested width of the row.
            width = max(1, (event.width - 7) // 3 - 30)
            for label in (self.allowance_summary, lock_in_summary, self.activity_summary):
                if int(label.cget("wraplength")) != width:
                    label.configure(wraplength=width)

        self.command.canvas.bind("<Configure>", wrap_resources, add="+")

    def show_overview_allowance(self):
        self.allowance_summary.configure(text=self.usage_tab.quota.get())

    def resize_tasks(self, event):
        compact = event.width < 795
        if compact != getattr(self, "tasks_compact", None):
            self.tasks_compact = compact
            self.attempts.configure(height=1 if compact else 2)
            if self.attempts.selection():
                self.attempts.see(self.attempts.selection()[0])
        self.layout_attempt_pane()

    def layout_attempt_pane(self, _event=None):
        tab = self.result_tabs.select()
        compact = getattr(self, "tasks_compact", False)
        result = tab == str(self.outcome_tab)
        feedback = tab == str(self.feedback_tab)
        if feedback or (compact and result):
            self.attempt_timeline.grid_remove()
        else:
            self.attempt_timeline.grid()
        self.attempt_heading.configure(text="Creator feedback" if feedback else
                                       "Task outcome" if result else "Recorded attempts")
        if feedback or self.history is None:
            self.retry_bar.grid_remove()
        else:
            self.retry_bar.grid()
        mode = (compact, result)
        if mode != getattr(self, "attempt_pane_mode", None) and self.task_panes.winfo_height() > 300:
            self.attempt_pane_mode = mode
            self.task_panes.sashpos(0, (210 if mode[1] else 180) if compact else 235)

    def open_workflow_action(self, action):
        history = self.overview_history
        if not history:
            return
        task_id = history.task["task_id"]
        latest = history.attempts[-1]
        if action == "dev":
            deployment = confirmed_dev(history)
            if deployment and deployment[2]:
                webbrowser.open(deployment[2])
            return
        if action == "handoff":
            handoff = available_handoff(history)
            number = handoff.attempt if handoff else latest["number"]
            brief = next((item for item in history.attempts if item["number"] == number), None)
            if brief and brief["outcome"] == "handoff_recommended":
                self.show_page(self.spawn_page)
                self.spawn_page.show_handoff(brief, history.task["prompt"])
            return
        if action == "task":
            self.open_saved_attempt(task_id, latest["number"])
            return
        self.show_page(self.history_page)
        self.refresh_history(task_id)
        self.result_tabs.select(self.feedback_tab)
        if action == "check" and available_handoff(self.history):
            self.submit_handoff("check")

    def update_overview_workflow(self):
        history = self.overview_history
        supervisor = self.usage_tab.supervisor_status.get()
        runtime = self.workflow.get()
        sections = []
        actions = []
        if history:
            plan = history.plan
            latest = history.attempts[-1]
            state = workflow_state(plan, latest)
            label = state_label(state) if plan else f"Saved attempt · {state_label(state)}"
            owner, action = next_step(history)
            self.overview_next.set(f"Your next action · {action}" if owner == "creator" else "")
            objective = plan.effective_objective if plan else history.task["prompt"]
            sections.append(("Objective", objective))
            if plan:
                completed, remaining = progress(plan)
                route = {"direct": "Direct", "savi": "Savi", "mixed": "Direct + Savi"}.get(plan.route, plan.route)
                sections.append(("Route · " + route, plan.routing_reason or "No reason recorded."))
                phase = plan.current
                if phase:
                    detail = PHASE_NAMES[phase.kind] + " · " + worker_label(phase.worker)
                    if phase.status == "running":
                        current = next((item for item in reversed(history.attempts)
                                        if item["outcome"] == "running" and item["number"] in phase.attempts), None)
                        if current:
                            detail += " · " + requested_model_label(current)
                    sections.insert(1, ("Current phase", detail))
                    reason = plan.hold or (phase.handoff.message if phase.handoff else "") or phase_outcome(phase)
                    if reason and reason != action and (plan.hold or state in (
                            "awaiting_savi", "awaiting_creator_input", "blocked", "failed")):
                        sections.append(("Waiting or blocked reason", reason))
                label += f" · {completed} complete / {remaining} remaining"
            else:
                sections.append(("", "No persistent plan saved."))
            actions.append(0)
            handoff = available_handoff(history)
            if handoff or (not plan and latest["outcome"] == "handoff_recommended"):
                actions.append(1)
            if not self.active and latest["outcome"] != "running":
                if owner == "creator" and continue_block_reason(history) is None:
                    actions.append(2)
                if handoff and handoff.started is not None:
                    actions.append(3)
            deployment = confirmed_dev(history)
            if deployment and deployment[2]:
                actions.append(4)
            if deployment and state == "blocked":
                sections.append(("Last confirmed dev revision", deployment[1]))
            if owner and owner != "creator":
                sections.append(("Next · " + worker_label(owner), action))
            sections.append(("", self.route.get()))
        else:
            state = "running" if self.active else "idle"
            label = "Supervisor working · Saving first attempt" if self.active else "Supervisor idle · Ready for an objective"
            self.overview_next.set("")
            sections.append(("", runtime))
        sections.append(("", supervisor))
        self.overview_state.configure(text=label, foreground=STATE_COLORS.get(state, MUTED))
        for button in self.workflow_buttons:
            button.grid_remove()
        for position, index in enumerate(actions):
            self.workflow_buttons[index].grid(row=position // 2, column=position % 2,
                                              sticky="ew", padx=(0, 4) if position % 2 == 0 else 0, pady=(0, 3))
        if sections != getattr(self, "overview_sections", None):
            same_task = history and history.task["task_id"] == getattr(self, "overview_rendered_task", None)
            show_answer(self.route_text, sections, preserve_scroll=same_task, compact=True)
            self.overview_sections = sections
        self.overview_rendered_task = history.task["task_id"] if history else None
        if history and runtime == "Ready for an objective.":
            display_time = (latest["finished_at"] or latest["started_at"])[:19].replace("T", " ")
            runtime = f"{display_time} UTC\n" + state_label(latest["outcome"])
        self.activity_summary.configure(text=runtime)

    def open_recent_task(self, _event=None):
        selected = self.recent_tasks.selection()
        if not selected or self.current_page != self.command:
            return
        task_id = selected[0]
        number = self.recent_attempts.get(task_id)
        if number is not None:
            self.recent_tasks.selection_remove(task_id)
            self.open_saved_attempt(task_id, number)

    def show_page(self, view):
        if view == self.current_page:
            return
        if self.current_page is not None:
            if self.current_page == self.usage_tab:
                self.usage_tab.stop_quota_polling()
            elif self.current_page == self.spawn_page:
                self.spawn_page.close_preview()
            self.current_page.grid_remove()
            self.nav_buttons[self.current_page].state(["!selected"])
        self.current_page = view
        view.grid(row=1, column=0, sticky="nsew")
        self.nav_buttons[view].state(["selected"])
        self.page_title.set(self.page_titles[view])
        if view == self.usage_tab:
            self.usage_tab.refresh()
            self.usage_tab.start_quota_polling()
        elif view == self.spawn_page:
            self.spawn_page.refresh()
        elif view == self.settings_page:
            self.settings_page.refresh()
        elif view == self.memory_page:
            self.memory_page.set_scope(self.project.get().strip(), self.spawn_context)
        elif view in (self.command, self.history_page):
            self.refresh_history(keep_selection=True)

    def build_history(self, parent):
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(1, weight=1)
        metrics = ttk.Frame(parent, style="App.TFrame")
        metrics.grid(row=0, column=0, sticky="ew", pady=(0, 9))
        metrics.columnconfigure((0, 1, 2, 3), weight=1, uniform="metrics")
        self.task_counts = {}
        for index, label in enumerate(("Saved tasks", "Running", "Waiting / blocked", "Completed")):
            tile = card_frame(metrics, (10, 5))
            tile.grid(row=0, column=index, sticky="ew", padx=(0, 6) if index < 3 else 0)
            ttk.Label(tile, text=label, style="Muted.TLabel").pack(anchor="w")
            count = self.task_counts[label] = tk.StringVar(self.root, "0")
            ttk.Label(tile, textvariable=count, style="Count.TLabel").pack(anchor="w")

        self.task_panes = ttk.Panedwindow(parent, orient="vertical")
        self.task_panes.grid(row=1, column=0, sticky="nsew")
        dashboard = ttk.Frame(self.task_panes, style="App.TFrame", height=230)
        dashboard.grid_propagate(False)
        self.task_panes.add(dashboard, weight=0)
        dashboard.columnconfigure(0, weight=3, uniform="tasks")
        dashboard.columnconfigure(1, weight=5, uniform="tasks")
        dashboard.columnconfigure(2, weight=3, uniform="tasks")
        dashboard.rowconfigure(0, weight=1)
        listing = card_frame(dashboard, 9)
        listing.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        listing.columnconfigure(0, weight=1)
        listing.rowconfigure(1, weight=1)
        ttk.Label(listing, text="Task queue", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        self.queue_note = ttk.Label(listing, style="Muted.TLabel")
        self.queue_note.grid(row=2, column=0, sticky="w", pady=(4, 0))

        pipeline = card_frame(dashboard, 9)
        pipeline.grid(row=0, column=1, sticky="nsew", padx=(0, 6))
        ttk.Label(pipeline, text="Execution plan", style="Heading.TLabel").pack(anchor="w")
        self.plan_state = ttk.Label(pipeline, style="Muted.TLabel")
        self.plan_state.pack(fill="x", pady=(3, 1))
        self.phase_progress = ttk.Progressbar(pipeline, style="Phase.Horizontal.TProgressbar")
        self.phase_progress.pack(fill="x", pady=(1, 4))
        self.plan_next = tk.StringVar(self.root)
        wrapped_label(pipeline, textvariable=self.plan_next, style="Next.TLabel").pack(fill="x", pady=(0, 4))
        plan_frame, self.plan_text = text_area(pipeline, height=5)
        plan_frame.pack(fill="both", expand=True)
        self.evidence_card = card_frame(dashboard, 9)
        self.evidence_card.grid(row=0, column=2, sticky="nsew")
        evidence_header = ttk.Frame(self.evidence_card)
        evidence_header.pack(fill="x")
        ttk.Label(evidence_header, text="Activity", style="Heading.TLabel").pack(side="left")
        ttk.Label(evidence_header, text="UTC", style="Muted.TLabel").pack(side="right")
        evidence_frame, self.evidence_text = text_area(self.evidence_card, height=7)
        evidence_frame.pack(fill="both", expand=True, pady=(5, 0))
        self.task_panes.bind("<Configure>", self.resize_tasks)
        dashboard.bind("<Map>", lambda _: self.layout_attempt_pane())

        panel = card_frame(self.task_panes, 9)
        self.task_panes.add(panel, weight=1)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(3, weight=1)
        table = ttk.Frame(listing)
        table.grid(row=1, column=0, sticky="nsew", pady=(5, 0))
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.tasks = ttk.Treeview(
            table, columns=("request", "project", "status", "updated", "model"),
            show="headings", height=6, selectmode="browse",
        )
        self.tasks.heading("request", text="Request")
        self.tasks.heading("project", text="Project")
        self.tasks.heading("status", text="Status")
        self.tasks.heading("updated", text="Updated (UTC)")
        self.tasks.heading("model", text="Model (requested)")
        self.tasks.column("request", width=105, minwidth=70)
        self.tasks.column("project", width=105, minwidth=85)
        self.tasks.column("status", width=97, minwidth=83)
        self.tasks["displaycolumns"] = ("request",)
        self.tasks.heading("request", text="Objective / status")
        self.tasks.configure(show="tree")
        self.tasks.column("#0", width=115, minwidth=75)
        for state, color in STATE_COLORS.items():
            self.tasks.tag_configure(state, foreground=color)
            self.recent_tasks.tag_configure(state, foreground=color)
        self.tasks.column("updated", width=147, minwidth=126, stretch=False)
        self.tasks.column("model", width=110, minwidth=98)
        self.tasks.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tasks.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tasks.configure(yscrollcommand=scroll.set, displaycolumns=())
        queue_scroll = ttk.Scrollbar(table, orient="horizontal", command=self.tasks.xview)
        queue_scroll.grid(row=1, column=0, sticky="ew")
        self.tasks.configure(xscrollcommand=queue_scroll.set)
        self.tasks.column("#0", width=285, stretch=False)
        table.grid_propagate(False)
        table.configure(width=140)
        self.tasks.bind("<<TreeviewSelect>>", self.task_selected)

        evidence_tools = ttk.Frame(panel)
        evidence_tools.grid(row=0, column=0, sticky="ew", pady=(0, 5))
        self.attempt_heading = ttk.Label(evidence_tools, text="Recorded attempts", style="Heading.TLabel")
        self.attempt_heading.pack(side="left")
        ttk.Button(evidence_tools, text="Refresh", command=self.refresh_history).pack(side="right")
        ttk.Button(evidence_tools, text="Expand final answer", command=self.expand_answer).pack(side="right", padx=5)
        self.latest_result = tk.StringVar(self.root, "Select a saved task.")
        self.dev_url = None
        self.dev_button = ttk.Button(evidence_tools, text="Open Spawn dev", command=self.open_dev)
        timeline = self.attempt_timeline = ttk.Frame(panel)
        timeline.grid(row=1, column=0, sticky="ew", pady=(0, 5))
        timeline.columnconfigure(0, weight=1)
        self.attempts = ttk.Treeview(timeline, columns=("attempt", "outcome", "started"),
                                     show="headings", height=2, selectmode="browse")
        for key, label, width, stretch in (
            ("attempt", "Attempt / stage", 112, True),
            ("outcome", "Outcome", 104, True),
            ("started", "Started", 133, False),
        ):
            self.attempts.heading(key, text=label)
            self.attempts.column(key, width=width, minwidth=64, stretch=stretch)
        self.attempts.grid(row=0, column=0, sticky="ew")
        attempt_scroll = ttk.Scrollbar(timeline, orient="vertical", command=self.attempts.yview)
        attempt_scroll.grid(row=0, column=1, sticky="ns")
        self.attempts.configure(yscrollcommand=attempt_scroll.set)
        self.attempts.bind("<<TreeviewSelect>>", self.attempt_selected)
        # Tk computes the one-row viewport only after the compact timeline is mapped.
        self.attempts.bind("<Configure>", self.reveal_selected_attempt)
        self.attempts.bind("<Map>", self.reveal_selected_attempt)
        self.retry_bar = ttk.Frame(panel)
        self.retry_bar.grid(row=2, column=0, sticky="ew", pady=(0, 5))
        self.retry_bar.columnconfigure(1, weight=1)
        self.retry_note = wrapped_label(self.retry_bar, textvariable=self.retry_info, style="Muted.TLabel")
        self.retry_note.grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, 2))
        self.retry_label = ttk.Label(self.retry_bar, text="Model override (optional)")
        self.retry_label.grid(row=1, column=0, sticky="w", padx=(0, 6))
        self.retry_entry = ttk.Entry(self.retry_bar, textvariable=self.retry_override, width=14)
        self.retry_entry.grid(row=1, column=1, sticky="ew", padx=(0, 6))
        self.retry_button = ttk.Button(self.retry_bar, text="Re-attempt task", command=self.submit_retry)
        self.retry_button.grid(row=1, column=2, sticky="e")
        self.retry_bar.grid_remove()
        tabs = self.result_tabs = ttk.Notebook(panel)
        tabs.grid(row=3, column=0, sticky="nsew")
        summary_frame, self.summary = text_area(tabs, height=4)
        answer_frame, self.answer = text_area(tabs, height=4)
        raw_frame, self.worker_output = text_area(tabs, height=4)
        diff_frame, self.diff = text_area(tabs, height=4, wrap="none")
        images_frame, self.history_images = text_area(tabs, height=4)
        result_frame, self.outcome_text = text_area(tabs, height=4)
        tabs.add(summary_frame, text="Attempt details")
        tabs.add(result_frame, text="Task result")
        self.outcome_tab = result_frame
        tabs.add(answer_frame, text="Final answer")
        tabs.add(raw_frame, text="Worker output")
        tabs.add(diff_frame, text="Git diff")
        tabs.add(images_frame, text="Images")
        self.feedback_tab = ttk.Frame(tabs, padding=10)
        self.feedback_tab.columnconfigure(0, weight=1)
        self.feedback_tab.rowconfigure(2, weight=1)
        tabs.add(self.feedback_tab, text="Your feedback")
        feedback_note = ttk.Label(self.feedback_tab, textvariable=self.feedback_info, justify="left")
        feedback_note.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        self.feedback_tab.bind("<Configure>", lambda event: feedback_note.configure(wraplength=max(1, event.width - 20)))
        feedback_frame, self.feedback_input = text_area(self.feedback_tab, height=3)
        feedback_frame.grid(row=2, column=0, sticky="nsew", pady=(2, 4))
        attachments = ttk.Frame(self.feedback_tab)
        attachments.grid(row=1, column=0, sticky="ew")
        self.attach_feedback_button = ttk.Button(attachments, text="Attach images…", command=self.attach_feedback_images)
        self.attach_feedback_button.pack(side="left")
        self.clear_feedback_images_button = ttk.Button(attachments, text="Clear images", command=self.clear_feedback_images)
        self.clear_feedback_images_button.pack(side="left", padx=5)
        self.feedback_image_status = ttk.Label(attachments)
        self.feedback_image_status.pack(side="left")
        feedback_actions = ttk.Frame(self.feedback_tab)
        feedback_actions.grid(row=3, column=0, sticky="ew")
        self.continue_button = ttk.Button(feedback_actions, text="Continue task", style="Submit.TButton",
                                          command=self.submit_feedback)
        self.continue_button.pack(side="left", padx=(0, 6))
        self.save_feedback_button = ttk.Button(feedback_actions, text="Save feedback", command=self.save_feedback)
        self.save_feedback_button.pack(side="left")
        self.handoff_button = ttk.Menubutton(feedback_actions, text="Savi actions")
        self.handoff_menu = tk.Menu(self.handoff_button, tearoff=False)
        self.handoff_button.configure(menu=self.handoff_menu)
        self.feedback_button = ttk.Button(self.retry_bar, text="Continue task with feedback…", style="Submit.TButton",
                                          command=lambda: self.result_tabs.select(self.feedback_tab))
        self.feedback_button.grid(row=1, column=3, sticky="e", padx=(6, 0))
        tabs.bind("<<NotebookTabChanged>>", self.layout_attempt_pane)

    def update_feedback_controls(self):
        task_id = self.history.task["task_id"] if self.history else None
        if task_id != self.feedback_task:
            if self.feedback_task:
                self.feedback_drafts[self.feedback_task] = self.feedback_input.get("1.0", "end-1c")
            self.feedback_input.configure(state="normal")
            self.feedback_input.delete("1.0", "end")
            self.feedback_input.insert("1.0", self.feedback_drafts.get(task_id, ""))
            self.feedback_task = task_id
        blocked = continue_block_reason(self.history)
        latest = self.history.attempts[-1] if self.history else None
        can_save = bool(latest and latest["outcome"] != "running" and not self.active)
        revise = bool(latest and latest["objective_stage"] == "Savi handoff")
        saved_route = read_work_route(latest) if revise else None
        mixed_handoff = bool(revise and (latest["outcome"] == "handoff_recommended"
                                         or saved_route and saved_route.mode == "mixed"))
        revise_only = revise and not mixed_handoff
        if blocked:
            self.feedback_info.set("Save feedback for future work. Saving does not start a run." if can_save else blocked)
        else:
            number = self.history.attempts[-1]["number"]
            self.feedback_info.set(f"Describe what to correct in handoff {number}. Astral keeps the earlier brief." if revise else
                                   f"Reply to the latest saved result (attempt {number}). Continuing keeps the task ID "
                                   "and its earlier attempts.")
            if mixed_handoff:
                self.feedback_info.set("This draft is ready to revise or copy. If you later send it to Savi and Savi finishes, report what changed so Astral can verify dev.")
        state = "normal" if not self.active and not blocked else "disabled"
        self.feedback_input.configure(state="normal" if can_save else "disabled")
        self.continue_button.configure(state=state, text="Revise handoff" if revise_only else "Continue task")
        self.attach_feedback_button.configure(state=state)
        self.update_feedback_images()
        self.save_feedback_button.configure(state="normal" if can_save else "disabled")
        self.feedback_button.configure(state="normal" if can_save else "disabled",
                                       text="Revise handoff…" if revise_only else "Give feedback…" if blocked else "Continue task with feedback…")
        if can_save:
            self.feedback_button.grid()
        else:
            self.feedback_button.grid_remove()
        phase = self.history.plan.current if self.history and self.history.plan else None
        h = available_handoff(self.history) if phase else None
        self.handoff_button.pack_forget()
        if h and not self.history.plan.hold:
            self.handoff_button.pack(side="left", padx=6)
            self.handoff_button.configure(state=state)
            self.handoff_menu.delete(0, "end")
            for action, label in (("start", "Savi has started / resume monitoring"),
                                  ("finish", "Savi has finished — Check dev"),
                                  ("check", "Check dev again"),
                                  ("note", "Save Savi response or notes from feedback"),
                                  ("pause", "Pause monitoring"), ("revise", "Revise handoff using feedback"),
                                  ("confirm", f"Confirm construction at {(h.review or '')[:12]}")):
                enabled = ((action != "confirm" or bool(h.review)) and
                           (action != "check" or h.started is not None) and
                           (action != "pause" or h.next_poll is not None))
                self.handoff_menu.add_command(label=label, state="normal" if enabled else "disabled",
                                              command=lambda a=action: self.submit_handoff(a))
            self.feedback_info.set((h.message or "After sending the prompt, choose Savi has started.") +
                                   " Use Savi actions for delivery, notes or revisions.")

    def submit_handoff(self, action):
        if self.active or not self.history or not available_handoff(self.history):
            return
        phase = self.history.plan.current
        text = self.feedback_input.get("1.0", "end-1c").strip() if action in ("note", "revise", "finish") else ""
        self.start_worker("Checking the saved Savi handoff…", self.run_handoff, self.history.plan.task_id,
                          phase.phase_id, action, text, phase.handoff.review)

    def run_handoff(self, task, phase, action, text, revision):
        result = handoff_action(self.app_root, task, action, phase_id=phase, text=text, revision=revision,
                                runner=self.objective_runner, savi_writer=self.savi_writer,
                                notify=self.stage_update, on_started=self.started)
        if text:
            self.events.put(("feedback_saved", task))
        return result

    def submit_spawn_handoff(self, scope, phase, action, text, revision):
        if self.active or self.spawn_page.scope != scope:
            return
        _, (task, attempt), _ = scope
        self.start_worker("Updating the saved Savi handoff…", self.run_spawn_handoff,
                          task, attempt, phase, action, text, revision, spawn_scope=scope)

    def run_spawn_handoff(self, task, attempt, phase, action, text, revision):
        result = handoff_action(self.app_root, task, action, phase_id=phase, text=text, revision=revision,
                                expected_brief=attempt, runner=self.objective_runner, savi_writer=self.savi_writer,
                                notify=self.stage_update, on_started=self.started)
        if action == "revise" and result == task:
            self.events.put(("brief_revised", (task, attempt)))
        return result

    def spawn_worker_visible(self):
        if self.current_page != self.spawn_page or self.spawn_worker_scope is None:
            return True
        if isinstance(self.spawn_worker_scope, Probe):
            probe = self.spawn_worker_scope
            key = self.spawn_page.scope[1]
            phase = self.spawn_page.phase
            return key is not None and key[0] == probe.task and phase is not None and phase.phase_id == probe.phase
        return self.spawn_page.scope == self.spawn_worker_scope

    def probe_handoffs(self):
        probe = None
        try:
            probe = probe_due(self.app_root)
        except (ValueError, OSError, sqlite3.Error):
            self.events.put(("probe_error", "Dev monitoring could not read saved state. Check the task history."))
        finally:
            self.events.put(("probe_done", probe))

    def check_stable_dev(self, probe):
        return verify_probe(self.app_root, probe, runner=self.objective_runner, savi_writer=self.savi_writer,
                            notify=self.stage_update, on_started=self.started)

    def update_feedback_images(self):
        images = self.feedback_images.get(self.feedback_task, ())
        self.feedback_image_status.configure(text=f"{len(images)} image(s) for next continuation" if images else "")
        self.clear_feedback_images_button.configure(state="normal" if images and not self.active else "disabled")

    def attach_feedback_images(self):
        if self.active or continue_block_reason(self.history):
            return
        if images := self.select_images():
            current = self.feedback_images.get(self.feedback_task, ())
            self.feedback_images[self.feedback_task] = tuple(dict.fromkeys((*current, *images)))
            self.update_feedback_images()

    def clear_feedback_images(self):
        self.feedback_images.pop(self.feedback_task, None)
        self.update_feedback_images()

    def save_feedback(self):
        if self.history is None or self.active:
            return
        task_id = self.history.task["task_id"]
        number = self.history.attempts[-1]["number"]
        try:
            save_task_feedback(self.app_root, task_id, number, self.feedback_input.get("1.0", "end-1c"))
        except (ValueError, OSError, sqlite3.Error) as error:
            self.status.set(str(error))
            return
        self.load_task(task_id)
        self.status.set(f"Feedback saved on attempt {number}.")

    def submit_feedback(self):
        if self.history is None or self.active:
            return
        blocked = continue_block_reason(self.history)
        if blocked:
            self.status.set(blocked)
            return
        feedback = self.feedback_input.get("1.0", "end-1c").strip()
        if not feedback:
            self.status.set("Enter your feedback before continuing this task.")
            return
        if len(feedback) > 12000:
            self.status.set("Keep review feedback within 12,000 characters.")
            return
        self.start_worker("Continuing the selected task with your feedback…", self.run_feedback,
                          self.history.task["task_id"], self.history.attempts[-1]["number"], feedback,
                          self.feedback_images.get(self.feedback_task, ()))

    def run_feedback(self, task_id, number, feedback, images):
        def started(saved_id):
            self.events.put(("feedback_saved", saved_id))
            self.started(saved_id)
        result = continue_task(self.app_root, task_id, feedback, expected_attempt=number, images=images,
                               runner=self.objective_runner, on_started=started, savi_writer=self.savi_writer,
                               notify=self.stage_update)
        if self.inline_reply:
            return self.inline_reply
        latest = get_task(self.app_root, task_id).attempts[-1]
        if latest["outcome"] == "handoff_recommended":
            self.events.put(("savi_brief", latest))
        return result

    def browse(self):
        folder = filedialog.askdirectory(parent=self.root, title="Select a Git repository", mustexist=True)
        if folder:
            self.project.set(folder)

    def submit_retry(self):
        if self.history is None or self.active:
            return
        blocked = replay_block_reason(self.history)
        if blocked:
            self.status.set(blocked)
            return
        if self.active:
            return
        task_id = self.history.task["task_id"]
        override = self.retry_override.get() or None
        self.start_worker("Re-attempting the saved request…", self.run_saved_task, task_id, override)

    def pause_after_step(self):
        self.pause_production.set()
        self.pause_button.configure(state="disabled", text="Pausing after this step")

    def start_worker(self, status, operation, *args, spawn_scope=None):
        self.active = True
        self.feedback_worker_task = args[0] if operation in (self.run_feedback, self.run_handoff) else None
        self.objective_target = ((self.project.get(), self.spawn_context, args[1])
                                 if operation == self.run_objective else None)
        self.spawn_worker_scope = spawn_scope
        self.follow_worker = operation == self.run_objective
        self.pause_production.clear()
        self.pause_button.configure(state="normal", text="Pause after this step")
        self.inline_reply = None
        self.running_task = None
        self.overview_history = None
        self.copy_brief.pack_forget()
        self.copy_references.pack_forget()
        self.set_form_state("disabled")
        if self.spawn_worker_visible():
            self.workflow.set(status)
            self.route.set("Waiting for the next stage.")
            if spawn_scope is not None and self.current_page == self.spawn_page:
                self.set_spawn_result(status)
            else:
                self.status.set(status)
        Thread(target=self.run_in_worker, args=(operation, *args)).start()

    def submit_objective(self):
        if self.active:
            return
        request = self.objective_input.get("1.0", "end-1c")
        try:
            join = self.spawn_paste if request == "Spawn invite ready" else parse_join(request)
        except SpawnError as error:
            self.clear_spawn_input()
            self.workflow.set(str(error))
            return
        self.spawn_paste = None
        if join is not None:
            self.clear_spawn_input()
            self.workflow.set("Checking Spawn connections…")
            self.start_worker("Checking Spawn connections…", self.run_spawn, join)
            return
        if self.spawn_context and request.strip().lower() == "help me build":
            self.spawn_build = True
            self.objective_input.delete("1.0", "end")
            self.workflow.set("Describe what you want to change in your linked Spawn world.")
            return
        if self.spawn_context and request.strip().lower() == "join a game":
            self.workflow.set("Which game or room should a separate game-session task use?")
            return
        project = self.project.get()
        images = self.images
        references = self.references
        self.references = ()
        self.clear_images()
        self.workflow.set("Choosing the initial route…")
        use_spawn = self.spawn_build or "spawn" in request.lower()
        context = self.spawn_context if use_spawn or not project else None
        if use_spawn and (WORLD.search(request) or context):
            project = None
        self.start_worker("Starting objective…", self.run_objective, project, request, images, context, references,
                          self.pending_objective)

    def attach_images(self):
        if self.active:
            return
        if images := self.select_images():
            self.images = tuple(dict.fromkeys((*self.images, *images)))
            self.update_attachment_status()

    def select_images(self):
        paths = filedialog.askopenfilenames(parent=self.root, title="Select image references",
                                            filetypes=[("Images", "*.png *.jpg *.jpeg *.webp")])
        if not paths:
            return
        images = tuple(Path(path).resolve() for path in paths)
        if any(not path.is_file() or path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp")
               for path in images):
            self.status.set("Select PNG, JPEG, or WebP image files.")
            return
        return images

    def attach_references(self):
        if self.active:
            return
        paths = filedialog.askopenfilenames(
            parent=self.root, title="Add reference files from an AI chat",
            filetypes=[("Reference documents", " ".join("*" + extension for extension in (*TEXT_FORMATS, ".docx"))),
                       ("All files", "*.*")],
        )
        if not paths:
            return
        try:
            references = read_references(paths)
            merged = {item.name: item for item in (*self.references, *references)}
            if len(merged) > 6 or sum(len(item.text) for item in merged.values()) > 24_000:
                raise ValueError("Attach up to six files with at most 24,000 characters in total.")
        except ValueError as error:
            self.status.set(str(error))
            return
        self.references = tuple(merged.values())
        self.update_attachment_status()

    def update_attachment_status(self):
        names = [path.name for path in self.images] + [reference.name for reference in self.references]
        self.image_status.set(", ".join(names) or "No references attached")

    def clear_attachments(self):
        if self.active:
            return
        self.references = ()
        self.clear_images()

    def clear_images(self):
        self.images = ()
        self.update_attachment_status()

    def show_lock_ins(self):
        creator = self.spawn_context[1:].split("/", 1)[0] if self.spawn_context else None
        balance = lock_in_balance(self.app_root, creator) if creator else None
        label = (f"@{balance.account} reported {balance.remaining} · {balance.source} · {balance.checked_at[:10]} UTC"
                 if balance else f"@{creator} · Unknown · No creator report" if creator else "Lock-ins: Unknown · Select a world")
        self.lock_in_status.set(label)

    def update_lock_ins(self, creator=None):
        creator = creator or (self.spawn_context[1:].split("/", 1)[0] if self.spawn_context else None)
        balance = lock_in_balance(self.app_root, creator)
        account = creator or simpledialog.askstring("Spawn Lock-ins", "Creator account shown in Spawn",
                                                     initialvalue=f"@{balance.account}" if balance else "", parent=self.root)
        if account is None:
            return
        remaining = simpledialog.askinteger("Spawn Lock-ins", f"Remaining count shown in Spawn for @{account.lstrip('@')}",
                                            initialvalue=balance.remaining if balance else None,
                                            minvalue=0, parent=self.root)
        if remaining is not None:
            try:
                save_lock_in_balance(self.app_root, account, remaining)
                self.show_lock_ins()
                if self.current_page == self.spawn_page:
                    self.spawn_page.refresh()
            except (ValueError, OSError, sqlite3.Error) as error:
                self.status.set(str(error))

    def copy_to_clipboard(self, value, message):
        if value is not None:
            if self.image_copy_active:
                self.status.set("Wait for the image copy to finish before copying text.")
                return False
            self.root.clipboard_clear()
            self.root.clipboard_append(value)
        self.status.set(message)
        return True

    def set_spawn_result(self, message):
        self.spawn_footer = self.spawn_page.scope, message
        self.status.set(message)

    def clear_spawn_result(self, scope):
        if self.spawn_footer and self.spawn_footer[0] != scope:
            if self.status.get() == self.spawn_footer[1]:
                self.status.set("Ready")
            self.spawn_footer = None

    def copy_spawn_prompt(self, value, message):
        copied = self.copy_to_clipboard(value, message)
        self.spawn_footer = self.spawn_page.scope, self.status.get()
        return copied

    def copy_savi_brief(self):
        if self.savi_brief:
            prompts = self.savi_brief.split(PROMPT_SEPARATOR)
            index = self.savi_prompt_index
            history = get_task(self.app_root, self.savi_origin["task_id"])
            h = available_handoff(history) if history else None
            if history and history.plan and (not h or h.attempt != self.savi_origin["number"]):
                self.status.set("This brief is no longer active. Open Spawn & Savi for the current handoff.")
                return
            if not self.copy_to_clipboard(transfer_text(self.app_root, prompts[index], self.savi_brief_world,
                                                        self.savi_brief_feedback, h, index, len(prompts)),
                                          f"Savi prompt {index + 1} of {len(prompts)} copied."):
                return
            self.savi_prompt_index = (index + 1) % len(prompts)
            if len(prompts) > 1:
                self.copy_brief.configure(text=f"Copy Savi prompt {self.savi_prompt_index + 1} of {len(prompts)}")

    def copy_reference_image(self):
        if len(self.savi_images) > 1:
            origin = self.savi_origin
            self.show_page(self.spawn_page)
            if origin:
                history = get_task(self.app_root, origin["task_id"])
                if history:
                    self.spawn_page.show_handoff(origin, history.task["prompt"])
        elif self.savi_images:
            path = Path(self.savi_images[0])
            self.copy_image_in_background(path, f"Copied {path.name} as an image.")

    def copy_spawn_image(self, path, success_message):
        self.copy_image_in_background(path, success_message, scope=self.spawn_page.scope)

    def copy_image_in_background(self, path, success_message, *, scope=None):
        if self.image_copy_active:
            return
        self.image_copy_active = True
        self.spawn_page.set_copying_image(True)
        if scope is not None:
            self.set_spawn_result(f"Copying {path.name}…")
        else:
            self.status.set(f"Copying {path.name}…")

        def copy_reference():
            copied = path.is_file() and copy_image(path)
            message = success_message if copied else f"Could not copy {path.name}."
            self.events.put(("image_copied", (scope, message)))

        Thread(target=copy_reference, daemon=True).start()

    def clear_spawn_input(self):
        self.spawn_paste = None
        self.objective_input.delete("1.0", "end")

    def paste_objective(self, _event):
        try:
            pasted = self.root.clipboard_get()
        except tk.TclError:
            return None
        try:
            join = parse_join(pasted)
        except SpawnError as error:
            self.clear_spawn_input()
            self.workflow.set(str(error))
            return "break"
        if join is None:
            return None
        self.clear_spawn_input()
        self.spawn_paste = join
        self.objective_input.insert("1.0", "Spawn invite ready")
        self.workflow.set(f"Spawn onboarding for {join.world}. Submit to link an eligible provider.")
        return "break"

    def run_spawn(self, join):
        try:
            message = enroll(join, notify=lambda update: self.events.put(("stage", update)))
        except SpawnError as error:
            message = str(error)
        except (OSError, sqlite3.Error):
            message = "Could not access local Spawn enrollment storage. Check it before trying again."
        self.events.put(("spawn_finished", message))

    def select_spawn_world(self, world):
        if not WORLD.fullmatch(world):
            return
        try:
            active_world(self.app_root, world)
        except (OSError, sqlite3.Error) as error:
            self.status.set(f"Could not save the active world. {error}")
            return
        if self.spawn_context != world:
            self.pending_objective = None
            if self.savi_brief_world and self.savi_brief_world != world:
                self.savi_brief = ""
                self.savi_origin = None
                self.savi_images = ()
                self.copy_brief.pack_forget()
                self.copy_references.pack_forget()
        self.spawn_context = world
        self.spawn_page.world.set(world)
        self.spawn_status.set(f"Active Spawn world: {world}")
        self.show_lock_ins()
        self.spawn_build = True
        self.project.set("")
        self.show_target()

    def stage_update(self, message):
        if isinstance(message, Information):
            self.inline_reply = message
        else:
            self.events.put(("stage", message))

    def run_objective(self, project, request, images=(), context=None, references=(), pending=None):
        def started(task_id):
            self.events.put(("new_objective", images))
            self.started(task_id)

        task_id = converse(self.app_root, project, request, self.objective_runner,
                            notify=self.stage_update,
                            task_id=pending, connection_context=context, images=images,
                            on_started=started, savi_writer=self.savi_writer, references=references)
        if self.inline_reply:
            return self.inline_reply
        history = get_task(self.app_root, task_id)
        latest = history.attempts[-1]
        if latest["outcome"] == "handoff_recommended":
            self.events.put(("savi_brief", latest))
        pending = task_id if latest["outcome"] == "needs_clarification" else ""
        self.events.put(("clarification", pending))
        return task_id

    def started(self, task_id: str):
        self.events.put(("running", task_id))

    def run_saved_task(self, task_id, override):
        result = replay_task(
            self.app_root, task_id, edit_runner=self.runner, objective_runner=self.objective_runner,
            savi_writer=self.savi_writer, override=override, on_started=self.started,
            notify=lambda message: self.events.put(("stage", message)),
        )
        latest = get_task(self.app_root, task_id).attempts[-1]
        if latest["outcome"] == "handoff_recommended":
            self.events.put(("savi_brief", latest))
        return result

    def run_in_worker(self, operation, *args):
        pause_requested.set(self.pause_production)
        try:
            task_id = operation(*args)
        except (ValueError, OSError, sqlite3.Error) as error:
            self.events.put(("error", str(error)))
        except Exception:
            self.events.put(("error", "An unexpected error stopped the run. Check the saved task history."))
        else:
            if isinstance(task_id, Information):
                self.events.put(("information", task_id))
            elif task_id is not None:
                self.events.put(("finished", task_id))

    def set_form_state(self, state: str):
        self.objective_button.configure(state=state)
        self.spawn_page.set_busy(state == "disabled")
        self.update_retry_controls()

    def poll_events(self):
        try:
            while True:
                event, value = self.events.get_nowait()
                if event == "probe_done":
                    self.probing = False
                    if self.active or not value:
                        continue
                    if value.ready:
                        self.start_worker(value.message, self.check_stable_dev, value, spawn_scope=value)
                    else:
                        self.refresh_history(keep_selection=True)
                        if self.current_page == self.spawn_page:
                            self.spawn_page.refresh(keep_brief=True)
                elif event == "probe_error":
                    self.next_probe = time.monotonic() + 90
                    if not self.active:
                        self.status.set(value)
                elif event == "catalog":
                    self.usage_tab.catalog.set(value)
                    self.usage_tab.update_discovery("codex", cached_models())
                    self.settings_page.refresh_choices()
                elif event == "stage":
                    if self.spawn_worker_visible():
                        self.workflow.set(value)
                    if self.active:
                        self.refresh_history(keep_selection=True)
                elif event == "feedback_saved":
                    if self.pending_objective == value:
                        self.pending_objective = None
                    self.feedback_drafts.pop(value, None)
                    self.feedback_images.pop(value, None)
                    if self.feedback_task == value:
                        self.update_feedback_images()
                        self.feedback_input.configure(state="normal")
                        self.feedback_input.delete("1.0", "end")
                        self.feedback_input.configure(state="disabled" if self.active else "normal")
                elif event == "new_objective":
                    self.savi_brief = ""
                    self.savi_images = value
                    self.savi_prompt_index = 0
                    self.copy_brief.pack_forget()
                    self.copy_references.pack_forget()
                elif event == "savi_brief":
                    if self.objective_target and self.objective_target[:2] != (self.project.get(), self.spawn_context):
                        continue
                    self.savi_origin = value
                    self.savi_brief = value["final_answer"]
                    self.savi_brief_world = value["savi_world"]
                    self.savi_brief_feedback = value["user_feedback"]
                    self.savi_images = handoff_image_paths(value)
                    self.savi_prompt_index = 0
                    count = len(self.savi_brief.split(PROMPT_SEPARATOR))
                    self.copy_brief.configure(text=f"Copy Savi prompt 1 of {count}" if count > 1 else "Copy Savi brief")
                    self.copy_brief.pack(anchor="w", pady=(4, 0))
                    if self.savi_images:
                        self.copy_references.configure(text="View reference images" if len(self.savi_images) > 1
                                                       else "Copy reference image")
                        self.copy_references.pack(anchor="w", pady=(4, 0))
                    else:
                        self.copy_references.pack_forget()
                elif event == "image_copied":
                    self.image_copy_active = False
                    self.spawn_page.set_copying_image(False)
                    scope, message = value
                    if scope is not None and self.current_page == self.spawn_page and scope == self.spawn_page.scope:
                        self.set_spawn_result(message)
                    elif scope is None or self.current_page != self.spawn_page:
                        self.status.set(message)
                elif event == "brief_revised":
                    if self.current_page == self.spawn_page and self.spawn_worker_visible():
                        task, previous = value
                        history = get_task(self.app_root, task)
                        latest = history.attempts[-1]
                        if latest["number"] > previous:
                            self.spawn_page.refresh(keep_brief=True)
                            self.spawn_page.show_handoff(latest, history.task["prompt"])
                elif event == "spawn_finished":
                    self.active = False
                    self.running_task = None
                    if " · verified · permission:" in value:
                        worlds = set(WORLD.findall(value.split("\nNext objective:", 1)[0]))
                        if not self.spawn_context and len(worlds) == 1:
                            self.select_spawn_world(next(iter(worlds)))
                    self.set_form_state("normal")
                    self.route.set("Spawn onboarding complete.")
                    self.workflow.set(value)
                    self.status.set("Ready for an objective.")
                    if self.current_page == self.spawn_page:
                        self.spawn_page.refresh()
                elif event == "clarification":
                    if self.objective_target and self.objective_target != (
                            self.project.get(), self.spawn_context, self.objective_input.get("1.0", "end-1c")):
                        continue
                    self.pending_objective = value or None
                    if value:
                        self.objective_input.delete("1.0", "end")
                elif event == "running":
                    self.running_task = value
                    self.refresh_after_worker(value, announce=self.spawn_worker_visible(),
                                              keep_spawn_brief=self.spawn_worker_scope is not None)
                    plan = get_task(self.app_root, value).plan
                    if plan and plan.mission and not plan.mission.done:
                        self.pause_button.grid(row=0, column=2, sticky="e", padx=8)
                else:
                    visible = self.spawn_worker_visible()
                    scoped = self.spawn_worker_scope is not None
                    self.spawn_worker_scope = None
                    self.active = False
                    self.running_task = None
                    self.pause_button.grid_remove()
                    self.set_form_state("normal")
                    if event == "information":
                        self.refresh_history(keep_selection=True)
                        if self.current_page == self.spawn_page:
                            self.spawn_page.refresh(keep_brief=scoped)
                        if visible:
                            self.workflow.set(value)
                            if scoped and self.current_page == self.spawn_page:
                                self.set_spawn_result(value)
                            else:
                                self.status.set(value)
                        if (self.current_page == self.history_page and self.feedback_worker_task
                                and self.feedback_worker_task == self.feedback_task):
                            self.feedback_info.set(value)
                    elif event == "error":
                        self.refresh_history(keep_selection=True)
                        if self.current_page == self.spawn_page:
                            self.spawn_page.refresh(keep_brief=scoped)
                        if visible:
                            self.route.set("Execution stopped. See the message below.")
                            if scoped and self.current_page == self.spawn_page:
                                self.set_spawn_result(value)
                            else:
                                self.status.set(value)
                            self.workflow.set(value)
                    else:
                        self.refresh_after_worker(value, announce=visible, keep_spawn_brief=scoped)
                        if event == "finished" and (not scoped or visible):
                            self.notify_finished(value)
        except Empty:
            pass
        if not self.active and not self.probing and time.monotonic() >= self.next_probe:
            self.probing = True
            self.next_probe = time.monotonic() + 10
            Thread(target=self.probe_handoffs, daemon=True).start()
        self.poll_job = self.root.after(70, self.poll_events)

    def notify_finished(self, task_id):
        history = get_task(self.app_root, task_id)
        if not history:
            return
        attempt = history.attempts[-1]
        phase = history.plan.current if history.plan else None
        if attempt["outcome"] in ("stage_complete", "preparation_complete", "running") or (
                phase and phase.status in ("ready", "running")):
            return
        if history.plan and any(e.kind == "question" and e.attempt == attempt["number"]
                                for p in history.plan.phases for e in p.evidence):
            return
        signed = bool(history.plan and history.plan.signed_off)
        milestone = (task_id, attempt["number"], signed)
        if getattr(self, "last_milestone", None) == milestone:
            return
        self.last_milestone = milestone
        previous = getattr(self, "finish_notification", None)
        if previous is not None and previous.winfo_exists():
            previous.destroy()
        notification = tk.Toplevel(self.root)
        self.finish_notification = notification
        notification.title("Astral")
        notification.attributes("-topmost", True)
        content = ttk.Frame(notification, padding=14)
        content.pack(fill="both", expand=True)
        title = {"handoff_recommended": "Savi handoff ready to copy",
                 "needs_review": "Task ready for review",
                 "needs_clarification": "Task needs your input",
                 "blocked": "Task blocked",
                 "brief_failed": "Savi brief generation failed",
                 "dev_push_failed": "Dev deployment failed"}.get(attempt["outcome"], "Task finished")
        if signed:
            title = "Task complete"
        elif attempt["outcome"] == "milestone_checked" and phase and phase.worker == "creator":
            title = "Production ready for final review"
        elif "Read-only review requested" in (attempt["diagnostic"] or ""):
            title = "Read-only review complete"
        ttk.Label(content, text=title, style="Heading.TLabel").pack(anchor="w")
        message = "Creator checks recorded. Plan complete." if signed else task_result(attempt)
        ttk.Label(content, text=message, wraplength=440, justify="left").pack(anchor="w", pady=(6, 10))

        def open_result():
            notification.destroy()
            self.root.deiconify()
            self.root.lift()
            self.open_saved_attempt(task_id, attempt["number"])

        ttk.Button(content, text="Open attempt", command=open_result).pack(side="left")
        if attempt["outcome"] == "handoff_recommended" and attempt["savi_world"] == self.spawn_context:
            def open_handoff():
                notification.destroy()
                self.root.deiconify()
                self.root.lift()
                self.show_page(self.spawn_page)
                self.spawn_page.show_handoff(attempt, history.task["prompt"])

            ttk.Button(content, text="Open Spawn & Savi", command=open_handoff).pack(side="left", padx=6)
        ttk.Button(content, text="Dismiss", command=notification.destroy).pack(side="right")
        self.root.bell()

    def refresh_after_worker(self, task_id, *, announce=True, keep_spawn_brief=False):
        if self.current_page == self.memory_page:
            self.memory_page.refresh()
        if self.current_page == self.spawn_page:
            self.spawn_page.refresh(keep_brief=keep_spawn_brief)
        if self.current_page == self.usage_tab:
            self.usage_tab.refresh_quota()
        self.refresh_history(task_id, announce=announce,
                             keep_selection=not self.follow_worker or self.current_page == self.history_page)

    def refresh_overview(self, rows, focus):
        self.recent_tasks.delete(*self.recent_tasks.get_children())
        self.recent_attempts.clear()
        for task in rows[:6]:
            task_id = task["task_id"]
            self.recent_attempts[task_id] = task["number"]
            request = " ".join(task["prompt"].split()) or "(empty request)"
            state = task["plan_state"] or task["outcome"]
            result = " ".join(task_result(task).split())
            self.recent_tasks.insert("", "end", iid=task_id, tags=(state,),
                                     values=(request, task["outcome"], result, state_label(state)))
        self.recent_status.set("Select a task to open its latest attempt." if rows else "No saved tasks yet.")
        self.overview_history = focus
        if not focus:
            self.route.set("No saved workflow." if not self.active else "Waiting for a saved attempt.")
            return
        latest = focus.attempts[-1]
        reason = latest["model_reason"]
        stage = latest["objective_stage"] or "Unknown"
        local = not latest["model_provider"] and stage in ("Savi handoff", "Savi verification", "Trail spacing", "Spawn dev")
        provider = latest["model_provider"]
        if not provider and not local:
            if reason and reason.endswith("Supervisor: Claude Code."):
                provider = "Claude Code"
            elif latest["requested_model"] or reason:
                provider = "Codex"
        model = requested_model_label(latest)
        if model == "CLI default":
            model = "Codex CLI default"
        self.route.set(
            "Recorded attempt\n"
            f"Stage: {stage} · {latest['outcome']}\n"
            f"Provider: {provider or ('Local' if local else 'Unknown')}\n"
            f"Selected model: {model if model != 'unknown' else 'Unknown'}\n"
            f"Reported model: {latest['actual_model'] or 'Unknown'}\n"
            f"Route reason: {reason or 'Unknown'}"
        )

    def refresh_history(self, task_id: str | None = None, *, announce: bool = False, keep_selection: bool = False):
        if self.current_page == self.usage_tab:
            self.usage_tab.refresh()
        selected = self.tasks.selection()
        announced_task = task_id
        if keep_selection and selected:
            task_id = selected[0]
        task_id = task_id or (selected[0] if selected else None)
        rows, focus, history, announced = [], None, None, None
        try:
            db = connect(self.app_root)
            if db is not None:
                with closing(db):
                    db.execute("BEGIN")
                    rows = read_task_rows(db)
                    if rows:
                        by_id = {row["task_id"]: row for row in rows}
                        if task_id not in by_id:
                            task_id = rows[0]["task_id"]
                        running = next((row["task_id"] for row in rows if row["outcome"] == "running"), None)
                        focus_id = self.running_task or running or (announced_task if announce else None)
                        focus_id = focus_id if focus_id in by_id else rows[0]["task_id"]
                        history = read_history(db, task_id)
                        if not self.active or self.running_task or running or (announce and announced_task):
                            focus = history if task_id == focus_id else read_history(db, focus_id)
                        if announce and announced_task in by_id:
                            announced = focus if focus_id == announced_task else read_history(db, announced_task)
        except (OSError, sqlite3.Error) as error:
            self.status.set(f"Could not load task history. {error}")
            return
        self.refresh_overview(rows, focus)
        counts = Counter(row["plan_state"] or row["outcome"] for row in rows)
        self.task_counts["Saved tasks"].set(str(len(rows)))
        self.task_counts["Running"].set(str(counts["running"]))
        self.task_counts["Waiting / blocked"].set(str(sum(counts[state] for state in (
            "awaiting_savi", "awaiting_creator_input", "blocked", "paused", "needs_review",
            "needs_clarification", "dev_push_failed", "handoff_recommended",
        ))))
        self.task_counts["Completed"].set(str(counts["completed"] + counts["success"] + counts["answered"]))
        self.queue_note.configure(text="" if rows else "No saved tasks yet.")
        self.tasks.delete(*self.tasks.get_children())
        for task in rows:
            request = " ".join(task["prompt"].split()) or "(empty request)"
            project = Path(task["workspace"])
            updated = task["updated_at"][:19].replace("T", " ")
            state = task["plan_state"] or task["outcome"]
            self.tasks.insert(
                "", "end", iid=task["task_id"], tags=(state,), text=request,
                values=(request, project.name or str(project), task["outcome"], updated, requested_model_label(task)),
            )
        if not rows:
            self.history = None
            self.attempts.delete(*self.attempts.get_children())
            self.show_latest_result()
            self.update_retry_controls()
            set_text(self.summary, "No saved tasks yet.")
            set_text(self.answer, "")
            set_text(self.worker_output, "")
            set_text(self.diff, "")
            self.show_image_links(None)
            return
        self.tasks.selection_set(task_id)
        self.tasks.see(task_id)
        self.load_task(task_id, history)
        if announced:
            latest = announced.attempts[-1]
            message = task_result(latest)
            if announced.plan and announced.plan.signed_off:
                message = "Creator checks recorded. Plan complete."
            self.status.set(f"Task · {latest['outcome']} — {message}")
            self.workflow.set(message)

    def open_saved_attempt(self, task_id: str, number: int):
        self.follow_worker = False
        self.show_page(self.history_page)
        self.refresh_history(task_id)
        if (self.history is not None and self.history.task["task_id"] == task_id
                and self.attempts.exists(str(number))):
            self.pinned_attempts[task_id] = str(number)
            self.displayed_attempt = str(number)
            self.attempts.selection_set(str(number))
            self.attempts.see(str(number))
            self.result_tabs.select(0)
            self.show_attempt()
            return
        self.status.set("The selected attempt is no longer available.")

    def task_selected(self, _event):
        selected = self.tasks.selection()
        if selected and (self.history is None or self.history.task["task_id"] != selected[0]):
            self.load_task(selected[0])

    def reveal_selected_attempt(self, _event=None):
        selected = self.attempts.selection()
        if selected:
            self.attempts.see(selected[0])

    def attempt_selected(self, _event=None):
        selected = self.attempts.selection()
        if self.history and selected and selected[0] != self.displayed_attempt:
            self.displayed_attempt = selected[0]
            self.pinned_attempts[self.history.task["task_id"]] = selected[0]
            self.show_attempt()

    def load_task(self, task_id: str, history=None):
        previous_id = self.history.task["task_id"] if self.history is not None else None
        previous_number = self.pinned_attempts.get(task_id)
        try:
            self.history = history if history is not None else get_task(self.app_root, task_id)
        except (OSError, sqlite3.Error) as error:
            self.status.set(f"Could not load the saved task. {error}")
            return
        if self.history is None:
            self.update_retry_controls()
            return
        if previous_id != task_id:
            self.retry_override.set("")
            self.result_tabs.select(self.outcome_tab)
        self.attempts.delete(*self.attempts.get_children())
        for attempt in self.history.attempts:
            number = attempt["number"]
            stage = attempt["objective_stage"]
            started = attempt["started_at"][:19].replace("T", " ")
            self.attempts.insert("", "end", iid=str(number), values=(
                f"{number} · {stage}" if stage else f"Attempt {number}", attempt["outcome"], started,
            ))
        number = previous_number if previous_number and self.attempts.exists(previous_number) else str(
            self.history.attempts[-1]["number"]
        )
        self.displayed_attempt = number
        self.attempts.selection_set(number)
        self.attempts.see(number)
        self.show_latest_result()
        self.show_attempt()
        self.update_retry_controls()

    def show_latest_result(self):
        self.dev_url = None
        self.dev_button.pack_forget()
        if self.history is None:
            self.plan_state.configure(text="No saved workflow", foreground=MUTED)
            self.plan_next.set("")
            self.phase_progress.pack_forget()
            set_text(self.plan_text, "Submit an objective in Overview to create a task.")
            set_text(self.outcome_text, "No saved task selected.")
            set_text(self.evidence_text, "No recorded activity.")
            self.rendered_plan = None
            self.rendered_activity = None
            self.rendered_task = None
            self.latest_result.set("Select a saved task.")
            return
        task = self.history.task
        attempts = self.history.attempts
        latest = attempts[-1]
        status = "Ready to copy" if latest["outcome"] == "handoff_recommended" else latest["outcome"]
        signed = bool(self.history.plan and self.history.plan.signed_off)
        phase = self.history.plan.current if self.history.plan else None
        monitoring = phase and phase.handoff and phase.handoff.started is not None
        lines = (["Creator checks recorded. Plan complete."] if signed else
                 [f"Savi handoff {phase.handoff.attempt} · {phase.handoff.world or 'Local project'}"]
                 if monitoring else [task_result(latest), f"{status} · Attempt {latest['number']}"])
        if latest["work_route"]:
            lines.append("Work route: " + work_route_label(latest["work_route"]).split(" · ", 1)[0])
        if self.history.plan:
            owner, action = self.history.plan.next_action
            lines.append(f"Plan v{self.history.plan.version} · " + (f"{owner.title()} · " if owner else "") + action[:160])
            if self.history.plan.mission:
                lines.append(self.history.plan.mission.focus + " · See Final answer for progress and outstanding checks.")
        if latest["objective_stage"] == "Savi handoff":
            lines.append("Savi build: Not verified · handoff preparation is not completed construction.")
        elif self.history.plan and self.history.plan.playtest_revision and any(
                p.kind == "build" and p.status == "completed" for p in self.history.plan.phases):
            lines.append("Construction checked · Player Mode revision " + self.history.plan.playtest_revision[:12])
        if (latest["outcome"] in ("needs_review", "needs_clarification", "blocked")
                and (not self.history.plan or self.history.plan.current) and continue_block_reason(self.history) is None):
            lines.append("Awaiting your input · Open the Your feedback tab below, then Continue task.")
        deployment = confirmed_dev(self.history)
        plan = self.history.plan
        spawn_edit = (
            deployment or (plan and plan.world) or is_spawn_workspace(self.app_root, Path(task["workspace"]))
            or any(attempt["objective_stage"] in ("Trail spacing", "Spawn dev") for attempt in attempts)
        )
        checked = next((attempt for attempt in reversed(attempts)
                        if attempt["verification"] and attempt["verification"] != "not run"), None)
        local = ""
        if checked:
            local, _, _ = checked["verification"].partition("; playtest pending")
            local = f"{local} (attempt {checked['number']})"
        if spawn_edit:
            lines.append("Local verification: " + (local or "No result recorded"))
        elif local:
            lines.append("Verification: " + local)
        verification = [("Local verification", local or "No result recorded.")]
        if spawn_edit:
            dev = "No confirmation recorded"
            if deployment:
                number, commit, self.dev_url = deployment
                dev = f"Confirmed at {commit} (attempt {number})"
            if (phase and phase.kind == "deploy" and phase.status == "blocked") or latest["outcome"] == "dev_push_failed":
                if deployment:
                    dev += " · Latest deployment is blocked or unconfirmed"
                else:
                    dev = "Deployment failed or could not be confirmed"
            verification.append(("Spawn dev", dev))
            lines.append("Spawn dev: " + dev)

        pending = next((attempt for attempt in reversed(attempts) if playtest_pending(attempt)), None)
        playtests = [item for item in plan.phases if item.kind == "playtest" and item.status != "superseded"] if plan else []
        if playtests and all(item.status == "completed" for item in playtests):
            player = "Creator sign-off recorded"
        elif playtests:
            player = ("Waiting for confirmed Spawn dev deployment" if plan.world and not plan.playtest_revision
                      else "Playtest pending")
            checks = [check for item in playtests if item.status != "completed" for check in item.checks]
            if checks:
                player += "\n" + "\n".join(f"• {check}" for check in checks)
        elif not plan and pending and spawn_edit:
            player = ("Playtest pending in Spawn dev" if dev_confirmed(pending) else
                      "Waiting for confirmed Spawn dev deployment") + f" (attempt {pending['number']})"
        else:
            player = ""
        if player:
            lines.append("Player Mode: " + player)
            verification.append(("Player Mode", player))
        self.latest_result.set("\n".join(lines))
        if self.dev_url:
            self.dev_button.pack(side="right", padx=(5, 0))

        state = workflow_state(plan, latest)
        if plan:
            completed, remaining = progress(plan)
            self.plan_state.configure(text=f"{state_label(state)} · {completed} complete / {remaining} remaining")
            self.phase_progress.configure(value=completed, maximum=max(1, completed + remaining))
            self.phase_progress.pack(fill="x", pady=(1, 4), before=self.plan_text.master)
        else:
            self.plan_state.configure(text=state_label(state) + " · No saved plan")
            self.phase_progress.pack_forget()
        self.plan_state.configure(foreground=STATE_COLORS.get(state, MUTED))
        owner, action = next_step(self.history)
        prefix = "Your next action" if owner == "creator" else "Next · " + worker_label(owner) if owner else ""
        self.plan_next.set(f"{prefix} · {action}" if prefix else action)

        objective = plan.effective_objective if plan else task["prompt"]
        useful = lines[0]
        if monitoring:
            useful = phase.handoff.message or useful
        elif plan and phase:
            # The saved plan owns the next action. Keep generic attempt advice
            # out of the result when subsequent phases supply better evidence.
            useful = useful.partition("\nNext:")[0].partition("\nChecked:")[0]
        sections = phase_sections(plan)
        activity = activity_sections(self.history)
        result_sections = [("Useful result", useful), *verification, ("Objective", objective),
                           ("Next action", action)]
        same_task = task["task_id"] == getattr(self, "rendered_task", None)
        if not same_task or sections != getattr(self, "rendered_plan", None):
            show_answer(self.plan_text, sections, preserve_scroll=same_task, compact=True)
        if not same_task or result_sections != getattr(self, "rendered_result", None):
            show_answer(self.outcome_text, result_sections, preserve_scroll=same_task, compact=True)
        if not same_task or activity != getattr(self, "rendered_activity", None):
            show_answer(self.evidence_text, activity, preserve_scroll=same_task, compact=True)
        self.rendered_plan = sections
        self.rendered_result = result_sections
        self.rendered_activity = activity
        self.rendered_task = task["task_id"]

    def open_dev(self):
        if self.dev_url:
            webbrowser.open(self.dev_url)

    def update_retry_controls(self):
        self.update_feedback_controls()
        self.retry_button.configure(state="disabled")
        if self.history is None:
            self.retry_bar.grid_remove()
            return
        latest = self.history.attempts[-1]
        reason = replay_block_reason(self.history)
        self.retry_bar.grid()
        if reason:
            self.retry_info.set(reason)
            self.retry_note.grid_remove()
            for control in (self.retry_label, self.retry_entry, self.retry_button):
                control.grid_remove()
        else:
            model = retry_model(None, latest["requested_model"], latest["number"])
            editable_model = self.history.task["expect_file"] is not None or latest["objective_stage"] == "Savi handoff"
            self.retry_note.grid()
            self.retry_info.set(f"Retry model: {model.label} from attempt {latest['number']}" if editable_model else
                                "Re-attempt the saved request and context.")
            for control in (self.retry_label, self.retry_entry, self.retry_button):
                control.grid()
            if not editable_model:
                self.retry_label.grid_remove()
                self.retry_entry.grid_remove()
            state = "disabled" if self.active else "normal"
            self.retry_entry.configure(state=state)
            self.retry_button.configure(state=state)
        self.layout_attempt_pane()

    def expand_answer(self):
        selected = self.attempts.selection()
        if not self.history or not selected:
            self.status.set("Select an attempt to read its answer.")
            return
        dialog = tk.Toplevel(self.root)
        dialog.title(f"Astral · Final answer · Attempt {selected[0]}")
        dialog.geometry(f"{min(900, dialog.winfo_screenwidth()-80)}x{min(760, dialog.winfo_screenheight()-110)}")
        dialog.rowconfigure(0, weight=1)
        dialog.columnconfigure(0, weight=1)
        frame, text = text_area(dialog, height=10)
        frame.grid(row=0, column=0, sticky="nsew", padx=12, pady=12)
        text.configure(font=("Segoe UI", 11), padx=18, pady=14)
        show_answer(text, self.answer_sections)
        actions = ttk.Frame(dialog)
        actions.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 12))

        def copy():
            self.root.clipboard_clear()
            self.root.clipboard_append(text.get("1.0", "end-1c"))
            button.configure(text="Copied")

        button = ttk.Button(actions, text="Copy full answer", command=copy)
        button.pack(side="left")
        ttk.Button(actions, text="Close", command=dialog.destroy).pack(side="right")
        dialog.bind("<Escape>", lambda event: dialog.destroy())
        text.focus_set()
        return dialog

    def show_attempt(self, _event=None):
        selected = self.attempts.selection()
        if self.history is None or not selected:
            return
        task = self.history.task
        attempt = next(attempt for attempt in self.history.attempts if str(attempt["number"]) == selected[0])
        is_edit = task["expect_file"] is not None
        rule = "Read-only smoke test" if task["prompt"] == PROMPT else "Unavailable"
        if attempt["objective_stage"]:
            rule = f"Objective stage: {attempt['objective_stage']}"
        if is_edit and task["expect_line"] is not None:
            rule = f"Only {task['expect_file']} may change. It must contain {task['expect_line']!r}."
        exit_code = attempt["exit_code"]
        summary = (
            f"Task ID: {task['task_id']}\nProject: {task['workspace']}\n"
            f"Request: {task['prompt']}\nRule: {rule}\n\n"
            f"Attempt {attempt['number']} · {attempt['outcome']}\n"
            f"Follow-up request: {attempt['request_text'] or task['prompt']}\n"
            f"Your feedback: {attempt['user_feedback'] or 'None recorded'}\n"
            + (f"Saved creator note: {attempt['creator_note']}\n" if attempt["creator_note"] else "") +
            f"Verification: {attempt['verification'] or ('pending' if attempt['outcome'] == 'running' else 'unavailable')}\n"
            f"Exit code: {exit_code if exit_code is not None else 'unavailable'}\n"
            f"Diagnostic: {attempt['diagnostic'] or 'unavailable'}\n\n"
            f"Work route: {work_route_label(attempt['work_route'])}\n"
            f"Provider: {attempt['model_provider'] or 'unknown'}\n"
            f"Requested model: {requested_model_label(attempt)}\n"
            f"Model selection reason: {attempt['model_reason'] or 'unknown'}\n"
            f"Actual model: {attempt['actual_model'] or 'unknown'}\n"
            f"Token usage: {attempt['token_usage'] or 'unknown'}\n\n"
            f"Started (UTC): {attempt['started_at']}\n"
            f"Finished (UTC): {attempt['finished_at'] or ('pending' if attempt['outcome'] == 'running' else 'unavailable')}"
            f"{attempt['reference_context'] or ''}"
            f"{attempt['conversation_context'] or ''}"
            f"\nImage generation: {attempt['image_details'] or 'unreported'}"
        )
        if self.history.plan:
            summary += "\n\n" + describe_plan(self.history.plan, attempt["number"])
        try:
            decisions = call_decision_text(recent_call_details(self.app_root, task["task_id"], attempt["number"]))
        except (OSError, sqlite3.Error):
            decisions = "Per-call history is unavailable."
        if decisions:
            summary += "\n\n" + decisions
        set_text(self.summary, summary)
        self.link_context_sources(summary, attempt["conversation_context"])
        answer = attempt["final_answer"]
        sections = answer_sections(attempt, self.history.plan,
                                   historical=attempt["number"] != self.history.attempts[-1]["number"])
        if sections != getattr(self, "answer_sections", None) or not self.answer.get("1.0", "end-1c"):
            self.answer_sections = sections
            show_answer(self.answer, sections)
        set_text(self.worker_output, answer if answer is not None else "Worker output unavailable.")
        diff = attempt["diff"]
        set_text(self.diff, "Git diff unavailable." if diff is None else diff or "No Git changes.")
        references = (json.dumps(handoff_image_paths(attempt))
                      if attempt["outcome"] == "handoff_recommended" else attempt["savi_references"])
        self.show_image_links(references, attempt["savi_attachments"])

    def link_context_sources(self, summary, context):
        for tag in self.summary.tag_names():
            if tag.startswith("context_source_"):
                self.summary.tag_delete(tag)
        if not context:
            return
        first_line = summary.count("\n", 0, summary.rfind(context)) + 1
        for index, match in enumerate(re.finditer(
            r"^(?:Task |Saved reference source: task )([\w-]+) · attempt (\d+)\b", context, re.M,
        )):
            task_id, number = match[1], int(match[2])
            tag = f"context_source_{index}"
            line = first_line + context.count("\n", 0, match.start())
            self.summary.tag_add(tag, f"{line}.0", f"{line}.{len(match[0])}")
            self.summary.tag_configure(tag, foreground=ACCENT, underline=True)
            self.summary.tag_bind(tag, "<Button-1>",
                                  lambda _, task=task_id, attempt=number: self.open_saved_attempt(task, attempt))

    def show_image_links(self, raw, attachments=None):
        widget = self.history_images
        for tag in widget.tag_names():
            if tag.startswith("reference_"):
                widget.tag_delete(tag)
        set_text(widget, "")
        try:
            values = json.loads(raw or "[]")
            paths = [Path(value) for value in values if isinstance(value, str) and value] if isinstance(values, list) else []
        except (ValueError, TypeError):
            paths = []
        if not paths:
            set_text(widget, "No reference images saved for this attempt.")
            return
        widget.configure(state="normal")
        widget.insert("end", "Click an image link to open its larger preview.\n\n")
        for index, path in enumerate(paths):
            tag = f"reference_{index}"
            missing = " · Missing" if not path.is_file() else ""
            purpose = image_purpose(attachments, path)
            widget.insert("end", f"{path.name}{missing}\n{image_assignment(attachments, path)}\n"
                          + (f"{purpose}\n" if purpose else "") + f"{path}\n\n", tag)
            widget.tag_configure(tag, foreground=ACCENT, underline=True)
            widget.tag_bind(tag, "<Button-1>", lambda _, selected=path: self.open_history_image(selected))
            widget.tag_bind(tag, "<Enter>", lambda _: widget.configure(cursor="hand2"))
            widget.tag_bind(tag, "<Leave>", lambda _: widget.configure(cursor=""))
        widget.configure(state="disabled")

    def open_history_image(self, path):
        try:
            if not path.is_file():
                self.status.set(f"Reference image is missing: {path.name}")
                return
            return open_image_preview(self.root, path)
        except (tk.TclError, OSError, subprocess.SubprocessError):
            self.status.set(f"Could not open reference image: {path.name}")

    def close(self):
        if self.active:
            self.status.set("A task is active. Wait for it to finish before closing Astral.")
            return
        self.root.after_cancel(self.poll_job)
        self.root.destroy()


    def check_models(self):
        def worker():
            models = available_models(refresh=True)
            label = "Available in Codex: " + ", ".join(models) if models else "Codex model catalog unavailable."
            self.events.put(("catalog", label))

        Thread(target=worker, daemon=True).start()


def launch(app_root: Path) -> None:
    try:
        root = tk.Tk()
    except tk.TclError as error:
        raise OSError(f"Could not open the Tkinter window. {error}") from error
    window = AstralWindow(root, app_root, savi_writer=run_codex)
    window.check_models()
    root.mainloop()
