from pathlib import Path
import subprocess
import sys


CHECK = Path(__file__).resolve().parents[1] / 'tools/check_public_tree.py'


def test_checker_reads_staged_paths_and_contents_without_disclosing_matches(tmp_path):
    def git(*args):
        subprocess.run(['git', *args], cwd=tmp_path, check=True, capture_output=True)

    def check():
        return subprocess.run([sys.executable, str(CHECK), '--staged'], cwd=tmp_path,
                              capture_output=True, text=True)

    git('init', '-q')
    private = tmp_path / '.internal'
    private.mkdir()
    marker = 'example-denied-alias'
    (private / 'public-denylist.txt').write_text(marker + '\n')
    (tmp_path / 'public.txt').write_text('https://service.example\n')
    git('add', 'public.txt')
    assert check().returncode == 0

    (tmp_path / 'public.txt').write_text(marker.upper())
    (tmp_path / marker).touch()
    git('add', 'public.txt', marker)
    (tmp_path / 'public.txt').write_text('clean unstaged worktree')
    result = check()
    assert result.returncode == 1
    assert result.stderr == 'local denylist: 2 tracked entries\n'
    assert result.stdout == ''

    git('rm', '--cached', marker)
    git('add', 'public.txt')
    git('add', '-f', '.internal/public-denylist.txt')
    result = check()
    assert result.returncode == 1
    assert 'deployment-only path: 1 tracked entries' in result.stderr
    assert marker not in result.stderr

    (tmp_path / 'providers.env').write_text('GEMINI_Example_API_KEY=dummy-value\n')
    git('add', '-f', 'providers.env')
    result = check()
    assert result.returncode == 1
    assert 'deployment-only path: 2 tracked entries' in result.stderr
    assert 'dummy-value' not in result.stderr
