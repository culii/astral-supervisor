"""Settings cards, saved routing examples and transactional form actions."""

import tkinter as tk
from tkinter import ttk

from .codex_catalog import cached_models
from .effort import LABELS
from .preferences import Behavior
from .providers import PROVIDERS, provider_availability
from .savi_monitor import Policy
from .settings import execution_preview, load_configuration, save_execution


class SettingsPanel(ttk.Frame):
    def __init__(self, parent, app, changed, refresh_catalog, *, scroll_page):
        super().__init__(parent, style="App.TFrame")
        self.app, self.changed = app, changed
        self.provider = tk.StringVar(self)
        self.supervisor_model = tk.StringVar(self)
        self.everyday = tk.StringVar(self)
        self.stronger = tk.StringVar(self)
        self.effort = tk.StringVar(self)
        self.monitor_seconds = tk.StringVar(self)
        self.effective = tk.StringVar(self)
        self.message = tk.StringVar(self)
        self.provider_status = tk.StringVar(self)
        self.catalog_status = tk.StringVar(self)
        self.switches = {name: tk.BooleanVar(self) for name in (
            "automatic_workers", "prefer_savi", "conserve_usage", "advance_phases", "monitor_savi",
            "adaptive_execution", "automatic_recovery"
        )}
        self.pickers = {}
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        tabs = ttk.Notebook(self)
        tabs.grid(row=0, column=0, sticky="nsew")
        preferences = scroll_page(tabs)
        tabs.add(preferences, text="Execution preferences")
        form = preferences.body
        form.columnconfigure((0, 1), weight=1, uniform="settings")

        supervisor = self.card(form, 0, 0, "Supervisor and provider")
        self.description(supervisor, "Handles inspection and review. A focused Codex inspection may use the everyday model.")
        self.picker(supervisor, "Provider", self.provider, tuple(PROVIDERS))
        self.description(supervisor, textvariable=self.provider_status)
        self.picker(supervisor, "Model (blank for provider default)", self.supervisor_model)

        workers = self.card(form, 0, 1, "Codex worker models")
        self.description(workers, "Everyday covers edits and brief drafting. Stronger covers coordinated edits and CLI complex work.")
        self.everyday_picker = self.picker(workers, "Everyday worker", self.everyday)
        self.stronger_picker = self.picker(workers, "Stronger worker", self.stronger)
        self.description(workers, textvariable=self.catalog_status)
        ttk.Button(workers, text="Refresh available models", command=refresh_catalog).pack(anchor="w", pady=(4, 0))

        routing = self.card(form, 1, 0, "Worker routing")
        self.toggle(routing, "automatic_workers", "Automatically choose a worker")
        self.description(routing, "Routes by scope and task evidence. Turn off to use Astral unless you assign Savi. Explicit assignments and read-only limits take priority.")
        self.tie_toggle = self.toggle(routing, "prefer_savi", "Prefer Savi when equally suitable")
        self.description(routing, "Applies to shared capabilities such as visual polish. Substantial construction remains a Savi specialty.")

        reasoning = self.card(form, 1, 1, "Reasoning effort")
        self.picker(reasoning, "Codex effort preference", self.effort, ("Automatic", *LABELS.values()))
        self.description(reasoning, "Automatic adjusts to the work. Fixed effort is a preference. Astral uses levels advertised by the model and may lower effort to conserve allowance.")

        usage = self.card(form, 2, 0, "Usage conservation")
        self.toggle(usage, "conserve_usage", "Conserve subscription allowance")
        self.toggle(usage, "adaptive_execution", "Adaptive Codex execution")
        self.toggle(usage, "automatic_recovery", "Allow adaptive correction calls")
        self.description(usage, "Adaptive execution uses local history and both allowances. Fixed effort becomes a requirement. Conservation raises the reserve. Local repairs always run first in adaptive mode.")

        workflow = self.card(form, 2, 1, "Workflow automation")
        self.toggle(workflow, "advance_phases", "Advance authorized saved phases")
        self.description(workflow, "Automatically drafts a brief after preparation and starts the next eligible production pass. Otherwise reply Continue from the saved task. Review and approval requirements still apply.")

        monitoring = self.card(form, 3, 0, "Savi dev monitoring")
        self.toggle(monitoring, "monitor_savi", "Automatically check Spawn dev")
        self.description(monitoring, "Checks a linked world after you mark the handoff started. Manual Check dev stays available.")
        ttk.Label(monitoring, text="Polling interval in seconds").pack(anchor="w", pady=(5, 2))
        ttk.Spinbox(monitoring, textvariable=self.monitor_seconds, from_=30, to=900,
                    increment=30, width=10).pack(anchor="w")
        self.description(monitoring, f"30–900 seconds. Blank uses the current default of {Policy.configured().interval} seconds. An already scheduled check keeps its due time.")

        deployment = self.card(form, 3, 1, "Spawn dev deployment")
        self.description(deployment, "Astral automatically pushes eligible verified edits to the linked Spawn dev target. A local-only request skips deployment. Builders publish to live.")
        self.description(deployment, "New tasks and manually resumed phases read saved preferences at start. An active operation keeps its choices. Scheduled checks and later production passes read saved preferences again.")

        preview = ttk.Frame(tabs, style="Card.TFrame", padding=12)
        tabs.add(preview, text="Routing examples")
        body = tk.Text(preview, wrap="word", width=1, height=1, padx=10, pady=8,
                       background="#101827", foreground="#e6e9f2", borderwidth=0)
        scroll = ttk.Scrollbar(preview, command=body.yview)
        scroll.pack(side="right", fill="y")
        body.configure(yscrollcommand=scroll.set)
        body.pack(fill="both", expand=True)

        def show_examples(*_):
            body.configure(state="normal")
            body.delete("1.0", "end")
            body.insert("1.0", self.effective.get())
            body.configure(state="disabled")

        self.effective.trace_add("write", show_examples)
        actions = ttk.Frame(self, style="Card.TFrame", padding=(10, 8))
        actions.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self.save_button = ttk.Button(actions, text="Save changes", style="Submit.TButton", command=self.save)
        self.save_button.pack(side="left")
        ttk.Button(actions, text="Discard unsaved edits", command=self.discard).pack(side="left", padx=8)
        feedback = ttk.Frame(self, style="App.TFrame")
        feedback.grid(row=2, column=0, sticky="ew")
        self.description(feedback, textvariable=self.message)
        self.provider.trace_add("write", lambda *_: self.refresh_choices())
        self.switches["automatic_workers"].trace_add("write", lambda *_: self.update_tie_control())
        self.discard()

    def card(self, parent, row, column, title):
        frame = ttk.Frame(parent, style="Card.TFrame", padding=12)
        frame.grid(row=row, column=column, sticky="nsew", padx=(0, 5) if not column else (5, 0), pady=5)
        ttk.Label(frame, text=title, style="Heading.TLabel").pack(anchor="w", pady=(0, 4))
        return frame

    def description(self, parent, text="", **options):
        label = ttk.Label(parent, text=text, style="Muted.TLabel", wraplength=245, justify="left", **options)
        label.pack(fill="x", pady=(3, 2))
        label.bind("<Configure>", lambda event: label.configure(wraplength=max(1, event.width)))

    def picker(self, parent, label, variable, choices=None):
        ttk.Label(parent, text=label).pack(anchor="w", pady=(5, 2))
        picker = ttk.Combobox(parent, textvariable=variable, values=choices or (),
                              state="readonly" if choices else "normal", width=18)
        picker.pack(fill="x")
        self.pickers[str(variable)] = picker
        return picker

    def toggle(self, parent, key, label):
        toggle = ttk.Checkbutton(parent, text=label, variable=self.switches[key])
        toggle.pack(anchor="w", pady=(3, 0))
        return toggle

    def update_tie_control(self):
        self.tie_toggle.state(["!disabled" if self.switches["automatic_workers"].get() else "disabled"])

    def refresh(self):
        self.refresh_choices()
        try:
            saved = load_configuration(self.app)
        except (OSError, ValueError) as error:
            self.effective.set(f"Could not read saved settings. {error}")
            self.message.set(self.effective.get())
            return None
        supervisor, models, behavior = saved
        self.effective.set(execution_preview(supervisor, models, cached_models(), behavior))
        return saved

    def refresh_choices(self):
        models = cached_models()
        provider = PROVIDERS.get(self.provider.get())
        self.provider_status.set(provider_availability(provider) if provider else "")
        for variable in (self.supervisor_model, self.everyday, self.stronger):
            choices = models if variable is not self.supervisor_model or self.provider.get() == "codex" else ()
            self.pickers[str(variable)].configure(values=tuple(dict.fromkeys(("", *choices, variable.get()))))
        self.catalog_status.set(f"{len(models)} discovered Codex models. Blank clears a preference."
                                if models else "Discovery unchecked or unavailable. Enter a known model ID or leave blank.")

    def discard(self):
        saved = self.refresh()
        if not saved:
            return
        supervisor, models, behavior = saved
        self.provider.set(supervisor.provider)
        self.supervisor_model.set(supervisor.model or "")
        self.everyday.set(models[0] or "")
        self.stronger.set(models[1] or "")
        for key, variable in self.switches.items():
            variable.set(getattr(behavior, key))
        self.effort.set("Automatic" if behavior.effort == "auto" else LABELS[behavior.effort])
        self.monitor_seconds.set(behavior.monitor_seconds if behavior.monitor_seconds is not None else "")
        self.refresh_choices()
        self.message.set("Showing saved preferences.")

    def supervisor_changed(self):
        saved = self.refresh()
        if saved:
            self.provider.set(saved[0].provider)
            self.supervisor_model.set(saved[0].model or "")
            self.refresh_choices()

    def save(self):
        try:
            seconds = self.monitor_seconds.get().strip()
            if seconds and not seconds.isdecimal():
                raise ValueError("Enter a whole number of seconds or leave the field blank.")
            effort = {label: key for key, label in LABELS.items()}
            behavior = Behavior(**{key: variable.get() for key, variable in self.switches.items()},
                                effort="auto" if self.effort.get() == "Automatic" else effort.get(self.effort.get()),
                                monitor_seconds=int(seconds) if seconds else None)
            save_execution(self.app, self.provider.get(), self.supervisor_model.get(),
                           self.everyday.get(), self.stronger.get(), behavior=behavior)
        except (OSError, ValueError) as error:
            self.refresh()
            self.message.set(f"Could not save settings. {error}")
            return
        self.changed()
        self.discard()
        self.message.set("Saved. New operations use these preferences.")
