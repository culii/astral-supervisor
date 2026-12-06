"""Local Tkinter interface for planning edits and reviewing saved attempts."""

from dataclasses import dataclass
from pathlib import Path
from queue import Empty, SimpleQueue
import sqlite3
from threading import Thread
import tkinter as tk
from tkinter import filedialog, simpledialog, ttk

from .edit import prepare_edit
from .codex_catalog import available_models, cached_models
from .models import ModelSelection, new_edit_model, retry_model
from .storage import attempt_verification, list_tasks, requested_model_label
from .tasks import EDIT_RUNNER, Runner, get_task, retry, retry_block_reason, run_edit
from .usage import UsageTab
from .objectives import can_resume_spawn, objective
from .runner import run_codex
from .savi import PROMPT_SEPARATOR, lock_in_balance, save_lock_in_balance
from .spawn import SpawnError, WORLD, enroll, parse_join, saved_worlds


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
    style.configure("Submit.TButton", background="#6853ad", foreground="#ffffff",
                    padding=(12, 9), font=("Segoe UI", 10, "bold"))
    style.map("Submit.TButton", background=[("disabled", BORDER), ("active", "#7964bf")])
    style.map("TButton", foreground=[("disabled", MUTED)])
    style.configure("Treeview", background=INPUT, rowheight=29)
    style.configure("Treeview.Heading", background=PANEL, foreground=MUTED, padding=5)
    style.map("Treeview", background=[("selected", "#4d3f75")], foreground=[("selected", TEXT)])
    style.configure("TNotebook.Tab", padding=(12, 5))
    style.map("TNotebook.Tab", background=[("selected", INPUT)])
    style.map("TCombobox", fieldbackground=[("readonly", INPUT)], foreground=[("readonly", TEXT)])


