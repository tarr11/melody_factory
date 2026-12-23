"""The default offload wrapper must allow healthy execution beyond the former deadline."""
import itertools
import sys
import unittest
from unittest.mock import patch

from factory.pc_cargo import run_bounded_cargo


class TimeoutRecoveryTests(unittest.TestCase):
    def test_default_runner_completes_after_former_deadline(self):
        # Advance the wrapper clock past 900s while a real child is still running.
        with patch('factory.pc_cargo.time.monotonic', side_effect=itertools.count(0, 1000)):
            code = run_bounded_cargo([
                '-c', "import time; print('Running unittests', flush=True); time.sleep(.2); print('completed', flush=True)"
            ], runner=[sys.executable, '-u'])
        self.assertEqual(code, 0)

