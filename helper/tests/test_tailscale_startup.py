import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("connection_status", [0, 1])
def test_app_starts_while_tailscale_connects_and_only_success_marks_ready(tmp_path, connection_status):
    commands = tmp_path / "bin"
    commands.mkdir()
    stubs = {
        "tailscaled": "exit 0",
        "timeout": 'shift\nexec "$@"',
        "tailscale": '''
for attempt in $(seq 1 200); do
    if [ -e "$TEST_CONNECT" ]; then
        exit "$TEST_CONNECTION_STATUS"
    fi
    sleep 0.01
done
exit 70
''',
    }
    for name, source in stubs.items():
        command = commands / name
        command.write_text("#!/bin/sh\n" + source + "\n")
        command.chmod(0o755)
    ready = tmp_path / "ready"
    ready.touch()  # A previous process's marker must not let downloads start early.
    connect = tmp_path / "connect"
    env = {**os.environ, "PATH": f"{commands}:{os.environ['PATH']}",
           "YTDLP_PROXY_READY_FILE": str(ready), "TEST_CONNECT": str(connect),
           "TEST_CONNECTION_STATUS": str(connection_status),
           "TAILSCALE_AUTHKEY": "test-key", "EXIT_NODE": "home"}
    app = '''
import os
from pathlib import Path
assert not Path(os.environ["YTDLP_PROXY_READY_FILE"]).exists(), "stale readiness survived startup"
Path(os.environ["TEST_CONNECT"]).touch()
'''
    entrypoint = Path(__file__).parents[2] / "cloud" / "tailscale-entrypoint.sh"
    result = subprocess.run(["/bin/sh", str(entrypoint), sys.executable, "-c", app],
                            env=env, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert connect.exists(), "the app could not start until Tailscale connected"
    assert ready.exists() == (connection_status == 0)
    if connection_status:
        assert "tailscale didn't connect" in result.stderr
