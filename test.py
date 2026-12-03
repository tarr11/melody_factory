#!/usr/bin/env python3
"""Run the complete Melody Software Factory unit test suite."""

from pathlib import Path
import sys
import unittest


def main() -> int:
    root = Path(__file__).resolve().parent
    suite = unittest.defaultTestLoader.discover(str(root / "factory" / "tests"), pattern="*_test.py", top_level_dir=str(root))
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
