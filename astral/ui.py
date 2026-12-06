"""Local Tkinter interface for planning edits and reviewing saved attempts."""

from dataclasses import dataclass
from pathlib import Path
from queue import Empty, SimpleQueue
import sqlite3
from threading import Thread
import tkinter as tk
from tkinter import filedialog, ttk

from .edit import prepare_edit
from .models import ModelSelection, new_edit_model
from .storage import attempt_verification, list_tasks, requested_model_label
from .tasks import EDIT_RUNNER, Runner, get_task, run_edit


BACKGROUND = "#111722"
PANEL = "#1b2433"
INPUT = "#131c2b"
TEXT = "#edf2fa"
MUTED = "#a9b9cf"
ACCENT = "#b9a9ff"
BORDER = "#36455d"


@dataclass(frozen=True)
class Draft:
    project: str
    request: str
    expected_file: str
    line: str
    model: str
    complex_edit: bool


def set_text(widget: tk.Text, value: str) -> None:
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", value)
    widget.configure(state="disabled")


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
    style.configure("Title.TLabel", background=BACKGROUND, font=("Segoe UI", 25, "bold"))
    style.configure("Status.TLabel", background=BACKGROUND, foreground=MUTED)
    style.configure("Heading.TLabel", font=("Segoe UI", 13, "bold"))
    style.configure("TEntry", padding=5, insertcolor=TEXT)
    style.configure("TButton", padding=(10, 5))
    style.configure("Run.TButton", background=ACCENT, foreground="#17112d", font=("Segoe UI", 10, "bold"))
    style.map("Run.TButton", background=[("disabled", BORDER), ("active", "#d0c4ff")])
    style.map("TButton", foreground=[("disabled", MUTED)])
    style.configure("Treeview", background=INPUT, rowheight=29)
    style.configure("Treeview.Heading", background=PANEL, foreground=MUTED, padding=5)
    style.map("Treeview", background=[("selected", "#4d3f75")], foreground=[("selected", TEXT)])
    style.configure("TNotebook.Tab", padding=(12, 5))
    style.map("TNotebook.Tab", background=[("selected", INPUT)])
    style.map("TCombobox", fieldbackground=[("readonly", INPUT)], foreground=[("readonly", TEXT)])


