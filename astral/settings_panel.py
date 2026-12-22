"""Settings cards, saved routing examples and transactional form actions."""

import tkinter as tk
from tkinter import ttk

from .background_text import BackgroundText
from .codex_catalog import cached_catalog, cached_models
from .effort import LABELS
from .models import model_id
from .preferences import AdaptiveOptions, Behavior, MAX_RESERVE, PROFILE_DESCRIPTIONS, load_behavior_status
from .providers import PROVIDERS, provider_availability, validate_supervisor
from .quota import cached_quota
from .resource_management import PREVIEW_STAGES, QUOTA_SCENARIOS, preview_decision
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
            "adaptive_execution"
        )}
        self.profile = tk.StringVar(self, "Balanced")
        self.profile_help = tk.StringVar(self)
        self.five_hour = tk.StringVar(self)
        self.weekly = tk.StringVar(self)
        self.ceiling = tk.StringVar(self)
        self.recoveries = tk.StringVar(self)
        self.model_selection = tk.StringVar(self)
        self.escalation = tk.BooleanVar(self)
        self.custom_widgets = []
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
        self.description(reasoning, "Automatic adjusts to the work. Adaptive mode requires the chosen fixed effort. "
                         "Legacy mode may lower it to conserve allowance. Both use model-supported levels.")

        usage = self.card(form, 2, 0, "Usage conservation")
        self.toggle(usage, "conserve_usage", "Conserve subscription allowance in Legacy mode")
        self.description(usage, "Adaptive profiles set their own reserves in Adaptive resources.")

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

        adaptive = scroll_page(tabs)
        tabs.add(adaptive, text="Adaptive resources")
        adaptive.body.columnconfigure((0, 1), weight=1, uniform="adaptive")
        profile = self.card(adaptive.body, 0, 0, "Resource management")
        self.toggle(profile, "adaptive_execution", "Use adaptive Codex management")
        self.description(profile, "Turn off and save to use Legacy for new work. Adaptive management uses both allowance windows and validated local history.")
        self.profile_picker = self.picker(profile, "Management profile", self.profile,
                                          tuple(name.title() for name in PROFILE_DESCRIPTIONS))
        self.description(profile, textvariable=self.profile_help)
        self.description(profile, "Use Decision preview to compare these settings with the Legacy route.")
        custom = self.card(adaptive.body, 0, 1, "Custom controls")
        for label, variable in (("5-hour reserve (%)", self.five_hour), ("Weekly reserve (%)", self.weekly)):
            ttk.Label(custom, text=label).pack(anchor="w", pady=(5, 2))
            field = ttk.Spinbox(custom, textvariable=variable, from_=0, to=MAX_RESERVE, width=10)
            field.pack(anchor="w")
            self.custom_widgets.append((field, "normal"))
        self.custom_widgets.extend([
            (self.picker(custom, "Maximum automatic effort", self.ceiling, tuple(LABELS.values())), "readonly"),
            (self.picker(custom, "Automatic corrections per eligible failure", self.recoveries, ("0", "1")), "readonly"),
            (self.picker(custom, "Worker model selection", self.model_selection,
                         ("Use configured models", "Choose automatically")), "readonly"),
        ])
        self.description(custom, "Automatic selection can switch worker models. Explicit model overrides still apply.")
        escalation = ttk.Checkbutton(custom, text="Allow effort above the scope default", variable=self.escalation)
        escalation.pack(anchor="w", pady=(7, 0))
        self.custom_widgets.append((escalation, "normal"))

        simulator = ttk.Frame(tabs, style="Card.TFrame", padding=12)
        tabs.add(simulator, text="Decision preview")
        self.preview_stage = tk.StringVar(self, "Inspect")
        self.preview_quota = tk.StringVar(self, QUOTA_SCENARIOS[0])
        self.preview_request = tk.StringVar(self, "Inspect the menu layout for a duplicated heading.")
        self.description(simulator, "Compare routes locally with zero model calls or allowance reservations.")
        options = ttk.Frame(simulator, style="Card.TFrame")
        options.pack(fill="x")
        for label, variable, choices in (("Operation", self.preview_stage, PREVIEW_STAGES),
                                         ("Allowance scenario", self.preview_quota, QUOTA_SCENARIOS)):
            cell = ttk.Frame(options)
            cell.pack(side="left", fill="x", expand=True, padx=(0, 8))
            self.picker(cell, label, variable, tuple(choices))
        ttk.Label(simulator, text="Sample request").pack(anchor="w", pady=(5, 2))
        ttk.Entry(simulator, textvariable=self.preview_request).pack(fill="x")
        ttk.Button(simulator, text="Preview decision", command=self.simulate).pack(anchor="w", pady=7)
        self.simulation = BackgroundText(simulator, text="Uses your current form values and cached discovery.")
        self.simulation.pack(fill="both", expand=True)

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
        self.switches["adaptive_execution"].trace_add("write", self.update_profile_controls)
        self.profile.trace_add("write", self.update_profile_controls)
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

    def update_profile_controls(self, *_):
        enabled = self.switches["adaptive_execution"].get()
        self.profile_picker.configure(state="readonly" if enabled else "disabled")
        profile = self.profile.get().lower()
        self.profile_help.set(PROFILE_DESCRIPTIONS.get(profile, ""))
        for widget, state in self.custom_widgets:
            widget.configure(state=state if enabled and profile == "custom" else "disabled")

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
        self.profile.set(behavior.profile.title())
        custom = behavior.adaptive_options if behavior.profile == "custom" else behavior.adaptive_custom
        self.five_hour.set(str(custom.five_hour_reserve))
        self.weekly.set(str(custom.weekly_reserve))
        self.ceiling.set(LABELS[custom.max_effort])
        self.recoveries.set(str(custom.recovery_limit))
        self.model_selection.set("Use configured models" if custom.model_selection == "configured" else "Choose automatically")
        self.escalation.set(custom.automatic_escalation)
        self.refresh_choices()
        self.message.set(load_behavior_status(self.app)[1] or "Showing saved preferences.")

    def supervisor_changed(self):
        saved = self.refresh()
        if saved:
            self.provider.set(saved[0].provider)
            self.supervisor_model.set(saved[0].model or "")
            self.refresh_choices()

    def form_behavior(self):
        seconds = self.monitor_seconds.get().strip()
        if seconds and not seconds.isdecimal():
            raise ValueError("Enter a whole number of seconds or leave the field blank.")
        effort = {label: key for key, label in LABELS.items()}
        saved, _ = load_behavior_status(self.app)
        custom = saved.adaptive_options if saved.profile == "custom" else saved.adaptive_custom
        profile = self.profile.get().lower()
        if profile == "custom" and self.switches["adaptive_execution"].get():
            reserves = tuple(variable.get().strip() for variable in (self.five_hour, self.weekly))
            if any(not value.isdecimal() or len(value) > 2 for value in reserves):
                raise ValueError(f"Enter a whole number from 0 to {MAX_RESERVE} for each reserve.")
            custom = AdaptiveOptions(*(int(value) for value in reserves), max_effort=effort.get(self.ceiling.get()),
                                     recovery_limit=int(self.recoveries.get()),
                                     model_selection=("configured" if self.model_selection.get() == "Use configured models"
                                                      else "automatic"), automatic_escalation=self.escalation.get())
        return Behavior(**{key: variable.get() for key, variable in self.switches.items()},
                        effort="auto" if self.effort.get() == "Automatic" else effort.get(self.effort.get()),
                        monitor_seconds=int(seconds) if seconds else None, automatic_recovery=saved.automatic_recovery,
                        adaptive_profile=profile, adaptive_custom=custom).validated()

    def simulate(self):
        try:
            behavior = self.form_behavior()
            supervisor = validate_supervisor(self.provider.get(), self.supervisor_model.get().strip())
            models = tuple(model_id(value) if value else None
                           for value in (self.everyday.get().strip(), self.stronger.get().strip()))
            request = self.preview_request.get().strip()
            if not request:
                raise ValueError("Enter a sample request to preview.")
        except (OSError, ValueError) as error:
            self.simulation.set_text(str(error))
            return
        stage, scenario = self.preview_stage.get(), self.preview_quota.get()
        quota = cached_quota()
        self.simulation.set_text("Preparing local preview…")
        self.simulation.refresh(lambda: preview_decision(self.app, (supervisor, models, behavior), cached_catalog(),
                                                         quota, request=request, stage=stage, scenario=scenario))

    def save(self):
        try:
            behavior = self.form_behavior()
            save_execution(self.app, self.provider.get(), self.supervisor_model.get(),
                           self.everyday.get(), self.stronger.get(), behavior=behavior)
        except (OSError, ValueError) as error:
            self.refresh()
            self.message.set(f"Could not save settings. {error}")
            return
        self.changed()
        self.discard()
        self.message.set("Saved. New operations use these preferences.")