class AstralWindow:
    def __init__(self, root: tk.Tk, app_root: Path, runner: Runner = EDIT_RUNNER, objective_runner=run_codex):
        self.root = root
        self.app_root = app_root
        self.runner = runner
        self.objective_runner = objective_runner
        self.pending_objective = None
        self.spawn_paste = None
        worlds = sorted(saved_worlds())
        self.spawn_context = ", ".join(worlds) or None
        self.spawn_build = False
        self.images = ()
        self.savi_images = ()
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
        self.retry_override = tk.StringVar(root)
        self.retry_info = tk.StringVar(root)
        self.form_controls = []

        root.title("Astral")
        root.geometry("1220x850")
        root.minsize(900, 730)
        root.configure(background=BACKGROUND)
        configure_style(root)
        page = ttk.Frame(root, style="App.TFrame", padding=(22, 14, 22, 12))
        page.pack(fill="both", expand=True)
        page.columnconfigure(0, weight=1)
        page.rowconfigure(1, weight=1)
        ttk.Label(page, text="Astral", style="Title.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 10)
        )
        self.navigation = ttk.Notebook(page)
        self.navigation.grid(row=1, column=0, sticky="nsew")
        self.command = ttk.Frame(self.navigation, padding=20, style="App.TFrame")
        self.command.columnconfigure(0, weight=1)
        card = ttk.Frame(self.command, padding=18)
        card.grid(row=0, column=0, sticky="ew")
        card.columnconfigure(0, weight=1)
        ttk.Label(card, text="What shall we build?", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        objective_frame, self.objective_input = text_area(card, height=4)
        self.objective_input.bind("<<Paste>>", self.paste_objective)
        self.objective_input.configure(undo=False)
        objective_frame.grid(row=1, column=0, columnspan=2, sticky="ew", pady=10)
        self.spawn_status = tk.StringVar(root, f"Saved Spawn worlds: {', '.join(worlds)}" if worlds else "")
        ttk.Label(card, textvariable=self.spawn_status, wraplength=750).grid(row=5, column=0, columnspan=2, sticky="w")
        ttk.Label(card, text="Local project (optional for a linked Spawn world)").grid(row=2, column=0, sticky="w")
        ttk.Entry(card, textvariable=self.project).grid(row=3, column=0, sticky="ew")
        ttk.Button(card, text="Browse…", command=self.browse).grid(row=3, column=1, padx=(6, 0))
        self.objective_button = ttk.Button(card, text="Submit", style="Submit.TButton", command=self.submit_objective)
        self.objective_button.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        extras = ttk.Frame(card)
        extras.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Button(extras, text="Attach images…", command=self.attach_images).pack(side="left")
        ttk.Button(extras, text="Clear images", command=self.clear_images).pack(side="left", padx=6)
        self.image_status = tk.StringVar(root, "No reference images")
        ttk.Label(extras, textvariable=self.image_status, wraplength=600).pack(side="left")
        ttk.Button(card, text="Update Lock-ins…", command=self.update_lock_ins).grid(row=7, column=0, sticky="w", pady=4)
        self.lock_in_status = tk.StringVar(root)
        ttk.Label(card, textvariable=self.lock_in_status).grid(row=8, column=0, columnspan=2, sticky="w")
        self.show_lock_ins()
        workflow = ttk.Frame(self.command, padding=18)
        workflow.grid(row=1, column=0, sticky="ew", pady=12)
        ttk.Label(workflow, text="Current workflow", style="Heading.TLabel").pack(anchor="w")
        self.workflow = tk.StringVar(root, "Ready for an objective.")
        ttk.Label(workflow, textvariable=self.workflow, wraplength=780, justify="left").pack(anchor="w", pady=6)
        self.savi_brief = ""
        self.savi_prompt_index = 0
        self.copy_brief = ttk.Button(workflow, text="Copy Savi brief", command=self.copy_savi_brief)
        self.copy_references = ttk.Button(workflow, text="Copy reference file paths",
                                          command=self.copy_reference_paths)
        self.navigation.add(self.command, text="Command Centre")
        self.overview = ttk.Frame(self.navigation, style="App.TFrame", padding=(0, 10, 0, 0))
        self.overview.columnconfigure(0, weight=2, minsize=340)
        self.overview.columnconfigure(1, weight=3, minsize=480)
        self.overview.rowconfigure(1, weight=1)
        self.build_form(self.overview)
        self.build_history(self.overview)
        self.usage_tab = UsageTab(self.navigation, app_root, self.open_saved_attempt)
        self.navigation.add(self.overview, text="Overview & Tasks")
        self.navigation.add(self.usage_tab, text="Agents & Usage")
        self.navigation.bind("<<NotebookTabChanged>>", self.tab_changed)
        ttk.Label(page, textvariable=self.status, style="Status.TLabel", wraplength=840).grid(
            row=2, column=0, sticky="w", pady=(8, 0)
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
        panel.rowconfigure(5, weight=1)
        ttk.Label(panel, text="Task history", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(panel, text="Refresh", command=self.refresh_history).grid(row=0, column=1, sticky="e")
        table = ttk.Frame(panel)
        table.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 10))
        table.columnconfigure(0, weight=1)
        self.tasks = ttk.Treeview(
            table, columns=("request", "project", "status", "updated", "model"),
            show="headings", height=6, selectmode="browse",
        )
        self.tasks.heading("request", text="Request")
        self.tasks.heading("project", text="Project")
        self.tasks.heading("status", text="Status")
        self.tasks.heading("updated", text="Updated (UTC)")
        self.tasks.heading("model", text="Model (requested)")
        self.tasks.column("request", width=140, minwidth=64)
        self.tasks.column("project", width=80, minwidth=55)
        self.tasks.column("status", width=100, minwidth=70)
        self.tasks.column("updated", width=147, minwidth=126, stretch=False)
        self.tasks.column("model", width=145, minwidth=98)
        self.tasks.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tasks.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tasks.configure(yscrollcommand=scroll.set)
        self.tasks.bind("<<TreeviewSelect>>", self.task_selected)

        ttk.Label(panel, text="Saved result", style="Heading.TLabel").grid(row=2, column=0, sticky="w")
        self.attempt_picker = ttk.Combobox(panel, state="readonly", takefocus=True)
        self.attempt_picker.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(5, 8))
        self.attempt_picker.bind("<<ComboboxSelected>>", self.show_attempt)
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
        self.retry_button = ttk.Button(self.retry_bar, text="Retry", command=self.submit_retry)
        self.retry_button.grid(row=1, column=2, sticky="e")
        self.retry_bar.grid_remove()
        tabs = self.result_tabs = ttk.Notebook(panel)
        tabs.grid(row=5, column=0, columnspan=2, sticky="nsew")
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
            selection = new_edit_model(self.app_root, draft.model or None, complex_edit=draft.complex_edit,
                                       catalog=cached_models())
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
        self.start_worker("Validating the Git repository…", self.run_new_task, draft, selection)

    def submit_retry(self):
        if self.history is None or self.active:
            return
        if can_resume_spawn(self.app_root, self.history):
            task = self.history.task
            self.start_worker("Resuming Spawn inspection…", self.resume_spawn, task["task_id"], task["prompt"])
            return
        blocked = retry_block_reason(self.history)
        if blocked:
            self.status.set(blocked)
            return
        if self.active:
            return
        task_id = self.history.task["task_id"]
        override = self.retry_override.get() or None
        self.start_worker("Checking the saved task before retry…", self.run_retry, task_id, override)

    def start_worker(self, status, operation, *args):
        self.active = True
        self.set_form_state("disabled")
        self.status.set(status)
        Thread(target=self.run_in_worker, args=(operation, *args)).start()

    def submit_objective(self):
        if self.active:
            return
        self.savi_brief = ""
        self.savi_prompt_index = 0
        self.copy_brief.pack_forget()
        self.copy_references.pack_forget()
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
        self.savi_images = self.images
        self.clear_images()
        self.workflow.set("Choosing the initial route…")
        self.start_worker("Starting objective…", self.run_objective, project, request, self.savi_images)

    def attach_images(self):
        if self.active:
            return
        paths = filedialog.askopenfilenames(parent=self.root, title="Select image references",
                                            filetypes=[("Images", "*.png *.jpg *.jpeg *.webp")])
        if not paths:
            return
        images = tuple(Path(path).resolve() for path in paths)
        if any(not path.is_file() or path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp")
               for path in images):
            self.status.set("Select PNG, JPEG, or WebP image files.")
            return
        self.images = tuple(dict.fromkeys((*self.images, *images)))
        self.image_status.set(", ".join(path.name for path in self.images))

    def clear_images(self):
        self.images = ()
        self.image_status.set("No reference images")

    def show_lock_ins(self):
        balance = lock_in_balance(self.app_root)
        label = (f"@{balance.account} last reported {balance.remaining} Lock-ins on {balance.checked_at[:10]} (UTC)"
                 if balance else "Spawn Lock-ins remaining: Unknown")
        self.lock_in_status.set(label)

    def update_lock_ins(self):
        balance = lock_in_balance(self.app_root)
        account = simpledialog.askstring("Spawn Lock-ins", "Creator account shown in Spawn",
                                         initialvalue=f"@{balance.account}" if balance else "", parent=self.root)
        if account is None:
            return
        remaining = simpledialog.askinteger("Spawn Lock-ins", "Remaining count shown in Spawn",
                                            initialvalue=balance.remaining if balance else None,
                                            minvalue=0, parent=self.root)
        if remaining is not None:
            try:
                save_lock_in_balance(self.app_root, account, remaining)
                self.show_lock_ins()
            except (ValueError, OSError, sqlite3.Error) as error:
                self.status.set(str(error))

    def copy_savi_brief(self):
        if self.savi_brief:
            prompts = self.savi_brief.split(PROMPT_SEPARATOR)
            index = self.savi_prompt_index
            self.root.clipboard_clear()
            self.root.clipboard_append(prompts[index])
            self.status.set(f"Savi prompt {index + 1} of {len(prompts)} copied.")
            self.savi_prompt_index = (index + 1) % len(prompts)
            if len(prompts) > 1:
                self.copy_brief.configure(text=f"Copy Savi prompt {self.savi_prompt_index + 1} of {len(prompts)}")

    def copy_reference_paths(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(" ".join(f'"{path}"' for path in self.savi_images))
        self.status.set("Reference paths copied. Select these images in Savi’s attachment picker.")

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

    def run_objective(self, project, request, images=()):
        world = WORLD.search(request)
        use_spawn = self.spawn_build or "spawn" in request.lower()
        context = self.spawn_context if use_spawn or not project else None
        if use_spawn and (world or context):
            project = None
        task_id = objective(self.app_root, project, request, self.objective_runner,
                            notify=lambda message: self.events.put(("stage", message)),
                            task_id=self.pending_objective, connection_context=context, images=images)
        history = get_task(self.app_root, task_id)
        latest = history.attempts[-1]
        if latest["outcome"] == "handoff_recommended":
            self.events.put(("savi_brief", latest["final_answer"]))
        pending = task_id if latest["outcome"] == "needs_clarification" else ""
        self.events.put(("clarification", pending))
        return task_id

    def started(self, task_id: str):
        self.events.put(("running", task_id))

    def run_new_task(self, draft: Draft, selection: ModelSelection) -> str:
        target = prepare_edit(Path(draft.project), draft.expected_file, draft.line)
        task_id, _ = run_edit(
            self.app_root, target, draft.request, 600, self.runner,
            selection=selection if selection.model_id is not None else None,
            on_started=self.started,
        )
        return task_id

    def run_retry(self, task_id: str, override: str | None) -> str:
        retry(self.app_root, task_id, timeout=600, runner=self.runner, model=override, on_started=self.started)
        return task_id

    def resume_spawn(self, task_id, request):
        return objective(self.app_root, None, request, self.objective_runner, task_id=task_id, resume=True,
                         notify=lambda message: self.events.put(("stage", message)))

    def run_in_worker(self, operation, *args):
        try:
            task_id = operation(*args)
        except (ValueError, OSError, sqlite3.Error) as error:
            self.events.put(("error", str(error)))
        except Exception:
            self.events.put(("error", "An unexpected error stopped the run. Check the saved task history."))
        else:
            if task_id is not None:
                self.events.put(("finished", task_id))

    def set_form_state(self, state: str):
        self.objective_button.configure(state=state)
        for control in self.form_controls:
            control.configure(state=state)
        self.run_button.configure(state=state if self.plan else "disabled")
        self.update_retry_controls()

    def poll_events(self):
        try:
            while True:
                event, value = self.events.get_nowait()
                if event == "catalog":
                    self.usage_tab.catalog.set(value)
                    if not self.active:
                        self.update_plan()
                elif event == "stage":
                    self.workflow.set(value)
                elif event == "savi_brief":
                    self.savi_brief = value
                    count = len(value.split(PROMPT_SEPARATOR))
                    self.copy_brief.configure(text=f"Copy Savi prompt 1 of {count}" if count > 1 else "Copy Savi brief")
                    self.copy_brief.pack(anchor="w", pady=(4, 0))
                    if self.savi_images:
                        self.copy_references.pack(anchor="w", pady=(4, 0))
                elif event == "spawn_finished":
                    self.active = False
                    if " · verified · permission:" in value:
                        self.spawn_context = value.split("\nNext objective:", 1)[0]
                        self.spawn_status.set("Saved Spawn worlds: " + ", ".join(sorted(set(WORLD.findall(self.spawn_context)))))
                    self.set_form_state("normal")
                    self.workflow.set(value)
                    self.status.set("Ready for an objective.")
                elif event == "clarification":
                    self.pending_objective = value or None
                    if value:
                        self.objective_input.delete("1.0", "end")
                elif event == "running":
                    self.refresh_history(value, announce=True)
                else:
                    self.active = False
                    self.set_form_state("normal")
                    if event == "error":
                        self.refresh_history()
                        self.status.set(value)
                        if self.navigation.select() == str(self.command):
                            self.workflow.set(value)
                    else:
                        self.refresh_history(value, announce=True)
        except Empty:
            pass
        self.poll_job = self.root.after(70, self.poll_events)

    def refresh_history(self, task_id: str | None = None, *, announce: bool = False):
        self.tab_changed()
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
            project = Path(task["workspace"])
            updated = task["updated_at"][:19].replace("T", " ")
            self.tasks.insert(
                "", "end", iid=task["task_id"],
                values=(request, project.name or str(project), task["outcome"], updated, requested_model_label(task)),
            )
        if not rows:
            self.history = None
            self.attempt_picker.configure(values=())
            self.attempt_picker.set("")
            self.update_retry_controls()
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

    def tab_changed(self, _event=None):
        if self.navigation.select() == str(self.usage_tab):
            self.usage_tab.refresh()

    def open_saved_attempt(self, task_id: str, number: int):
        self.navigation.select(self.overview)
        self.refresh_history(task_id)
        if self.history is not None and self.history.task["task_id"] == task_id:
            for index, attempt in enumerate(self.history.attempts):
                if attempt["number"] == number:
                    self.attempt_picker.current(index)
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
        self.attempt_picker.configure(values=[
            f"Attempt {attempt['number']} · {attempt['outcome']}" for attempt in self.history.attempts
        ])
        self.attempt_picker.current(len(self.history.attempts) - 1)
        self.show_attempt()
        self.update_retry_controls()

    def update_retry_controls(self):
        self.retry_button.configure(state="disabled")
        if self.history is not None and can_resume_spawn(self.app_root, self.history):
            self.retry_info.set("Resume saved Spawn inspection")
            self.retry_bar.grid()
            self.retry_label.grid_remove()
            self.retry_entry.grid_remove()
            self.retry_button.grid()
            self.retry_button.configure(state="disabled" if self.active else "normal")
            return
        if self.history is None or self.history.task["expect_file"] is None:
            self.retry_bar.grid_remove()
            return
        latest = self.history.attempts[-1]
        if latest["outcome"] == "success":
            self.retry_bar.grid_remove()
            return
        reason = retry_block_reason(self.history)
        self.retry_bar.grid()
        if reason:
            self.retry_info.set(reason)
            for control in (self.retry_label, self.retry_entry, self.retry_button):
                control.grid_remove()
        else:
            model = retry_model(None, latest["requested_model"], latest["number"])
            self.retry_info.set(f"Retry model: {model.label} from attempt {latest['number']}")
            for control in (self.retry_label, self.retry_entry, self.retry_button):
                control.grid()
            state = "disabled" if self.active else "normal"
            self.retry_entry.configure(state=state)
            self.retry_button.configure(state=state)

    def show_attempt(self, _event=None):
        index = self.attempt_picker.current()
        if self.history is None or index < 0:
            return
        task = self.history.task
        attempt = self.history.attempts[index]
        is_edit = task["expect_file"] is not None
        rule = "Read-only smoke test"
        if attempt["objective_stage"]:
            rule = f"Objective stage: {attempt['objective_stage']}"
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
    window = AstralWindow(root, app_root)
    window.check_models()
    root.mainloop()
