"""Operational summaries from explicit tool events, never free-form model text."""
import json
from pathlib import PurePosixPath
import re
import shlex


def command_summary(command: str) -> str:
    try:
        words = shlex.split(command)
    except ValueError:
        return 'Running a shell command'
    if len(words) >= 3 and PurePosixPath(words[0]).name in {'bash','sh','zsh'} and words[1] in {'-lc','-c'}:
        return command_summary(words[2])
    chunks, current = [], []
    for word in words:
        if word in {'&&',';','||','|'}:
            chunks.append(current); current = []
        else:
            current.append(word)
    chunks.append(current)
    for chunk in chunks:
        while chunk and re.match(r'^[A-Za-z_][A-Za-z_0-9]*=',chunk[0]):
            chunk = chunk[1:]
        if not chunk:
            continue
        name = PurePosixPath(chunk[0]).name
        args = chunk[1:]
        if name in {'cd','env'}:
            continue
        if name == 'git':
            if 'commit' in args:return 'Creating a commit'
            if 'add' in args:return 'Preparing changes for commit'
            if 'diff' in args:return 'Inspecting the code changes'
            if 'status' in args:return 'Checking worktree status'
            if 'show' in args or 'log' in args:return 'Reading committed code and history'
            return 'Running a Git check'
        if name in {'rg','grep','find'}:return 'Searching the codebase'
        if name in {'cat','sed','head','tail','less'}:
            return 'Reading files'
        if name in {'apply_patch','patch'}:return 'Editing files'
        if name in {'cargo','pytest','npm','make'}:
            if name == 'pytest' or 'test' in args:return 'Running tests'
            if 'fmt' in args or 'format' in args:return 'Checking code formatting'
            if name == 'cargo':return 'Building or checking Rust code'
            return 'Running build checks'
        if name.startswith('python'):
            if 'unittest' in args or 'pytest' in args or any(a.endswith('/test.py') or a=='test.py' for a in args):return 'Running tests'
            return 'Running a Python script'
        if name in {'ls','pwd'}:return 'Inspecting repository files'
        if name in {'cp','mv','mkdir','touch'}:return 'Updating worktree files'
        return 'Running a shell command'
    return 'Running a shell command'


def last_action(raw: str) -> str:
    """Only tool envelopes are evidence. Reasoning, prose and command output are ignored."""
    lines = raw.splitlines()
    action = ''
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == 'exec' and i + 1 < len(lines):
            command = lines[i+1].strip()
            if command.startswith(('/bin/bash -lc ', '/bin/sh -c ', '/usr/bin/bash -lc ')):
                # Commands can contain multiline quoted Python or shell scripts.
                for end in range(i+2, min(len(lines), i+130)+1):
                    candidate = '\n'.join(lines[i+1:end])
                    try:
                        shlex.split(candidate)
                    except ValueError:
                        continue
                    command = candidate
                    break
                action = command_summary(command)
        elif stripped == 'file update':
            action = 'Editing files'
        elif stripped.startswith('{'):
            try:
                event = json.loads(stripped)
            except ValueError:
                continue
            if not isinstance(event,dict) or event.get('type') not in {'item.started','item.completed','item.updated'}:
                continue
            item = event.get('item')
            if not isinstance(item,dict):
                continue
            if item.get('type') == 'command_execution' and isinstance(item.get('command'),str):
                action = command_summary(item['command'])
            elif item.get('type') == 'file_change':
                action = 'Editing files'
    return action
