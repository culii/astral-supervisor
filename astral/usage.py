"""Tkinter view of configured model routes and reported attempt usage."""

import json
from pathlib import Path
import sqlite3
import tkinter as tk
from tkinter import ttk
from threading import Thread
from queue import Empty, Queue

from .background_text import BackgroundText
from .decision_view import call_decision_text
from .models import ModelSettingsError, load_models
from .preferences import load_behavior_status
from .providers import PROVIDERS, Supervisor, load_supervisor, save_supervisor, provider_availability
from .codex_catalog import cached_models
from .storage import list_attempts, requested_model_label
from .routing import route_report, work_route_label
from .quota import cached_quota, current_quota, quota_text
from .resource_management import dashboard_text, recent_call_details


UNKNOWN = "Unknown"
CLI_DEFAULT = "Codex CLI default"
INPUT_TOKENS = "input_tokens"
OUTPUT_TOKENS = "output_tokens"


def attempt_provider(attempt):
    if attempt["model_provider"]:
        return attempt["model_provider"], "Recorded"
    if "model_calls" in attempt.keys() and attempt["model_calls"] == 0:
        return "Local", "No model invocation recorded"
    if attempt["objective_stage"] in ("Trail spacing", "Spawn dev", "Savi handoff"):
        return "Local", "Recorded stage"
    reason = attempt["model_reason"] or ""
    if "Supervisor: Claude Code." in reason:
        return "Claude Code", "Inferred from saved route"
    if reason or attempt["requested_model"] or attempt["actual_model"]:
        return "Codex", "Inferred from legacy runner"
    return UNKNOWN, "Unreported"


def reported_tokens(raw: str | None) -> dict[str, int]:
    if not raw:
        return {}
    try:
        usage = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(usage, dict):
        return {}
    return {name: count for name, count in usage.items() if type(count) is int and count >= 0}


def attempt_tokens(attempt):
    totals = reported_tokens(attempt["token_usage"])
    try:
        images = json.loads(attempt["image_details"] or "[]")
        if isinstance(images, list):
            for image in images:
                if isinstance(image, dict):
                    for name, count in reported_tokens(json.dumps(image.get("usage"))).items():
                        totals[name] = totals.get(name, 0) + count
    except (ValueError, TypeError, RecursionError):
        pass
    return totals


def attempt_worker(attempt):
    provider, evidence = attempt_provider(attempt)
    if attempt["model_calls"] == 0 and attempt["model_provider"]:
        return "No model dispatch recorded"
    if provider == UNKNOWN:
        return UNKNOWN
    if attempt["objective_stage"] == "Savi handoff":
        return ("Local brief for Savi" if provider == "Local" else f"{provider} drafting for Savi")
    if provider == "Local":
        return "Local Astral workflow"
    return f"Astral via {provider}" + (" (inferred)" if evidence.startswith("Inferred") else "")


