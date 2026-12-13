"""Local Tkinter interface for planning edits and reviewing saved attempts."""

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
from .storage import active_world, list_tasks, requested_model_label
from .tasks import EDIT_RUNNER, PROMPT, Runner, get_task
from .usage import UsageTab
from .runner import run_codex
from .savi import PROMPT_SEPARATOR, available_prompt, handoff_image_paths, lock_in_balance, save_lock_in_balance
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
from .presentation import DEV_CONFIRMATION, answer_sections, dev_confirmed, playtest_pending, task_result
from .memory_panel import MemoryPanel
from .plan_recovery import recover_interrupted
from .plans import describe_plan
from .progression import Information
from .savi_monitor import handoff_action, probe_due, verify_probe


BACKGROUND = "#0e1424"
CHROME = "#121c2e"
PANEL = "#18243a"
INPUT = "#10192a"
TEXT = "#edf2fa"
MUTED = "#a9b9cf"
ACCENT = "#b9a9ff"
BORDER = "#36455d"
def set_text(widget: tk.Text, value: str) -> None:
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", value)
    widget.configure(state="disabled")


def show_answer(widget, sections):
    widget.configure(state="normal", spacing2=2, spacing3=2, undo=False)
    widget.delete("1.0", "end")
    widget.tag_configure("heading", foreground=ACCENT, font=("Segoe UI", 11, "bold"))
    for index, (heading, body) in enumerate(sections):
        if index:
            widget.insert("end", "\n\n")
        if heading:
            widget.insert("end", heading + "\n", "heading")
        widget.insert("end", body, ())
    widget.configure(state="disabled")
    widget.yview_moveto(0)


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
    style.configure("TEntry", padding=5, insertcolor=TEXT)
    style.configure("TButton", padding=(10, 5))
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
    style.configure("TNotebook.Tab", padding=(12, 5))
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
        ttk.Label(header, text="Supervisor running", style="Badge.TLabel").grid(row=0, column=3)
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
        self.command = ttk.Frame(content, style="App.TFrame")
        self.command.columnconfigure(0, weight=3, uniform="overview")
        self.command.columnconfigure(1, weight=2, uniform="overview")
        self.command.rowconfigure(1, weight=1)
        card = ttk.Frame(self.command, padding=14)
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
        self.spawn_label.grid(row=5, column=0, columnspan=2, sticky="w")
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
        self.image_label.grid(row=7, column=0, columnspan=2, sticky="w")
        lock_ins = ttk.Frame(card)
        lock_ins.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(3, 0))
        update_lock_ins = ttk.Button(lock_ins, text="Update Lock-ins…", command=self.update_lock_ins)
        update_lock_ins.pack(side="left")
        self.lock_in_status = tk.StringVar(root)
        lock_in_label = ttk.Label(lock_ins, textvariable=self.lock_in_status)
        lock_in_label.pack(side="left", padx=(6, 0))
        lock_ins.bind("<Configure>", lambda event: lock_in_label.configure(
            wraplength=max(1, event.width - update_lock_ins.winfo_reqwidth() - 6),
        ))
        self.show_lock_ins()
        workflow = ttk.Frame(self.command, padding=14)
        workflow.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        ttk.Label(workflow, text="Current workflow", style="Heading.TLabel").pack(anchor="w")
        self.route = tk.StringVar(root, "No saved workflow.")
        route_label = ttk.Label(workflow, textvariable=self.route, justify="left")
        route_label.pack(fill="x", pady=(7, 5))
        workflow.bind("<Configure>", lambda event: route_label.configure(wraplength=max(1, event.width - 28)))
        self.workflow = tk.StringVar(root, "Ready for an objective.")
        messages, message_text = text_area(workflow, height=4)
        messages.pack(fill="both", expand=True, pady=(4, 0))
        set_text(message_text, self.workflow.get())
        self.workflow.trace_add("write", lambda *_: set_text(message_text, self.workflow.get()))
        self.savi_brief = ""
        self.savi_brief_world = None
        self.savi_brief_feedback = None
        self.savi_prompt_index = 0
        self.copy_brief = ttk.Button(workflow, text="Copy Savi brief", command=self.copy_savi_brief)
        self.copy_references = ttk.Button(workflow, text="Copy reference image",
                                          command=self.copy_reference_image)
        card.bind("<Configure>", self.resize_command)
        self.build_recent_tasks()
        self.history_page = ttk.Frame(content, style="App.TFrame")
        self.history_page.columnconfigure(0, weight=1)
        self.history_page.rowconfigure(0, weight=1)
        self.build_history(self.history_page)
        self.usage_tab = UsageTab(content, app_root, self.open_saved_attempt, self.check_models)
        self.usage_tab.build_header_selector(orchestrator)
        self.spawn_page = SpawnPanel(content, app_root, self.open_saved_attempt, self.update_lock_ins,
                                     self.copy_to_clipboard, text_area, set_text,
                                     copy_reference=self.copy_image_in_background,
                                     selected_world=self.spawn_context, select_world=self.select_spawn_world)
        self.settings_page = SettingsPanel(content, app_root, self.usage_tab.reload_supervisor, self.check_models)
        self.memory_page = MemoryPanel(content, app_root, self.open_saved_attempt, text_area, set_text)
        self.usage_tab.bind("<<SupervisorSaved>>", lambda _: self.settings_page.discard())
        destinations = {
            self.command: ("Overview", "Command Centre"),
            self.usage_tab: ("Agents", "Agents & Usage"),
            self.spawn_page: ("Spawn & Savi", "Spawn & Savi"),
            self.history_page: ("Tasks", "Task History"),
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
        panel = ttk.Frame(self.command, padding=14)
        panel.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(14, 0))
        ttk.Label(panel, text="Recent tasks", style="Heading.TLabel").pack(anchor="w")
        self.recent_status = tk.StringVar(self.root)
        ttk.Label(panel, textvariable=self.recent_status).pack(anchor="w")
        table = ttk.Frame(panel)
        table.pack(fill="both", expand=True, pady=(6, 0))
        self.recent_tasks = ttk.Treeview(table, columns=("request", "status", "result"), show="headings",
                                         height=4, selectmode="browse")
        self.recent_tasks.heading("request", text="Request")
        self.recent_tasks.heading("status", text="Latest status")
        self.recent_tasks.heading("result", text="Latest result")
        self.recent_tasks.column("request", width=250)
        self.recent_tasks.column("status", width=160, stretch=False)
        self.recent_tasks.column("result", width=300)
        scrollbar = ttk.Scrollbar(table, orient="vertical", command=self.recent_tasks.yview)
        scrollbar.pack(side="right", fill="y")
        self.recent_tasks.configure(yscrollcommand=scrollbar.set)
        self.recent_tasks.pack(fill="both", expand=True)
        self.recent_tasks.bind("<<TreeviewSelect>>", self.open_recent_task)
        self.recent_attempts = {}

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
        elif view == self.command:
            self.refresh_history(keep_selection=True)

    def build_history(self, parent):
        parent.columnconfigure(0, weight=2, uniform="history")
        parent.columnconfigure(1, weight=3, uniform="history")
        listing = ttk.Frame(parent, padding=12)
        listing.grid(row=0, column=0, sticky="nsew", padx=(0, 7))
        listing.columnconfigure(0, weight=1)
        listing.rowconfigure(1, weight=1)
        ttk.Label(listing, text="Saved tasks", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(listing, text="Refresh", command=self.refresh_history).grid(row=0, column=1, sticky="e")
        panel = ttk.Frame(parent, padding=12)
        panel.grid(row=0, column=1, sticky="nsew", padx=(7, 0))
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(5, weight=1)
        table = ttk.Frame(listing)
        table.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(8, 0))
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
        self.tasks.column("request", width=128, minwidth=125)
        self.tasks.column("project", width=105, minwidth=85)
        self.tasks.column("status", width=97, minwidth=83)
        self.tasks["displaycolumns"] = ("request", "status", "project", "updated", "model")
        self.tasks.column("updated", width=147, minwidth=126, stretch=False)
        self.tasks.column("model", width=110, minwidth=98)
        self.tasks.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tasks.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(table, orient="horizontal", command=self.tasks.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.tasks.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
        self.tasks.bind("<<TreeviewSelect>>", self.task_selected)

        ttk.Label(panel, text="Latest result", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(panel, text="Expand final answer", command=self.expand_answer).grid(row=0, column=0, sticky="e")
        result = ttk.Frame(panel)
        result.grid(row=1, column=0, sticky="ew", pady=(5, 8))
        self.latest_result = tk.StringVar(self.root, "Select a saved task.")
        latest_frame, latest_text = text_area(result, height=4)
        latest_frame.pack(fill="x")
        set_text(latest_text, self.latest_result.get())
        self.latest_result.trace_add("write", lambda *_: set_text(latest_text, self.latest_result.get()))
        self.dev_url = None
        self.dev_button = ttk.Button(result, text="Open Spawn dev", command=self.open_dev)

        ttk.Label(panel, text="Attempt timeline · UTC", style="Heading.TLabel").grid(row=2, column=0, sticky="w")
        timeline = ttk.Frame(panel)
        timeline.grid(row=3, column=0, sticky="ew", pady=(5, 8))
        timeline.columnconfigure(0, weight=1)
        self.attempts = ttk.Treeview(timeline, columns=("attempt", "outcome", "started"),
                                     show="headings", height=3, selectmode="browse")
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
        self.attempts.bind("<<TreeviewSelect>>", self.show_attempt)
        self.retry_bar = ttk.Frame(panel)
        self.retry_bar.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        self.retry_bar.columnconfigure(1, weight=1)
        ttk.Label(self.retry_bar, textvariable=self.retry_info).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 3)
        )
        self.retry_label = ttk.Label(self.retry_bar, text="Model override (optional)")
        self.retry_label.grid(row=1, column=0, sticky="w", padx=(0, 6))
        self.retry_entry = ttk.Entry(self.retry_bar, textvariable=self.retry_override, width=14)
        self.retry_entry.grid(row=1, column=1, sticky="ew", padx=(0, 6))
        self.retry_button = ttk.Button(self.retry_bar, text="Re-attempt task", command=self.submit_retry)
        self.retry_button.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(5, 0))
        self.retry_bar.grid_remove()
        tabs = self.result_tabs = ttk.Notebook(panel)
        tabs.grid(row=5, column=0, columnspan=2, sticky="nsew")
        summary_frame, self.summary = text_area(tabs, height=4)
        answer_frame, self.answer = text_area(tabs, height=4)
        raw_frame, self.worker_output = text_area(tabs, height=4)
        diff_frame, self.diff = text_area(tabs, height=4, wrap="none")
        images_frame, self.history_images = text_area(tabs, height=4)
        tabs.add(summary_frame, text="Attempt details")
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
        self.feedback_button.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(5, 0))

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
                                   f"Reply to the latest saved result (attempt {number}). Your feedback continues this "
                                   "task under the same ID and preserves its earlier attempts. Opening this page makes no model call.")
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
        self.feedback_button.grid()
        phase = self.history.plan.current if self.history and self.history.plan else None
        h = phase.handoff if phase else None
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
                if action == "confirm" and not h.review:
                    continue
                self.handoff_menu.add_command(label=label, command=lambda a=action: self.submit_handoff(a))
            self.feedback_info.set((h.message or "After sending the prompt, choose Savi has started.") +
                                   " Use Savi actions for delivery, notes or revisions.")

    def submit_handoff(self, action):
        if self.active or not self.history:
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

    def start_worker(self, status, operation, *args):
        self.active = True
        self.pause_production.clear()
        self.pause_button.configure(state="normal", text="Pause after this step")
        self.inline_reply = None
        self.route.set("Waiting for the next stage.")
        self.set_form_state("disabled")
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
        self.start_worker("Starting objective…", self.run_objective, project, request, images, context, references)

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

    def copy_savi_brief(self):
        if self.savi_brief:
            prompts = self.savi_brief.split(PROMPT_SEPARATOR)
            index = self.savi_prompt_index
            if not self.copy_to_clipboard(available_prompt(self.app_root, prompts[index], self.savi_brief_world,
                                                            self.savi_brief_feedback),
                                          f"Savi prompt {index + 1} of {len(prompts)} copied."):
                return
            self.savi_prompt_index = (index + 1) % len(prompts)
            if len(prompts) > 1:
                self.copy_brief.configure(text=f"Copy Savi prompt {self.savi_prompt_index + 1} of {len(prompts)}")

    def copy_reference_image(self):
        if len(self.savi_images) > 1:
            self.show_page(self.spawn_page)
        elif self.savi_images:
            path = Path(self.savi_images[0])
            self.copy_image_in_background(path, f"Copied {path.name} as an image.")

    def copy_image_in_background(self, path, success_message):
        if self.image_copy_active:
            return
        self.image_copy_active = True
        self.spawn_page.set_copying_image(True)
        self.status.set(f"Copying {path.name}…")

        def copy_reference():
            copied = path.is_file() and copy_image(path)
            message = success_message if copied else f"Could not copy {path.name}."
            self.events.put(("image_copied", message))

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
        self.spawn_context = world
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

    def run_objective(self, project, request, images=(), context=None, references=()):
        def started(task_id):
            self.events.put(("new_objective", images))
            self.started(task_id)

        task_id = converse(self.app_root, project, request, self.objective_runner,
                            notify=self.stage_update,
                            task_id=self.pending_objective, connection_context=context, images=images,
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
                        self.start_worker(value.message, self.check_stable_dev, value)
                    elif self.history and self.history.task["task_id"] == value.task:
                        phase = self.history.plan.current if self.history.plan else None
                        if phase and phase.handoff and phase.handoff.message != value.message:
                            self.load_task(value.task)
                elif event == "probe_error":
                    self.next_probe = time.monotonic() + 90
                    if not self.active:
                        self.status.set(value)
                elif event == "catalog":
                    self.usage_tab.catalog.set(value)
                    self.usage_tab.update_discovery("codex", cached_models())
                    self.settings_page.refresh_choices()
                elif event == "stage":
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
                    self.status.set(value)
                elif event == "spawn_finished":
                    self.active = False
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
                    self.pending_objective = value or None
                    if value:
                        self.objective_input.delete("1.0", "end")
                elif event == "running":
                    self.refresh_after_worker(value)
                    plan = get_task(self.app_root, value).plan
                    if plan and plan.mission and not plan.mission.done:
                        self.pause_button.grid(row=0, column=2, sticky="e", padx=8)
                else:
                    self.active = False
                    self.pause_button.grid_remove()
                    self.set_form_state("normal")
                    if event == "information":
                        self.refresh_history(keep_selection=True)
                        self.workflow.set(value)
                        self.status.set(value)
                        if self.current_page == self.history_page:
                            self.feedback_info.set(value)
                    elif event == "error":
                        self.refresh_history()
                        self.route.set("Execution stopped. See the message below.")
                        self.status.set(value)
                        self.workflow.set(value)
                    else:
                        self.refresh_after_worker(value)
                        if event == "finished":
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

            ttk.Button(content, text="Open Spawn & Savi", command=open_handoff).pack(side="left", padx=6)
        ttk.Button(content, text="Dismiss", command=notification.destroy).pack(side="right")
        self.root.bell()

    def refresh_after_worker(self, task_id):
        if self.current_page == self.memory_page:
            self.memory_page.refresh()
        if self.current_page == self.spawn_page:
            self.spawn_page.refresh()
        if self.current_page == self.usage_tab:
            self.usage_tab.refresh_quota()
        self.refresh_history(task_id, announce=True, keep_selection=self.current_page == self.history_page)

    def refresh_overview(self, rows, active_task):
        self.recent_tasks.delete(*self.recent_tasks.get_children())
        self.recent_attempts.clear()
        for task in rows[:6]:
            task_id = task["task_id"]
            self.recent_attempts[task_id] = task["number"]
            request = " ".join(task["prompt"].split()) or "(empty request)"
            result = " ".join(task_result(task).split())
            self.recent_tasks.insert("", "end", iid=task_id, values=(request, task["outcome"], result))
        self.recent_status.set("Select a task to open its latest attempt." if rows else "No saved tasks yet.")
        if not rows or (self.active and active_task is None):
            return
        latest = next((task for task in rows if task["task_id"] == active_task), rows[0])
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
            ("Current activity\n" if self.active else "Last saved task · Idle\n") +
            f"Stage: {stage} · {latest['outcome']}\n"
            f"Provider: {provider or ('Local' if local else 'Unknown')}\n"
            f"Selected model: {model if model != 'unknown' else 'Unknown'}\n"
            f"Reported model: {latest['actual_model'] or 'Unknown'}\n"
            f"Route reason: {reason or 'Unknown'}"
        )

    def refresh_history(self, task_id: str | None = None, *, announce: bool = False, keep_selection: bool = False):
        if self.current_page == self.usage_tab:
            self.usage_tab.refresh()
        try:
            rows = list_tasks(self.app_root)
        except (OSError, sqlite3.Error) as error:
            self.status.set(f"Could not load task history. {error}")
            return
        selected = self.tasks.selection()
        announced_task = task_id
        self.refresh_overview(rows, announced_task)
        if keep_selection and selected:
            task_id = selected[0]
        task_id = task_id or (selected[0] if selected else None)
        self.tasks.delete(*self.tasks.get_children())
        for task in rows:
            request = " ".join(task["prompt"].split()) or "(empty request)"
            project = Path(task["workspace"])
            updated = task["updated_at"][:19].replace("T", " ")
            self.tasks.insert(
                "", "end", iid=task["task_id"],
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
        if not task_id or not self.tasks.exists(task_id):
            task_id = rows[0]["task_id"]
        self.tasks.selection_set(task_id)
        self.tasks.see(task_id)
        self.load_task(task_id)
        if announce and announced_task and self.tasks.exists(announced_task):
            completed = get_task(self.app_root, announced_task)
            latest = completed.attempts[-1]
            message = task_result(latest)
            if completed.plan and completed.plan.signed_off:
                message = "Creator checks recorded. Plan complete."
            self.status.set(f"Task · {latest['outcome']} — {message}")
            self.workflow.set(message)

    def open_saved_attempt(self, task_id: str, number: int):
        self.show_page(self.history_page)
        self.refresh_history(task_id)
        if (self.history is not None and self.history.task["task_id"] == task_id
                and self.attempts.exists(str(number))):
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

    def load_task(self, task_id: str):
        previous_id = self.history.task["task_id"] if self.history is not None else None
        selected = self.attempts.selection()
        previous_number = selected[0] if selected and previous_id == task_id else None
        if previous_number and previous_number == str(self.history.attempts[-1]["number"]):
            previous_number = None
        try:
            self.history = get_task(self.app_root, task_id)
        except (OSError, sqlite3.Error) as error:
            self.status.set(f"Could not load the saved task. {error}")
            return
        if self.history is None:
            self.update_retry_controls()
            return
        if previous_id != task_id:
            self.retry_override.set("")
            self.result_tabs.select(0)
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
        self.attempts.selection_set(number)
        self.attempts.see(number)
        self.show_latest_result()
        self.show_attempt()
        self.update_retry_controls()

    def show_latest_result(self):
        self.dev_url = None
        self.dev_button.pack_forget()
        if self.history is None:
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
        deployment = None
        for attempt in reversed(attempts):
            if attempt["outcome"] == "dev_push_failed" or (attempt["diff"] and attempt["outcome"] == "blocked"):
                break
            if (attempt["finished_at"] and attempt["diff"]
                    and attempt["outcome"] in ("success", "needs_review")):
                match = DEV_CONFIRMATION.search(attempt["diagnostic"] or "")
                if match:
                    deployment = (attempt["number"], *match.groups())
                break
        spawn_edit = (
            deployment or is_spawn_workspace(self.app_root, Path(task["workspace"]))
            or any(attempt["objective_stage"] in ("Trail spacing", "Spawn dev") for attempt in attempts)
        )
        if spawn_edit:
            checked = next((attempt for attempt in reversed(attempts)
                            if attempt["verification"] and attempt["verification"] != "not run"), None)
            if checked:
                local, _, _ = checked["verification"].partition("; playtest pending")
                lines.append(f"Local verification: {local} (attempt {checked['number']})")
            if deployment:
                number, commit, self.dev_url = deployment
                lines.append(f"Spawn dev: Confirmed at {commit} (attempt {number})")
            elif latest["outcome"] == "dev_push_failed":
                lines.append("Spawn dev: Deployment failed or could not be confirmed")
            else:
                lines.append("Spawn dev: No confirmation recorded")
            pending = next((attempt for attempt in reversed(attempts) if playtest_pending(attempt)), None)
            if self.history.plan and not self.history.plan.current and self.history.plan.phases[-1].kind == "playtest":
                lines.append("Player Mode · Creator sign-off recorded")
            elif pending:
                state = ("Playtest pending in Spawn dev" if dev_confirmed(pending)
                         else "Waiting for confirmed Spawn dev deployment")
                lines.append(f"Player Mode: {state} (attempt {pending['number']})")
        elif latest["verification"]:
            lines.append(f"Verification: {latest['verification']}")
        self.latest_result.set("\n".join(lines))
        if self.dev_url:
            self.dev_button.pack(anchor="w", pady=(4, 0))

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
            for control in (self.retry_label, self.retry_entry):
                control.grid_remove()
            self.retry_button.grid()
        else:
            model = retry_model(None, latest["requested_model"], latest["number"])
            editable_model = self.history.task["expect_file"] is not None or latest["objective_stage"] == "Savi handoff"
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
