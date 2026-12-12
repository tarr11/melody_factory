import json
import unittest
from factory.activity import last_action,command_summary
from factory.web import render_moving_tab

class ActivityTests(unittest.TestCase):
    def test_explicit_commands_win_over_prose_and_output(self):
        log='thinking\nPrivate reasoning about tests\nexec\n/bin/bash -lc "cd /repo && sed -n 1,20p src/main.rs" in /repo succeeded in 20ms:\nSource text\ncodex\nA free-form summary\n'
        self.assertEqual(last_action(log),'Reading files')
        self.assertEqual(last_action('thinking\nRunning tests is my next idea\n'), '')
        self.assertEqual(last_action(log+'exec\n/bin/bash -lc "cargo test --no-fail-fast" in /repo\n'),'Running tests')

    def test_structured_tools_ignore_reasoning_and_arguments(self):
        events=[{'type':'item.completed','item':{'type':'command_execution','command':'TOKEN=secret python3 -c "print(123)"'}},
                {'type':'item.completed','item':{'type':'reasoning','text':'private'}},
                {'type':'item.completed','item':{'type':'agent_message','text':'arbitrary'}}]
        result=last_action('\n'.join(json.dumps(e) for e in events))
        self.assertEqual(result,'Running a Python script')
        self.assertNotIn('secret',result)
        self.assertEqual(last_action(json.dumps({'type':'item.completed','item':{'type':'file_change','changes':[]}})),'Editing files')
        self.assertEqual(command_summary('curl -H "Authorization: secret" https://example.com'),'Running a shell command')

    def test_running_card_describes_action_and_labels_timestamp_truthfully(self):
        row={'item':'test','title':'Build something','status':'running','run_id':'r1','log_age_sec':12,'last_action':'Reading files'}
        payload={'inbox':{'moving':[row],'queued_or_paused':[]},'overview_items':{},'recent_landings':[]}
        page=render_moving_tab(payload)
        self.assertIn('Last action: Reading files',page)
        self.assertIn('Log updated 12s ago',page)
        self.assertNotIn('Last activity',page)
        row.update(worker_exited=True,phase='adversarial_review')
        page=render_moving_tab(payload)
        self.assertIn('In independent review',page)
        self.assertIn('Last worker action: Reading files',page)
        row['last_action']=''
        self.assertIn('Activity details unavailable',render_moving_tab(payload))

    def test_multiline_command_and_private_filename_never_expose_arguments(self):
        log = "exec\n/bin/bash -lc 'cd /repo && python3 - <<\"PY\"\nprint(123)\nPY' in /repo\n"
        self.assertEqual(last_action(log),'Running a Python script')
        self.assertEqual(command_summary('cat /private/secret-account.json'),'Reading files')
