"""The cli repo may run Composer for sdk-php's live tests, in one job and with one script."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import yaml

from scripts.qualification_policy import PolicyError, verify_composer_network_sinks

NAME = 'cli-sdk-php-live-tests'
WORKFLOW = 'sdk-live-tests.yml'
TRUST = 'durable-workflow/.github/.github/actions/{}@242c2a7fb23459db2e1ada5f84dbee6d61d9b1e5'


class CliSdkPhpLiveTests(unittest.TestCase):
    def setUp(self):
        repository = Path(__file__).resolve().parents[1]
        self.policy = json.loads((repository/'qualification/policy.json').read_text())
        self.catalog = json.loads((repository/'qualification/composer-container-trust.json').read_text())
        self.recipe = self.catalog['runtime_setups'][NAME]
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.script_name, expected), = self.recipe['files'].items()
        self.script = self.root/self.script_name
        self.script.parent.mkdir(parents=True)
        self.script.write_text('# stands in for the reviewed script\n')
        self.script.chmod(expected['mode'])
        expected['sha256'] = hashlib.sha256(self.script.read_bytes()).hexdigest()
        self.steps = [
            {'uses': TRUST.format('bootstrap-patched-pip'), 'with': {'clients': 'pip,python,composer,curl,git'}},
            {'run': self.recipe['commands'][0]},
            {'uses': TRUST.format('verify-composer-trust'), 'with': {'working-directory': 'sdk-php'}},
            {'run': 'composer install --no-interaction --prefer-dist', 'working-directory': 'sdk-php'},
        ]

    def check(self, steps=None, workflow=WORKFLOW, job='php', target='cli'):
        source = yaml.safe_dump({'jobs': {job: {'steps': self.steps if steps is None else steps}}})
        with mock.patch('scripts.qualification_policy._composer_container_catalog', return_value=self.catalog):
            return verify_composer_network_sinks(self.policy, target, {workflow: source}, self.root)

    def refused(self, **arguments):
        with self.assertRaises(PolicyError):
            self.check(**arguments)

    def test_the_registered_job_is_accepted(self):
        self.assertEqual(['sdk-live-tests.yml:php:step-4'], self.check())

    def test_no_other_job_workflow_or_repository_is(self):
        self.refused(job='sdk')
        self.refused(workflow='build.yml')
        self.refused(target='sdk-php')

    def test_every_step_is_needed_and_none_may_be_conditional(self):
        for index in range(3):
            with self.subTest(step=index):
                self.refused(steps=self.steps[:index] + self.steps[index + 1:])
                conditional = deepcopy(self.steps)
                conditional[index]['if'] = "${{ matrix.sdk == 'php' }}"
                self.refused(steps=conditional)

    def test_another_command_or_a_changed_script_is_refused(self):
        other = deepcopy(self.steps)
        other[1]['run'] = other[1]['run'].replace('/sdk-php"', '/other"')
        self.refused(steps=other)
        self.script.write_text('# changed\n')
        self.refused()


if __name__ == '__main__':
    unittest.main()
