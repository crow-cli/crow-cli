import os
import subprocess
import sys

import pytest

from crow_cli import frozen_python


@pytest.mark.parametrize('args', [[], ['--version'], ['-V'], ['run', 'p'], ['mcp'], ['-i', '-c', 'x']])
def test_cli_arguments(args, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'run').touch()
    assert frozen_python.run(['crow-cli', *args]) is None


@pytest.mark.parametrize('args', [['-c', 'print(1)'], ['-cprint(1)'], ['-uBc', 'print(1)'], ['-W', 'ignore', '-c', 'print(1)'], ['-m', 'platform'], ['-'], ['x.py'], ['./tool']])
def test_python_arguments(args, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'tool').write_text('pass')
    with pytest.raises(SystemExit):
        frozen_python.run(['crow-cli', *args])


def test_execution():
    def launch(args):
        return subprocess.run([sys.executable, '-c', 'from crow_cli.frozen_python import run; run(' + repr(['crow-cli', *args]) + ')'], capture_output=True, text=True, env=os.environ.copy())
    result = launch(['-c', 'import sys; print(sys.argv)', 'a'])
    assert result.returncode == 0 and result.stdout.strip() == "['-c', 'a']"
    assert launch(['-c', 'raise SystemExit(3)']).returncode == 3
    result = launch(['-c', '1/0'])
    assert result.returncode == 1 and 'ZeroDivisionError' in result.stderr and 'PYI-' not in result.stderr
