import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astral.edit import git
from astral.objectives import objective
from astral.replay import continue_task, replay_task
from astral.routing import choose_work_route
from astral.runner import ProcessResult
from astral.tasks import get_task


class WorkRouteTests(unittest.TestCase):
    def test_capability_matrix_across_projects_and_explicit_choices(self):
        matrix = [
            ('Fix the burst overlap in fxs.js', 'direct'),
            ('Debug the login crash', 'direct'),
            ('Verify the result Savi built', 'read_only'),
            ('How do I use Savi for game design?', 'read_only'),
            ('Integrate the API and test the code', 'direct'),
            ('Build a forest level with terrain and game art', 'savi'),
            ('Design an elaborate boss arena', 'savi'),
            ('Design a new game level in trail.yml', 'savi'),
            ('Create a Zen garden reference and matching props', 'savi'),
            ('Use Astral to build the whole world yourself', 'direct'),
            ('Use Savi to debug the login crash', 'savi'),
            ('Fix the crash in loader.py and build a forest level', 'mixed'),
            ('Inspect the project then Savi build a forest level', 'mixed'),
            ('Savi build the level; Astral verify the integration', 'mixed'),
            ('Astral fix the API, Savi build the arena', 'mixed'),
            ('Use Savi for everything including debugging and game art', 'savi'),
            ('Prefer Savi most of the time; debug the login crash', 'direct'),
        ]
        for context in (None, '@owner/world'):
            for request, expected in matrix:
                with self.subTest(context=context, request=request):
                    self.assertEqual(choose_work_route(request, context).mode, expected)
        # Routing has no counters or model calls; previous Savi choices cannot impose a quota.
        before = choose_work_route('Debug the login crash')
        for _ in range(20):
            choose_work_route('Build a forest level')
        self.assertEqual(choose_work_route('Debug the login crash'), before)

    def test_existing_verifier_wins_over_preference_but_not_an_explicit_worker(self):
        self.assertEqual(choose_work_route('Vary the parkour gaps', bounded_edit=True).mode, 'direct')
        self.assertEqual(choose_work_route('Use Savi to vary the parkour gaps', bounded_edit=True).mode, 'savi')


class MixedWorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name).resolve()
        self.repo = self.app / 'project'
        self.repo.mkdir()
        self.source = self.repo / 'loader.py'
        self.source.write_text('def load():\n    raise RuntimeError("fixture crash")\n')
        git(self.repo, 'init')
        git(self.repo, 'add', '.')
        git(self.repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            '-c', 'commit.gpgsign=false', 'commit', '-m', 'Initial')
        self.writer_calls = []

    def writer(self, root, prompt, output, timeout, **kwargs):
        self.writer_calls.append(prompt)
        output.write_text(json.dumps({'prompts': ['Build the forest level. Keep the fixed loader intact. Check navigation in Player Mode.']}))
        return ProcessResult(0, actual_model='fixture-drafter')

    def test_code_preparation_and_verification_precede_scoped_handoff_same_id(self):
        request = 'Fix the crash in loader.py and build a forest level'
        calls = []
        def worker(root, prompt, output, timeout, **kwargs):
            stage = prompt.split()[0]
            calls.append(stage)
            self.assertIn('scope is ONLY Astral', prompt) if stage == 'Inspect' else None
            data = dict(findings='Loader preparation', affected_files=['loader.py'], remaining_work=[], proposed_checks=['python syntax'])
            if stage == 'Inspect':
                data['edit_plan'] = dict(path='loader.py', replacements=[dict(before='raise RuntimeError("fixture crash")', after='return 1')])
                data['post_build_checks'] = ['Astral must check level integration after Savi builds it.']
            else:
                self.source.write_text('def load():\n    return 1\n')
            output.write_text(json.dumps(data))
            return ProcessResult(0)
        task = objective(self.app, self.repo, request, runner=worker, savi_writer=self.writer)
        saved = get_task(Path(self.app), task)
        self.assertEqual(saved.task['prompt'], request)
        self.assertEqual(calls, ['Inspect', 'Edit'])
        self.assertEqual([a['objective_stage'] for a in saved.attempts], ['Inspect', 'Edit', 'Savi handoff'])
        self.assertIn('Python syntax', saved.attempts[1]['diagnostic'])
        self.assertIn('return 1', saved.attempts[1]['diff'])
        self.assertEqual(saved.attempts[-1]['request_text'], 'build a forest level')
        self.assertIn('"objective": "build a forest level"', self.writer_calls[0])
        self.assertIn('Exclude this assignment from all Savi prompts: Fix the crash in loader.py', self.writer_calls[0])
        self.assertIn('Python syntax', self.writer_calls[0])
        self.assertIn('Astral must check level integration', self.writer_calls[0])
        self.assertEqual(saved.attempts[-1]['outcome'], 'handoff_recommended')
        self.assertEqual(saved.attempts[-1]['verification'], 'not run')
        self.assertIn("Delivery is unconfirmed; Savi's result has not been verified", saved.attempts[-1]['diagnostic'])
        self.assertTrue(all(json.loads(a['work_route'])['mode'] == 'mixed' for a in saved.attempts))
        original = dict(saved.attempts[-1])
        replay_task(self.app, task, objective_runner=self.fail, savi_writer=self.writer)
        again = get_task(self.app, task)
        self.assertEqual(dict(again.attempts[-2]), original)
        self.assertEqual(again.attempts[-1]['request_text'], 'build a forest level')
        self.assertEqual(json.loads(again.attempts[-1]['work_route'])['mode'], 'mixed')

    def test_readonly_preparation_preserves_pending_post_build_checks(self):
        def worker(root, prompt, output, timeout, **kwargs):
            output.write_text(json.dumps(dict(findings='Existing loader interface checked.', affected_files=['loader.py'],
                remaining_work=[], proposed_checks=[], preparation_ready=True,
                post_build_checks=['Astral must verify the new level integrates after Savi builds it.'])))
            return ProcessResult(0)
        task = objective(self.app, self.repo, 'Inspect the project then Savi build a forest level',
                         runner=worker, savi_writer=self.writer)
        saved = get_task(Path(self.app), task)
        self.assertEqual(saved.attempts[0]['outcome'], 'preparation_complete')
        self.assertIn('Savi build not performed or verified', saved.attempts[0]['verification'])
        self.assertEqual(saved.attempts[-1]['outcome'], 'handoff_recommended')
        self.assertIn('Astral must verify the new level', self.writer_calls[0])
        self.assertEqual(git(self.repo, 'status', '--porcelain'), b'')

    def test_failed_preparation_stops_before_any_savi_brief(self):
        def worker(*args, **kwargs):
            return ProcessResult(1, tool_failure='Codex reported a sandbox startup failure.')
        task = objective(self.app, self.repo, 'Fix the crash in loader.py and build a forest level', runner=worker,
                         savi_writer=self.fail)
        saved = get_task(self.app, task)
        self.assertEqual(len(saved.attempts), 1)
        self.assertEqual(saved.attempts[-1]['outcome'], 'blocked')
        self.assertEqual(json.loads(saved.attempts[-1]['work_route'])['mode'], 'mixed')

    def test_local_project_does_not_inherit_an_unrelated_last_linked_world(self):
        with patch('astral.savi.saved_worlds', return_value={'@unrelated/game'}):
            task = objective(self.app, self.repo, 'Use Savi to build a forest level', runner=self.fail, savi_writer=self.writer)
        saved = get_task(self.app, task).attempts[-1]
        self.assertIsNone(saved['savi_world'])
        self.assertEqual(json.loads(saved['work_route'])['mode'], 'savi')
        self.assertIn('Confirm the target world', self.writer_calls[0])

    def test_failed_code_verification_does_not_hand_unfinished_work_to_savi(self):
        def worker(root, prompt, output, timeout, **kwargs):
            data = dict(findings='Preparation report', affected_files=['loader.py'], remaining_work=[], proposed_checks=[])
            if prompt.startswith('Inspect'):
                data['edit_plan'] = dict(path='loader.py', replacements=[dict(before='raise RuntimeError("fixture crash")', after='return 1')])
            output.write_text(json.dumps(data))
            return ProcessResult(0)
        task = objective(self.app, self.repo, 'Fix the crash in loader.py and build a forest level', runner=worker, savi_writer=self.fail)
        saved = get_task(self.app, task)
        self.assertEqual(saved.attempts[-1]['verification'], 'failed')
        self.assertEqual(len(saved.attempts), 2)
        self.assertEqual(saved.attempts[-1]['objective_stage'], 'Edit')

    def test_explicit_worker_override_in_review_feedback_wins(self):
        from test_feedback import seed_review
        seed_review(self.app, self.repo)
        continue_task(self.app, 'review', 'Use Savi to build the forest level.', expected_attempt=1,
                      runner=self.fail, savi_writer=self.writer)
        saved = get_task(self.app, 'review')
        self.assertEqual(saved.task['prompt'], 'Improve the README.')
        self.assertEqual(saved.attempts[-1]['objective_stage'], 'Savi handoff')
        self.assertEqual(json.loads(saved.attempts[-1]['work_route'])['mode'], 'savi')
        self.assertEqual(saved.attempts[-1]['user_feedback'], 'Use Savi to build the forest level.')
        self.assertEqual(saved.attempts[-1]['outcome'], 'handoff_recommended')
        replay_task(self.app, 'review', objective_runner=self.fail, savi_writer=self.writer)
        retried = get_task(self.app, 'review').attempts[-1]
        self.assertIn('Use Savi to build the forest level.', retried['request_text'])

    def test_inspection_refines_ambiguous_scope_without_an_extra_planning_call(self):
        calls = []
        def worker(root, prompt, output, timeout, **kwargs):
            stage = prompt.split()[0]
            calls.append(stage)
            data = dict(findings='Loader checked', affected_files=['loader.py'], remaining_work=[], proposed_checks=['python syntax'])
            if stage == 'Inspect':
                data['work_split'] = dict(direct_scope='Fix the loader crash in loader.py', savi_scope='Build the forest level',
                                          reason='Existing loader needs a code fix; terrain construction belongs to Savi.')
                data['edit_plan'] = dict(path='loader.py', replacements=[dict(before='raise RuntimeError("fixture crash")', after='return 1')])
            else:
                self.source.write_text('def load():\n    return 1\n')
            output.write_text(json.dumps(data))
            return ProcessResult(0)
        request = 'Improve terrain-loading performance with a new forest level'
        self.assertEqual(choose_work_route(request).mode, 'direct')
        task = objective(self.app, self.repo, request, runner=worker, savi_writer=self.writer)
        saved = get_task(self.app, task)
        self.assertEqual(calls, ['Inspect', 'Edit'])
        self.assertEqual(saved.task['prompt'], request)
        self.assertEqual(saved.attempts[-1]['request_text'], 'Build the forest level')
        self.assertIn('Inspection refined routing', json.loads(saved.attempts[0]['work_route'])['reason'])
        self.assertEqual(saved.attempts[-1]['outcome'], 'handoff_recommended')

    def test_inspection_cannot_override_explicit_astral_choice(self):
        def worker(root, prompt, output, timeout, **kwargs):
            data = dict(findings='Loader report', affected_files=['loader.py'], remaining_work=['Build the requested level'], proposed_checks=[])
            if prompt.startswith('Inspect'):
                data['work_split'] = dict(direct_scope='Fix loader', savi_scope='Build level', reason='Prefer Savi')
                data['edit_plan'] = dict(path='loader.py', replacements=[dict(before='raise RuntimeError("fixture crash")', after='return 1')])
            elif prompt.startswith('Edit'):
                self.source.write_text('def load():\n    return 1\n')
            output.write_text(json.dumps(data))
            return ProcessResult(0)
        task = objective(self.app, self.repo, 'Use Astral to fix the loader and build the level yourself', runner=worker, savi_writer=self.fail)
        saved = get_task(self.app, task)
        self.assertTrue(all(json.loads(a['work_route'])['mode'] == 'direct' for a in saved.attempts))
        self.assertNotEqual(saved.attempts[-1]['objective_stage'], 'Savi handoff')

    def test_requested_savi_result_verification_runs_local_checks_without_claiming_build_completion(self):
        def worker(root, prompt, output, timeout, **kwargs):
            self.assertEqual(kwargs['sandbox'], 'read-only')
            self.assertIn('This request is result verification', prompt)
            output.write_text(json.dumps(dict(findings='Result inspected', affected_files=['loader.py'],
                remaining_work=[], proposed_checks=['Player Mode: walk through the level'])))
            return ProcessResult(0)
        task = objective(self.app, self.repo, 'Verify the result Savi built', runner=worker, savi_writer=self.fail)
        saved = get_task(self.app, task).attempts[-1]
        self.assertIn('Python syntax', saved['diagnostic'])
        self.assertIn('Player Mode', saved['diagnostic'])
        self.assertNotIn('executable single-file patch', saved['diagnostic'])
        self.assertEqual(saved['outcome'], 'needs_review')
        self.assertIn('acceptance not confirmed', saved['verification'])
