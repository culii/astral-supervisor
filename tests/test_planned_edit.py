"""Exercise the actual Codex runner with a fake process and disposable Spawn repo."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from astral.edit import git
from astral.objectives import objective
from astral.planned_edit import syntax_checks
from astral.replay import continue_task
from astral.tasks import get_task


FAKE_CODEX = r'''
import json
from pathlib import Path
import sys

mode, *args = sys.argv[1:]
prompt = sys.stdin.read() if args[-1] == '-' else args[-1]
stage = prompt.split()[0]
permission = args[args.index('--sandbox') + 1]
assert permission == ('workspace-write' if stage == 'Edit' else 'read-only')
output = Path(args[args.index('--output-last-message') + 1])
model = args[args.index('--model') + 1]
before = 'ordinary: absorption !== lastAbsorption'
after = before + ' && !transitioning'
result = dict(findings='Checked the effect transition', affected_files=['effects.js'],
              remaining_work=[], proposed_checks=[])
if mode == 'runtime':
    print(json.dumps(dict(type='item.completed', item=dict(type='command_execution', exit_code=-1,
        status='failed', aggregated_output='Failed to create unified exec process: app runtime provisioning service is unavailable; refusing helper fallback'))))
    print(json.dumps(dict(type='error', message='approval request failed')))
    output.write_text(json.dumps(result))
    sys.exit(0)
if stage == 'Inspect':
    assert 'next Edit worker runs with workspace-write' in prompt
    assert 'read-only permission is intentional' in prompt
    if mode == 'question':
        result['clarification_question'] = 'Should ordinary effects remain on later absorptions?'
    else:
        result['edit_plan'] = dict(path='../escape.js' if mode == 'escape' else 'effects.js',
            replacements=[dict(before='not in this file' if mode == 'stale' else before,
                               after='ordinary: (' if mode == 'syntax' else after)])
        result['proposed_checks'] = ['javascript syntax', 'Player Mode: threshold and following absorption']
elif stage == 'Edit':
    assert 'implementation stage with workspace-write' in prompt
    assert 'Apply exactly this validated inspection patch' in prompt
    assert 'Inspection is intentionally read-only' not in prompt
    if mode == 'blocked':
        print(json.dumps(dict(type='turn.failed', error=dict(code='sandbox_startup_failed'))))
        sys.exit(1)
    if mode != 'unchanged':
        target = Path('effects.js')
        target.write_text(target.read_text().replace(before, 'ordinary: (' if mode == 'syntax' else after))
    if mode == 'unexpected':
        Path('unexpected.txt').write_text('preserve this evidence')
output.write_text(json.dumps(result))
print(json.dumps(dict(type='turn.completed', model=model, usage=dict(input_tokens=10, output_tokens=0))))
'''


@unittest.skipUnless(shutil.which('node'), 'Node.js is required for JavaScript syntax checks')
class PlannedEditTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name).resolve()
        self.repo = self.app / '.astral/worlds/owner/world'
        self.repo.mkdir(parents=True)
        self.source = self.repo / 'effects.js'
        self.source.write_text('export function burst(absorption, transitioning, lastAbsorption) {\n'
                               '  return { last: absorption, ordinary: absorption !== lastAbsorption };\n}\n')
        (self.repo / 'AGENTS.md').write_text('Read spawn ref before writing.')
        git(self.repo, 'init')
        git(self.repo, 'remote', 'add', 'origin', 'https://git.spawn.co/@owner/world.git')
        git(self.repo, 'add', '.')
        git(self.repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            '-c', 'commit.gpgsign=false', 'commit', '-m', 'Initial effect')
        self.head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        script = self.app / 'fake_codex.py'
        script.write_text(FAKE_CODEX)
        self.mode = 'success'
        self.commands = []
        original = subprocess.Popen
        def launch(command, **kwargs):
            if command[0] == sys.executable:
                self.commands.append(command)
                command = [sys.executable, str(script), self.mode, *command[1:]]
            return original(command, **kwargs)
        self.enterContext(patch('astral.runner.resolve_codex', return_value=sys.executable))
        self.enterContext(patch('astral.providers.resolve_codex', return_value=sys.executable))
        self.enterContext(patch('astral.objectives.current_quota', return_value=None))
        self.enterContext(patch('astral.effort.supported_efforts', return_value=()))
        self.enterContext(patch('astral.runner.subprocess.Popen', side_effect=launch))
        self.enterContext(patch('astral.objectives.available_models', return_value=('gpt-6.2-astra', 'gpt-6-luna')))
        self.enterContext(patch('astral.objectives.refresh_world', return_value='Spawn dev verified for @owner/world.'))
        self.enterContext(patch('astral.spawn_layout.fetch_reference', return_value='Complete reference fixture'))
        self.push = self.enterContext(patch('astral.objectives.send_to_dev',
            return_value=f'Spawn dev updated to {self.head[:12]}. https://www.spawn.co/@owner/world@dev'))

    def submit(self):
        return objective(self.app, self.repo, 'Astral, inspect and fix the burst overlap yourself.')

    def test_natural_objective_reaches_writable_edit_checks_and_dev_without_literal_user_patch(self):
        task = self.submit()
        saved = get_task(Path(self.app), task)
        self.assertEqual([row['objective_stage'] for row in saved.attempts], ['Inspect', 'Edit'])
        permissions = [cmd[cmd.index('--sandbox') + 1] for cmd in self.commands]
        self.assertEqual(permissions, ['read-only', 'workspace-write'])
        self.assertIn('&& !transitioning', self.source.read_text())
        self.assertIn('JavaScript syntax', saved.attempts[1]['diagnostic'])
        self.assertIn('ordinary: absorption !== lastAbsorption && !transitioning', saved.attempts[1]['diff'])
        self.assertEqual(saved.attempts[-1]['outcome'], 'needs_review')
        self.assertIn('Player Mode', saved.attempts[-1]['diagnostic'])
        self.assertIn('Spawn dev updated', saved.attempts[-1]['diagnostic'])
        self.assertEqual(self.push.call_count, 1)
        self.assertEqual(self.push.call_args.args[2], 'effects.js')
        self.assertEqual(self.push.call_args.args[-1], self.head)
        # Test the fixture's behavior independently of worker-reported findings.
        behavior = self.source.read_text() + '''
let last = 3;
for (const [absorption, transitioning, expected] of [[4,false,true],[5,true,false],[5,false,false],[6,false,true]]) {
  const value = burst(absorption, transitioning, last);
  if (value.ordinary !== expected) throw new Error('Burst regression');
  last = value.last;
}
'''
        result = subprocess.run([shutil.which('node'), '--input-type=module'], input=behavior,
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_feedback_keeps_real_user_decision_and_then_uses_writable_worker(self):
        self.mode = 'question'
        task = self.submit()
        first = dict(get_task(self.app, task).attempts[0])
        self.assertEqual(first['outcome'], 'needs_clarification')
        self.push.assert_not_called()
        self.mode = 'success'
        continue_task(self.app, task, 'Yes, keep the ordinary burst on later absorptions. Apply the fix.', expected_attempt=1)
        saved = get_task(self.app, task)
        self.assertEqual(dict(saved.attempts[0]), first)
        self.assertEqual([row['objective_stage'] for row in saved.attempts], ['Inspect', 'Inspect', 'Edit'])
        self.assertIn('keep the ordinary burst', saved.attempts[1]['user_feedback'])
        self.assertIn('JavaScript syntax', saved.attempts[2]['diagnostic'])
        self.assertEqual(self.push.call_count, 1)

    def test_unchanged_edit_cannot_pass_or_deploy(self):
        self.mode = 'unchanged'
        task = self.submit()
        saved = get_task(self.app, task)
        self.assertEqual([row['objective_stage'] for row in saved.attempts], ['Inspect', 'Edit'])
        self.assertEqual(saved.attempts[-1]['verification'], 'failed')
        self.assertEqual(saved.attempts[-1]['diff'], '')
        self.push.assert_not_called()

    def test_unexpected_file_is_preserved_and_blocks_deployment(self):
        self.mode = 'unexpected'
        task = self.submit()
        self.assertIn('Git changes exceeded', get_task(self.app, task).attempts[-1]['diagnostic'])
        self.assertEqual((self.repo / 'unexpected.txt').read_text(), 'preserve this evidence')
        self.push.assert_not_called()

    def test_explicit_edit_sandbox_failure_is_a_saved_blocker(self):
        self.mode = 'blocked'
        task = self.submit()
        saved = get_task(self.app, task).attempts[-1]
        self.assertEqual(saved['objective_stage'], 'Edit')
        self.assertEqual(saved['outcome'], 'blocked')
        self.assertIn('sandbox startup failure', saved['diagnostic'])
        self.assertEqual(saved['diff'], '')
        self.push.assert_not_called()

    def test_runtime_failure_survives_reopening_without_becoming_an_approval_error(self):
        self.mode = 'runtime'
        task = self.submit()
        saved = get_task(Path(self.app), task).attempts[-1]
        self.assertEqual(saved['outcome'], 'blocked')
        self.assertEqual(saved['exit_code'], 0)
        self.assertIn('runtime provisioning service is unavailable', saved['diagnostic'])
        self.assertNotIn('approval request failed', saved['diagnostic'])
        self.assertEqual(len(self.commands), 1)
        self.push.assert_not_called()

    def test_invalid_js_is_preserved_and_not_deployed(self):
        self.mode = 'syntax'
        task = self.submit()
        saved = get_task(self.app, task).attempts[-1]
        self.assertIn('JavaScript syntax verification failed', saved['diagnostic'])
        self.assertEqual(saved['verification'], 'failed')
        self.assertIn('ordinary: (', self.source.read_text())
        self.push.assert_not_called()

    def test_outside_or_stale_plan_never_launches_writable_worker(self):
        for mode in ('escape', 'stale'):
            with self.subTest(mode=mode):
                self.mode = mode
                self.commands.clear()
                task = self.submit()
                self.assertEqual(len(get_task(self.app, task).attempts), 1)
                self.assertEqual(len(self.commands), 1)
                self.assertEqual(self.commands[0][self.commands[0].index('--sandbox') + 1], 'read-only')
                self.assertEqual(git(self.repo, 'status', '--porcelain'), b'')
        self.push.assert_not_called()

    def test_missing_node_is_a_verification_failure_not_a_claimed_pass(self):
        with patch('astral.planned_edit.shutil.which', return_value=None):
            with self.assertRaisesRegex(ValueError, 'needs Node.js'):
                syntax_checks(self.source, self.source.read_text())

    def test_explicit_inspect_only_request_preserves_the_user_input_step(self):
        task = objective(self.app, self.repo, 'Astral, inspect the burst overlap yourself. Inspect only; do not edit.')
        saved = get_task(self.app, task)
        self.assertEqual(len(saved.attempts), 1)
        self.assertEqual(saved.attempts[0]['outcome'], 'needs_clarification')
        self.assertIn('Read-only review requested', saved.attempts[0]['diagnostic'])
        self.push.assert_not_called()
        self.assertEqual(git(self.repo, 'status', '--porcelain'), b'')

    def test_literal_request_with_inspect_only_does_not_bypass_review(self):
        task = objective(self.app, self.repo, 'Change "ordinary" to "normal" in effects.js. Inspect only.')
        self.assertEqual(get_task(self.app, task).attempts[-1]['outcome'], 'needs_clarification')
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(git(self.repo, 'status', '--porcelain'), b'')
        self.push.assert_not_called()
