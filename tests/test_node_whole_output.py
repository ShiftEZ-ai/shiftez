"""A test reads all that its Node script printed, however slowly the pipe between them is emptied (node_whole_output.mjs)."""
import os
import subprocess

import pytest

LENGTH = 200_000  # more than a pipe holds
SCRIPT = f"console.log('x'.repeat({LENGTH}));process.exit(0);"


@pytest.mark.parametrize('by', ['argument', 'input'])
def test_a_long_print_just_before_the_exit_arrives_whole(by):
    given = ['-e', SCRIPT] if by == 'argument' else ['-']
    with subprocess.Popen(['node', '--input-type=module', *given], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as node:
        if by == 'input':
            node.stdin.write(SCRIPT.encode())
        node.stdin.close()
        read = 0
        while part := os.read(node.stdout.fileno(), 1024):
            read += len(part)
    assert (node.returncode, read) == (0, LENGTH + 1)