class AstralWindow:
    def __init__(self, root: tk.Tk, app_root: Path, runner: Runner = EDIT_RUNNER):
        self.root = root
        self.app_root = app_root
        self.runner = runner
        self.events: SimpleQueue[tuple[str, str]] = SimpleQueue()
        self.active = False
        self.plan: tuple[Draft, ModelSelection] | None = None
        self.history = None
        self.status = tk.StringVar(root, "Ready")
        self.route = tk.StringVar(root)
        self.project = tk.StringVar(root)
        self.expected_file = tk.StringVar(root)
        self.expected_line = tk.StringVar(root)
        self.model = tk.StringVar(root)
        self.complex_edit = tk.BooleanVar(root)
        self.form_controls = []

        root.title("Astral · Overview & Tasks")
        root.geometry("1220x850")
        root.minsize(900, 730)
        root.configure(background=BACKGROUND)
        configure_style(root)
        page = ttk.Frame(root, style="App.TFrame", padding=(22, 14, 22, 12))
        page.pack(fill="both", expand=True)
        page.columnconfigure(0, weight=2, minsize=340)
        page.columnconfigure(1, weight=3, minsize=480)
        page.rowconfigure(1, weight=1)
        ttk.Label(page, text="Overview & Tasks", style="Title.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 14)
        )
        self.build_form(page)
        self.build_history(page)
        ttk.Label(page, textvariable=self.status, style="Status.TLabel", wraplength=840).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(8, 0)
        )
        for field in (self.project, self.expected_file, self.expected_line, self.model, self.complex_edit):
            field.trace_add("write", self.update_plan)
        self.request.bind("<<Modified>>", self.request_changed)
        self.update_plan()
        self.refresh_history()
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.poll_job = root.after(70, self.poll_events)

    def build_form(self, parent):
        form = ttk.Frame(parent, padding=14)
        form.grid(row=1, column=0, sticky="nsew", padx=(0, 7))
        form.columnconfigure(0, weight=1)
        form.rowconfigure(12, weight=1)
        ttk.Label(form, text="New task", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(form, text="Git repository").grid(row=1, column=0, sticky="w", pady=(9, 2))
        project_row = ttk.Frame(form)
        project_row.grid(row=2, column=0, sticky="ew")
        project_row.columnconfigure(0, weight=1)
        project = ttk.Entry(project_row, textvariable=self.project)
        project.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        browse = ttk.Button(project_row, text="Browse…", command=self.browse)
        browse.grid(row=0, column=1)
        ttk.Label(form, text="Request").grid(row=3, column=0, sticky="w", pady=(8, 2))
        request_frame, self.request = text_area(form, height=3)
        request_frame.grid(row=4, column=0, sticky="ew")
        self.form_controls.extend((project, browse, self.request))
        for row, label, field in (
            (5, "Expected file (relative to repo)", self.expected_file),
            (7, "Exact line", self.expected_line),
            (9, "Model override (optional)", self.model),
        ):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=(8, 2))
            entry = ttk.Entry(form, textvariable=field)
            entry.grid(row=row + 1, column=0, sticky="ew")
            self.form_controls.append(entry)
        stronger = ttk.Checkbutton(form, text="Request the stronger route", variable=self.complex_edit)
        stronger.grid(row=11, column=0, sticky="w", pady=(7, 9))
        self.form_controls.append(stronger)

        plan_box = ttk.Frame(form)
        plan_box.grid(row=12, column=0, sticky="nsew")
        plan_box.columnconfigure(0, weight=1)
        plan_box.rowconfigure(1, weight=1)
        ttk.Label(plan_box, text="Plan and route", style="Heading.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 5)
        )
        preview_frame, self.preview = text_area(plan_box, height=5)
        preview_frame.grid(row=1, column=0, sticky="nsew")
        route = ttk.Label(form, textvariable=self.route, justify="left")
        route.grid(row=13, column=0, sticky="ew", pady=(8, 0))
        form.bind("<Configure>", lambda event: route.configure(wraplength=max(1, event.width - 28)))
        self.run_button = ttk.Button(form, text="Run task", style="Run.TButton", command=self.submit)
        self.run_button.grid(row=14, column=0, sticky="ew", pady=(9, 0))

    def build_history(self, parent):
        panel = ttk.Frame(parent, padding=14)
        panel.grid(row=1, column=1, sticky="nsew", padx=(7, 0))
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(4, weight=1)
        ttk.Label(panel, text="Task history", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(panel, text="Refresh", command=self.refresh_history).grid(row=0, column=1, sticky="e")
        table = ttk.Frame(panel)
        table.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 10))
        table.columnconfigure(0, weight=1)
        self.tasks = ttk.Treeview(
            table, columns=("request", "status"), show="headings", height=6, selectmode="browse"
        )
        self.tasks.heading("request", text="Request")
        self.tasks.heading("status", text="Status")
        self.tasks.column("request", width=325, minwidth=190)
        self.tasks.column("status", width=152, minwidth=130, stretch=False)
        self.tasks.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tasks.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tasks.configure(yscrollcommand=scroll.set)
        self.tasks.bind("<<TreeviewSelect>>", self.task_selected)

        ttk.Label(panel, text="Saved result", style="Heading.TLabel").grid(row=2, column=0, sticky="w")
        self.attempt_picker = ttk.Combobox(panel, state="readonly", takefocus=True)
        self.attempt_picker.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(5, 8))
        self.attempt_picker.bind("<<ComboboxSelected>>", self.show_attempt)
        tabs = ttk.Notebook(panel)
        tabs.grid(row=4, column=0, columnspan=2, sticky="nsew")
        summary_frame, self.summary = text_area(tabs, height=8)
        answer_frame, self.answer = text_area(tabs, height=8)
        diff_frame, self.diff = text_area(tabs, height=8, wrap="none")
        tabs.add(summary_frame, text="Summary")
        tabs.add(answer_frame, text="Final answer")
        tabs.add(diff_frame, text="Git diff")

    def browse(self):
        folder = filedialog.askdirectory(parent=self.root, title="Select a Git repository", mustexist=True)
        if folder:
            self.project.set(folder)

    def request_changed(self, _event):
        if self.request.edit_modified():
            self.request.edit_modified(False)
            self.update_plan()

    def current_draft(self) -> Draft:
        return Draft(
            self.project.get(), self.request.get("1.0", "end-1c"),
            self.expected_file.get(), self.expected_line.get(), self.model.get(), self.complex_edit.get(),
        )

    def update_plan(self, *_):
        draft = self.current_draft()
        self.plan = None
        try:
            selection = new_edit_model(self.app_root, draft.model or None, complex_edit=draft.complex_edit)
        except ValueError as error:
            routing = f"Model selection: {error}"
        else:
            routing = f"Model: {selection.label}\n{selection.reason}"
            if draft.project and draft.request.strip() and draft.expected_file:
                self.plan = draft, selection
        set_text(
            self.preview,
            f"Project\n{draft.project or 'Select a Git repository.'}\n\n"
            f"Request\n{draft.request or 'Enter a change request.'}\n\n"
            f"Verification\nOnly {draft.expected_file or 'the expected file'} may change. "
            f"It must contain the exact line {draft.line!r}.",
        )
        self.route.set(routing)
        self.run_button.configure(state="normal" if self.plan and not self.active else "disabled")

    def submit(self):
        if self.active:
            return
        if self.plan is None or self.plan[0] != self.current_draft():
            self.update_plan()
        if self.plan is None:
            return
        draft, selection = self.plan
        self.active = True
        self.set_form_state("disabled")
        self.status.set("Validating the Git repository…")
        Thread(target=self.run_in_worker, args=(draft, selection)).start()

    def run_in_worker(self, draft: Draft, selection: ModelSelection):
        try:
            target = prepare_edit(Path(draft.project), draft.expected_file, draft.line)
            task_id, _ = run_edit(
                self.app_root, target, draft.request, 120, self.runner, selection=selection,
                on_started=lambda task_id: self.events.put(("running", task_id)),
            )
        except (ValueError, OSError, sqlite3.Error) as error:
            self.events.put(("error", str(error)))
        except Exception:
            self.events.put(("error", "An unexpected error stopped the run. Check the saved task history."))
        else:
            self.events.put(("finished", task_id))

    def set_form_state(self, state: str):
        for control in self.form_controls:
            control.configure(state=state)
        self.run_button.configure(state=state if self.plan else "disabled")

    def poll_events(self):
        try:
            while True:
                event, value = self.events.get_nowait()
                if event == "running":
                    self.refresh_history(value, announce=True)
                else:
                    self.active = False
                    self.set_form_state("normal")
                    if event == "error":
                        self.refresh_history()
                        self.status.set(value)
                    else:
                        self.refresh_history(value, announce=True)
        except Empty:
            pass
        self.poll_job = self.root.after(70, self.poll_events)

    def refresh_history(self, task_id: str | None = None, *, announce: bool = False):
        try:
            rows = list_tasks(self.app_root)
        except (OSError, sqlite3.Error) as error:
            self.status.set(f"Could not load task history. {error}")
            return
        selected = self.tasks.selection()
        task_id = task_id or (selected[0] if selected else None)
        self.tasks.delete(*self.tasks.get_children())
        for task in rows:
            request = " ".join(task["prompt"].split()) or "(empty request)"
            self.tasks.insert("", "end", iid=task["task_id"], values=(request, task["outcome"]))
        if not rows:
            set_text(self.summary, "No saved tasks yet.")
            set_text(self.answer, "")
            set_text(self.diff, "")
            return
        if not task_id or not self.tasks.exists(task_id):
            task_id = rows[0]["task_id"]
        self.tasks.selection_set(task_id)
        self.tasks.see(task_id)
        self.load_task(task_id)
        if announce and self.history is not None:
            latest = self.history.attempts[-1]
            status = f"Task {task_id} · {latest['outcome']}"
            if latest["diagnostic"]:
                status += f" — {latest['diagnostic']}"
            self.status.set(status)

    def task_selected(self, _event):
        selected = self.tasks.selection()
        if selected and (self.history is None or self.history.task["task_id"] != selected[0]):
            self.load_task(selected[0])

    def load_task(self, task_id: str):
        try:
            self.history = get_task(self.app_root, task_id)
        except (OSError, sqlite3.Error) as error:
            self.status.set(f"Could not load the saved task. {error}")
            return
        if self.history is None:
            return
        self.attempt_picker.configure(values=[
            f"Attempt {attempt['number']} · {attempt['outcome']}" for attempt in self.history.attempts
        ])
        self.attempt_picker.current(len(self.history.attempts) - 1)
        self.show_attempt()

    def show_attempt(self, _event=None):
        index = self.attempt_picker.current()
        if self.history is None or index < 0:
            return
        task = self.history.task
        attempt = self.history.attempts[index]
        is_edit = task["expect_file"] is not None
        rule = "Read-only smoke test"
        if is_edit:
            rule = f"Only {task['expect_file']} may change. It must contain {task['expect_line']!r}."
        exit_code = attempt["exit_code"]
        summary = (
            f"Task ID: {task['task_id']}\nProject: {task['workspace']}\n"
            f"Request: {task['prompt']}\nRule: {rule}\n\n"
            f"Verification: {attempt_verification(attempt, is_edit)}\n"
            f"Exit code: {exit_code if exit_code is not None else 'unavailable'}\n"
            f"Diagnostic: {attempt['diagnostic'] or 'unavailable'}\n\n"
            f"Requested model: {requested_model_label(attempt)}\n"
            f"Model selection reason: {attempt['model_reason'] or 'unknown'}\n"
            f"Actual model: {attempt['actual_model'] or 'unknown'}\n"
            f"Token usage: {attempt['token_usage'] or 'unknown'}\n\n"
            f"Started (UTC): {attempt['started_at']}\n"
            f"Finished (UTC): {attempt['finished_at'] or 'pending'}"
        )
        set_text(self.summary, summary)
        answer = attempt["final_answer"]
        set_text(self.answer, answer if answer is not None else "Final answer unavailable.")
        diff = attempt["diff"]
        set_text(self.diff, "Git diff unavailable." if diff is None else diff or "No Git changes.")

    def close(self):
        if self.active:
            self.status.set("A task is active. Wait for it to finish before closing Astral.")
            return
        self.root.after_cancel(self.poll_job)
        self.root.destroy()


def launch(app_root: Path) -> None:
    try:
        root = tk.Tk()
    except tk.TclError as error:
        raise OSError(f"Could not open the Tkinter window. {error}") from error
    AstralWindow(root, app_root)
    root.mainloop()