class UsageTab(ttk.Frame):
    def __init__(self, parent, app_root: Path, open_attempt, refresh_catalog=None):
        super().__init__(parent, style="App.TFrame", padding=(0, 10, 0, 0))
        self.app_root = app_root
        self.open_attempt = open_attempt
        self.rows = {}
        self.everyday = tk.StringVar(self)
        self.stronger = tk.StringVar(self)
        self.settings_error = tk.StringVar(self)
        self.catalog = tk.StringVar(self, "Codex models have not been checked.")
        self.totals = tk.StringVar(self)
        self._quota_snapshot = cached_quota()
        self.quota = tk.StringVar(self, quota_text(self._quota_snapshot))
        self._quota_updates = Queue()
        self._quota_loading = False
        self._quota_after = None
        self._quota_timer = None
        self._quota_visible = False
        self.detail = tk.StringVar(self)
        self.discovered = {"codex": cached_models()} if cached_models() else {}
        self.worker_preferences = (None, None)

        self.columnconfigure(0, weight=1, uniform="usage_summary")
        self.columnconfigure(1, weight=1, uniform="usage_summary")
        self.rowconfigure(2, weight=1)
        allowance = ttk.Frame(self, style="Card.TFrame", padding=(12, 8))
        allowance.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        allowance.columnconfigure((0, 1), weight=1, uniform="allowance")
        ttk.Label(allowance, text="Codex subscription allowance", style="Heading.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w")
        self.allowance_windows = []
        for column in range(2):
            window = ttk.Frame(allowance, style="Card.TFrame", padding=(9, 4))
            window.grid(row=1, column=column, sticky="nsew", padx=(0, 8) if not column else (8, 0), pady=4)
            label = ttk.Label(window, style="Next.TLabel", justify="left")
            label.pack(fill="x")
            label.bind("<Configure>", lambda event, widget=label: widget.configure(wraplength=event.width))
            self.allowance_windows.append(label)
        self.allowance_source = ttk.Label(allowance)
        self.allowance_source.grid(row=2, column=0, columnspan=2, sticky="ew")
        self.allowance_source.bind("<Configure>", lambda event: self.allowance_source.configure(
            wraplength=event.width))
        self.quota.trace_add("write", self.show_allowance)
        self.show_allowance()
        top = ttk.Notebook(self, height=158)
        top.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(0, 10))
        workforce = ttk.Frame(top, padding=12)
        top.add(workforce, text="Provider workforce")
        workforce.columnconfigure(0, weight=1)
        workforce.columnconfigure(3, weight=1)
        workforce.rowconfigure(1, weight=1)
        ttk.Label(workforce, text="Models and evidence", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(workforce, text="Refresh discovery", command=refresh_catalog,
                   state="normal" if refresh_catalog else "disabled").grid(row=0, column=1, sticky="e")
        self.workforce = ttk.Treeview(workforce, columns=("evidence", "value"), height=4)
        self.workforce.heading("#0", text="Provider / model")
        self.workforce.heading("evidence", text="Evidence")
        self.workforce.heading("value", text="Role / detail")
        self.workforce.column("#0", width=115, minwidth=90)
        self.workforce.column("evidence", width=115, minwidth=80)
        self.workforce.column("value", width=145, minwidth=100)
        self.workforce.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(6, 0))
        scroll = ttk.Scrollbar(workforce, orient="vertical", command=self.workforce.yview)
        scroll.grid(row=1, column=2, sticky="ns")
        self.workforce.configure(yscrollcommand=scroll.set)
        policy = ttk.Frame(workforce, padding=(12, 0, 0, 0))
        policy.grid(row=0, column=3, rowspan=2, sticky="nsew")
        policy.columnconfigure(0, weight=1)
        policy.rowconfigure(1, weight=1)
        ttk.Label(policy, text="Active routing rules", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        self.routing_text = tk.Text(policy, height=5, width=35, wrap="word", state="disabled",
                                    background="#101827", foreground="#e6e9f2", borderwidth=0,
                                    padx=8, pady=6)
        self.routing_text.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        policy_scroll = ttk.Scrollbar(policy, command=self.routing_text.yview)
        policy_scroll.grid(row=1, column=1, sticky="ns")
        self.routing_text.configure(yscrollcommand=policy_scroll.set)
        preferences = ttk.Frame(top)
        top.add(preferences, text="Supervisor & usage totals")
        top.bind("<<NotebookTabChanged>>", lambda _: top.configure(height=158 if top.index("current") == 0 else 176))
        preferences.columnconfigure(0, weight=1, uniform="preferences")
        preferences.columnconfigure(1, weight=1, uniform="preferences")
        routes = ttk.Frame(preferences, padding=12)
        routes.grid(row=0, column=0, sticky="nsew")
        ttk.Label(routes, text="Supervisor preference", style="Heading.TLabel").pack(anchor="w")
        ttk.Label(routes, textvariable=self.settings_error, wraplength=400).pack(anchor="w")
        self.build_supervisor(routes)

        summary = ttk.Frame(preferences, padding=12)
        summary.grid(row=0, column=1, sticky="nsew")
        ttk.Label(summary, text="Reported tokens · last 150 attempts", style="Heading.TLabel").pack(anchor="w")
        ttk.Label(summary, textvariable=self.totals, justify="left").pack(anchor="w", pady=(6, 0))
        self.adaptive_summary = BackgroundText(top, padding=6, text="Loading usage history…")
        top.add(self.adaptive_summary, text="Resource dashboard")

        panel = ttk.Frame(self, style="Card.TFrame", padding=10)
        panel.grid(row=2, column=0, columnspan=2, sticky="nsew")
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(1, weight=1)
        ttk.Label(panel, text="Recent attempts and routing decisions", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(panel, text="Refresh", command=self.refresh).grid(row=0, column=1, sticky="e")
        self.build_table(panel)
        detail_frame = ttk.Frame(panel)
        detail_frame.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        detail = tk.Text(detail_frame, height=3, width=40, wrap="word", state="disabled",
                         background="#101827", foreground="#e6e9f2", borderwidth=0)
        detail_scroll = ttk.Scrollbar(detail_frame, command=detail.yview)
        detail_scroll.pack(side="right", fill="y")
        detail.configure(yscrollcommand=detail_scroll.set)
        detail.pack(fill="x", expand=True)
        def update_detail(*_):
            detail.configure(state="normal")
            detail.delete("1.0", "end")
            detail.insert("1.0", self.detail.get())
            detail.configure(state="disabled")
        self.detail.trace_add("write", update_detail)
        self.open_button = ttk.Button(panel, text="Open task & attempt", command=self.open_selected)
        self.open_button.grid(row=3, column=1, sticky="se", padx=(8, 0))
        self.selection_changed()

    def show_allowance(self, *_):
        five_hour, weekly, source = self.quota.get().splitlines()
        for label, window in zip(self.allowance_windows, (five_hour, weekly)):
            label.configure(text=window.replace(" · resets ", "\nResets ", 1))
        self.allowance_source.configure(text=source)

    def build_supervisor(self, parent):
        self.supervisor_catalog = self.discovered.get("codex", ())
        try:
            selection = load_supervisor(self.app_root)
            status = ""
        except ModelSettingsError as error:
            selection = Supervisor()
            status = str(error)
        self.supervisor_status = tk.StringVar(self, status or self.supervisor_label(selection))
        self.saved_supervisor = selection
        self.supervisor_provider = tk.StringVar(self, PROVIDERS[selection.provider].label)
        self.supervisor_model = tk.StringVar(self, selection.model or "")
        ttk.Label(parent, textvariable=self.supervisor_status, wraplength=430).pack(anchor="w", pady=(8, 3))
        row = ttk.Frame(parent)
        row.pack(fill="x")
        ttk.Label(row, text="Provider").grid(row=0, column=0, sticky="w")
        ttk.Label(row, text="Model (blank for default)").grid(row=0, column=1, sticky="w", padx=4)
        providers = ttk.Combobox(row, textvariable=self.supervisor_provider, state="readonly", width=13,
                                 values=tuple(provider.label for provider in PROVIDERS.values()))
        providers.grid(row=1, column=0, sticky="ew")
        providers.bind("<<ComboboxSelected>>", lambda _: self.update_supervisor_choices(self.supervisor_catalog))
        self.supervisor_picker = ttk.Combobox(row, textvariable=self.supervisor_model, width=20)
        self.supervisor_picker.grid(row=1, column=1, sticky="ew", padx=4)
        ttk.Button(row, text="Save supervisor", command=self.save_supervisor).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(6, 0),
        )
        row.columnconfigure(1, weight=1)

    def build_header_selector(self, parent):
        self.header_model = tk.StringVar(self)
        self.header_picker = ttk.Combobox(parent, textvariable=self.header_model, width=29, state="readonly")
        self.header_picker.pack(side="left")
        self.header_picker.bind("<<ComboboxSelected>>", self.save_header_supervisor)
        self.update_header_choices()

    def update_header_choices(self):
        choices = {"Astra (Default)": Supervisor()}
        choices.update((model, Supervisor("codex", model)) for model in self.supervisor_catalog)
        for key, provider in PROVIDERS.items():
            if key != "codex":
                choices[f"{provider.label} (Default)"] = Supervisor(key)
        selection = self.saved_supervisor
        if selection not in choices.values():
            label = selection.model if selection.provider == "codex" else f"{PROVIDERS[selection.provider].label} · {selection.model}"
            choices[label] = selection
        self.header_choices = choices
        self.header_picker.configure(values=tuple(choices))
        self.header_model.set(next(label for label, choice in choices.items() if choice == selection))

    def save_header_supervisor(self, _event=None):
        selection = self.header_choices[self.header_model.get()]
        if not self.apply_supervisor(selection.provider, selection.model):
            self.update_header_choices()

    def update_supervisor_choices(self, catalog):
        self.supervisor_catalog = catalog
        choices = catalog if self.supervisor_provider.get() == PROVIDERS["codex"].label else ()
        self.supervisor_picker.configure(values=choices)
        if hasattr(self, "header_picker"):
            self.update_header_choices()

    def supervisor_label(self, selection):
        provider = PROVIDERS[selection.provider]
        return f"Supervisor: {provider.label} · {selection.selected_model(getattr(self, 'supervisor_catalog', ()))}"

    def save_supervisor(self):
        provider = next(key for key, value in PROVIDERS.items() if value.label == self.supervisor_provider.get())
        self.apply_supervisor(provider, self.supervisor_model.get().strip())

    def apply_supervisor(self, provider, model):
        try:
            selection = save_supervisor(self.app_root, provider, model)
        except (ValueError, OSError) as error:
            self.supervisor_status.set(str(error))
            return False
        self.saved_supervisor = selection
        self.supervisor_provider.set(PROVIDERS[selection.provider].label)
        self.supervisor_model.set(selection.model or "")
        self.update_supervisor_choices(self.supervisor_catalog)
        self.supervisor_status.set(self.supervisor_label(selection))
        self.refresh()
        self.event_generate("<<SupervisorSaved>>")
        return True

    def reload_supervisor(self):
        selection = load_supervisor(self.app_root)
        self.saved_supervisor = selection
        self.supervisor_provider.set(PROVIDERS[selection.provider].label)
        self.supervisor_model.set(selection.model or "")
        self.update_supervisor_choices(self.supervisor_catalog)
        self.supervisor_status.set(self.supervisor_label(selection))
        self.refresh()

    def update_discovery(self, provider, models):
        self.discovered[provider] = tuple(models)
        if provider == "codex":
            self.update_supervisor_choices(self.discovered[provider])
            self.supervisor_status.set(self.supervisor_label(self.saved_supervisor))
        self.refresh()

    def refresh_workforce(self, attempts):
        self.workforce.delete(*self.workforce.get_children())
        for key, provider in PROVIDERS.items():
            discovered = self.discovered.get(key)
            state = provider_availability(provider)
            discovery = (f"{len(discovered)} in catalog" if discovered else
                         "Discovery unavailable" if discovered is not None else "Discovery unchecked")
            group = self.workforce.insert("", "end", text=provider.label, open=key == self.saved_supervisor.provider,
                                          values=(state, discovery))
            if self.saved_supervisor.provider == key:
                model = self.saved_supervisor.selected_model(self.discovered.get(key) or ())
                self.workforce.insert(group, "end", text=model,
                                      values=("Configured preference" if self.saved_supervisor.model else "Automatic default",
                                              "Current supervisor"))
            if key == "codex":
                for role, model in zip(("Everyday worker", "Stronger worker"), self.worker_preferences):
                    self.workforce.insert(group, "end", text=model or "Automatic",
                                          values=("Configured preference" if model else "Catalog / CLI default", role))
            for model in discovered or ():
                self.workforce.insert(group, "end", text=model, values=("Discovered model", "Available in catalog"))
            reported = sorted({attempt["actual_model"] for attempt in attempts
                               if attempt["actual_model"] and attempt_provider(attempt)[0] == provider.label})
            for model in reported:
                self.workforce.insert(group, "end", text=model, values=("Reported by a run", "Historical evidence"))

    def build_table(self, panel):
        table = ttk.Frame(panel)
        table.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(8, 0))
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        columns = (
            ("provider", "Provider", 105),
            ("requested", "Requested model", 130),
            ("reported", "Reported model", 120),
            ("stage", "Stage", 100),
            ("status", "Status", 105),
            ("attempt", "Attempt", 64),
            ("task", "Task ID", 218),
            ("time", "Started (UTC)", 146),
            ("reason", "Selection reason", 160),
            ("input", "Input tokens", 90),
            ("output", "Output tokens", 94),
        )
        self.table = ttk.Treeview(
            table, columns=[key for key, _, _ in columns], show="headings", selectmode="browse",
        )
        for key, title, width in columns:
            self.table.heading(key, text=title)
            self.table.column(
                key, width=width, minwidth=width, stretch=False,
                anchor="e" if key in ("attempt", "input", "output") else "w",
            )
        self.table.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(table, orient="vertical", command=self.table.yview)
        horizontal = ttk.Scrollbar(table, orient="horizontal", command=self.table.xview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        self.table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.table.bind("<<TreeviewSelect>>", self.selection_changed)
        self.table.bind("<Double-1>", self.open_row)
        self.table.bind("<Return>", self.open_selected)

    def refresh(self):
        self.refresh_dashboard()
        try:
            policy = route_report(self.app_root, self.discovered.get("codex") or ())
        except (ValueError, OSError) as error:
            policy = f"Routing settings unavailable. {error}"
        self.routing_text.configure(state="normal")
        self.routing_text.delete("1.0", "end")
        self.routing_text.insert("1.0", policy)
        self.routing_text.configure(state="disabled")
        try:
            everyday, stronger = load_models(self.app_root)
        except ModelSettingsError as error:
            self.worker_preferences = (UNKNOWN, UNKNOWN)
            self.everyday.set(f"Everyday: {UNKNOWN}")
            self.stronger.set(f"Stronger: {UNKNOWN}")
            self.settings_error.set(str(error))
        else:
            self.worker_preferences = (everyday, stronger)
            self.everyday.set(f"Everyday: {everyday or CLI_DEFAULT}")
            self.stronger.set(f"Stronger: {stronger or 'Not configured'}")
            self.settings_error.set("")
        try:
            attempts = list_attempts(self.app_root, limit=150)
        except (OSError, sqlite3.Error) as error:
            self.detail.set(f"Could not refresh usage. {error}")
            return

        selected = self.table.selection()
        self.refresh_workforce(attempts)
        self.table.delete(*self.table.get_children())
        self.rows.clear()
        inputs, outputs = [], []
        missing = 0
        for attempt in attempts:
            tokens = attempt_tokens(attempt)
            if INPUT_TOKENS in tokens:
                inputs.append(tokens[INPUT_TOKENS])
            if OUTPUT_TOKENS in tokens:
                outputs.append(tokens[OUTPUT_TOKENS])
            if INPUT_TOKENS not in tokens or OUTPUT_TOKENS not in tokens:
                missing += 1
            row_id = f"{attempt['task_id']}:{attempt['number']}"
            self.rows[row_id] = attempt, tokens
            requested = requested_model_label(attempt)
            requested = {"CLI default": CLI_DEFAULT, "unknown": UNKNOWN}.get(requested, requested)
            self.table.insert("", "end", iid=row_id, values=(
                attempt_provider(attempt)[0], requested, attempt["actual_model"] or UNKNOWN,
                attempt["objective_stage"] or UNKNOWN, attempt["outcome"], attempt["number"], attempt["task_id"],
                attempt["started_at"][:19].replace("T", " "),
                attempt["model_reason"] or UNKNOWN, tokens.get(INPUT_TOKENS, UNKNOWN),
                tokens.get(OUTPUT_TOKENS, UNKNOWN),
            ))
        total_input = f"{sum(inputs):,}" if inputs else UNKNOWN
        total_output = f"{sum(outputs):,}" if outputs else UNKNOWN
        self.totals.set(
            f"Input tokens: {total_input}\nOutput tokens: {total_output}\n"
            f"Attempts missing input or output: {missing}"
        )
        if selected and selected[0] in self.rows:
            self.table.selection_set(selected[0])
            self.table.see(selected[0])
        elif self.rows:
            self.table.selection_set(next(iter(self.rows)))
        self.selection_changed()

    def refresh_dashboard(self):
        quota = self._quota_snapshot

        def report():
            behavior, warning = load_behavior_status(self.app_root)
            return dashboard_text(self.app_root, behavior, quota) + (f"\n\n{warning}" if warning else "")

        self.adaptive_summary.refresh(report)

    def refresh_quota(self):
        """Refresh the authoritative account windows off the Tk thread."""
        if self._quota_timer is not None:
            self.after_cancel(self._quota_timer)
            self._quota_timer = None
        if self._quota_loading:
            return
        self._quota_loading = True
        Thread(target=lambda: self._quota_updates.put(current_quota(refresh=True)), daemon=True).start()
        self._quota_after = self.after(100, self._poll_quota)

    def _poll_quota(self):
        self._quota_after = None
        try:
            snapshot = self._quota_updates.get_nowait()
        except Empty:
            if self.winfo_exists():
                self._quota_after = self.after(100, self._poll_quota)
            return
        self._quota_loading = False
        if self.winfo_exists():
            self._quota_snapshot = snapshot
            self.quota.set(quota_text(snapshot))
            self.refresh_dashboard()
            if self._quota_visible:
                self._quota_timer = self.after(60000, self.refresh_quota)

    def start_quota_polling(self):
        self._quota_visible = True
        self.refresh_quota()

    def stop_quota_polling(self):
        self._quota_visible = False
        if self._quota_timer is not None:
            self.after_cancel(self._quota_timer)
            self._quota_timer = None

    def destroy(self):
        self.stop_quota_polling()
        if self._quota_after is not None:
            self.after_cancel(self._quota_after)
            self._quota_after = None
        super().destroy()

    def selection_changed(self, _event=None):
        selected = self.table.selection()
        if not selected:
            self.detail.set("Select an attempt to see its usage details." if self.rows else "No saved attempts yet.")
            self.open_button.configure(state="disabled")
            return
        row = self.rows.get(selected[0])
        if row is None:
            return
        attempt, tokens = row
        try:
            decisions = call_decision_text(recent_call_details(self.app_root, attempt["task_id"], attempt["number"]))
        except (OSError, sqlite3.Error):
            decisions = "Per-call history is unavailable."
        self.detail.set(
            f"Attempt {attempt['number']} · {attempt['objective_stage'] or UNKNOWN} · {attempt_worker(attempt)}\n"
            f"Requested: {self.table.set(selected[0], 'requested')} · Reported: {attempt['actual_model'] or UNKNOWN}\n"
            f"Work route: {work_route_label(attempt['work_route'])}\n"
            f"Selection reason: {attempt['model_reason'] or UNKNOWN}\n"
            f"Input tokens: {tokens.get(INPUT_TOKENS, UNKNOWN)}  ·  Output tokens: {tokens.get(OUTPUT_TOKENS, UNKNOWN)}\n"
            f"Cached input tokens: {tokens.get('cached_input_tokens', UNKNOWN)}  ·  "
            f"Reasoning tokens: {tokens.get('reasoning_output_tokens', UNKNOWN)}\n"
            + (f"Cache write tokens: {tokens['cache_write_input_tokens']}\n"
               if "cache_write_input_tokens" in tokens else "") +
            f"Provider: {attempt_provider(attempt)[0]} · {attempt_provider(attempt)[1]}\n"
            f"Task {attempt['task_id']}"
            + (f"\nWorker invocations: {attempt['model_calls']}  ·  Prompt characters: {attempt['prompt_chars']}"
               if attempt["model_calls"] is not None else "")
            + ("\nIncludes reported image-generation usage; see attempt details for each call."
               if attempt["image_details"] else "")
            + (f"\n\nAttempt diagnostic · {attempt['diagnostic']}" if attempt["diagnostic"] else "")
            + (f"\n\n{decisions}" if decisions else "")
        )
        self.open_button.configure(state="normal")

    def open_row(self, event):
        row_id = self.table.identify_row(event.y)
        if row_id:
            self.table.selection_set(row_id)
            self.open_selected()

    def open_selected(self, _event=None):
        selected = self.table.selection()
        if selected:
            attempt, _ = self.rows[selected[0]]
            self.open_attempt(attempt["task_id"], attempt["number"])
