import subprocess
import sys
from contextlib import ExitStack

import pytest

from common import pid_token, save


@pytest.fixture
def detached_job():
    with ExitStack() as cleanup:
        def register(runtime, *, helper=False):
            process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                       start_new_session=True)
            cleanup.callback(process.wait, timeout=5)
            cleanup.callback(lambda: process.kill() if process.poll() is None else None)
            registration = runtime / 'gpu-jobs' / 'independent.json'
            pid_key, token_key = ('helper_pid', 'helper_token') if helper else ('pid', 'token')
            save(registration, {pid_key: process.pid, token_key: pid_token(process.pid)})
            return process, registration

        yield register
