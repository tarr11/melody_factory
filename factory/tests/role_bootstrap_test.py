import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from factory.reviewer import _invoke_one_cli_reviewer


class RoleBootstrapTests(unittest.TestCase):
    def test_shared_launcher_defers_output_schema_to_task_for_all_roles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            for role in ('draft','review','observe','diagnosis'):
                for pool in ('claude','agy','pi'):
                    prompt=root/f'{role}.md'
                    prompt.write_text('Return ONLY JSON with the task-specific schema.')
                    instruction='Read the cold diff review prompt at {prompt_path} and respond with ONLY the single JSON verdict object.'
                    def execute(argv, **kwargs):
                        self.assertNotIn('cold diff',argv[2])
                        self.assertNotIn('verdict object',argv[2])
                        self.assertIn(str(prompt),argv[2])
                        self.assertIn('schema specified in that file',argv[2])
                        self.assertEqual(kwargs['stdin'],subprocess.DEVNULL)
                        return subprocess.CompletedProcess(argv,0,b'{"ok":true}',b'')
                    with self.subTest(role=role,pool=pool), patch('factory.reviewer.subprocess.run',side_effect=execute):
                        result=_invoke_one_cli_reviewer(selected=(pool,'model','model','high',('cli','-p',instruction)),
                            run_dir=root,prompt_path=prompt,worktree_path=root,git_common=str(root/'.git'),
                            run_id='run',item_id='item',suffix='_'+role,require_success=True)
                        self.assertEqual(json.loads(result[3]),{'ok':True})
