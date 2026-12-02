#!/usr/bin/env python3
"""Standalone runner for factory unit and live integration tests."""

from pathlib import Path
import sys
import unittest


def main() -> int:
    repo_root = str(Path(__file__).resolve().parents[1])
    sys.path = [repo_root, *[p for p in sys.path if p != repo_root]]
    suite = unittest.defaultTestLoader.discover(
        start_dir=str(Path(__file__).resolve().parent / "tests"),
        pattern="*_test.py",
        top_level_dir=str(repo_root),
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
