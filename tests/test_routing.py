import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from astral.routing import direct_execution, route_report
from astral.savi import savi_route
from astral.settings import save_execution


class RoutingTests(unittest.TestCase):
    def test_explicit_execution_wins_with_a_linked_spawn_world(self):
        for request in (
            "Do this yourself, not a Savi brief.",
            "Please build the parkour yourself.",
            "I want Astral to fix the jump distances.",
            "Use Codex to build the game.",
            "Don't give me a prompt for Savi, do the work.",
            "Do not use Savi for this task.",
            "Implement the garden instead of Savi.",
            "Astral should handle the world changes.",
            "Continue, but do this yourself rather than Savi.",
        ):
            with self.subTest(request=request):
                self.assertTrue(direct_execution(request))
                self.assertIsNone(savi_route(request, "@example/game"))

    def test_savi_requests_and_automatic_builds_still_use_savi(self):
        for request in (
            "Create a brief for Savi to build a garden.",
            "Make a brief for Savi yourself, with a reference image.",
            "Add a parkour route with varied jumps.",
            "I want you to build a garden in this world.",
            'Prepare a Savi brief with the sign text "do this yourself".',
        ):
            with self.subTest(request=request):
                self.assertFalse(direct_execution(request))
                self.assertIsNotNone(savi_route(request, "@example/game"))

    def test_report_resolves_preferences_without_discovery_or_inference(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            catalog = ("gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-luna", "gpt-6.1-terra")
            with patch("astral.providers.run_codex", side_effect=AssertionError("No inference")):
                report = route_report(app, catalog)
                self.assertIn("Codex · gpt-6.2-astra", report)
                self.assertIn("Codex · gpt-6-luna", report)
                self.assertIn("Codex · gpt-6.2-sol", report)
                self.assertIn("Codex · gpt-6.1-terra", report)
                self.assertIn("Codex CLI default", route_report(app))
                save_execution(app, "codex", "custom-supervisor", "custom-worker", "custom-strong")
                report = route_report(app, catalog)
                for model in ("custom-supervisor", "custom-worker", "custom-strong"):
                    self.assertIn(model, report)
                self.assertIn("Retry normally reuses", report)
