import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_implementation_modules_are_under_src():
    for module in ('launcher', 'common', 'recovery', 'fleet_collect', 'site_config'):
        assert (ROOT / 'src' / f'{module}.py').is_file()
        assert not (ROOT / f'{module}.py').is_file()
    assert (ROOT / 'main.py').is_file()
    assert (ROOT / 'agents').is_file()


def test_root_command_entrypoints_show_help():
    for script in ('main.py', 'fleet_dashboard.py', 'gemini_outage.py',
                   'owner_history.py', 'controller_upgrade.py'):
        result = subprocess.run([sys.executable, str(ROOT / script), '--help'],
                                cwd=ROOT, capture_output=True, text=True, timeout=15)
        assert result.returncode == 0, result.stderr
        assert result.stdout
