"""Run candidate Python only in a local, network-disabled Linux container."""
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import subprocess
from threading import Thread
from time import monotonic
from uuid import uuid4

from v5.researcher.io import canonical
from .verifier import point


WORKER = """
import json, runpy, sys

init = json.loads(sys.stdin.readline())
tracker = runpy.run_path('/v5ble_candidate.py')['create'](init)
for line in sys.stdin:
    position = tracker.step(json.loads(line))
    print(json.dumps(position, allow_nan=False, separators=(',', ':')), flush=True)
"""
MAX_LINE = 1024


class IsolationError(RuntimeError):
    pass


def candidate_args(binary, config_dir, endpoint, image, name, candidate):
    path = Path(candidate).resolve(strict=True)
    if ',' in str(path):
        raise IsolationError("Candidate Docker mount path contains a comma")
    return [binary, '--config', str(config_dir), '--host', endpoint, 'run', '--rm',
            '--name', name, '-i', '--pull', 'never', '--network', 'none',
            '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges=true',
            '--security-opt', 'seccomp=builtin',
            '--user', '65534:65534', '--pids-limit', '32', '--memory', '256m',
            '--memory-swap', '256m', '--cpus', '1', '--log-driver', 'none',
            '--mount', f'type=bind,source={path},target=/v5ble_candidate.py,readonly',
            '--entrypoint', 'python3', image, '-I', '-u', '-c', WORKER]


def read_lines(pipe, queue):
    while True:
        line = pipe.readline(MAX_LINE + 1)
        if len(line) > MAX_LINE:
            line = b'!response-limit!'
        try:
            queue.put_nowait(line or None)
        except Full:
            # A full queue already contains unsolicited responses.
            return
        if not line:
            return


def send_line(pipe, payload, sent):
    try:
        pipe.write(payload)
        pipe.flush()
        sent.put(None)
    except (ValueError, OSError) as exc:
        sent.put(exc)


class DockerRunner:
    def __init__(self, binary, config_dir, endpoint, image, budgets):
        if not (endpoint.startswith('unix:///') or endpoint.startswith('npipe:////./pipe/')):
            raise IsolationError("The candidate runtime requires a local Docker socket")
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', image):
            raise IsolationError("Pin the local Python image by full SHA-256 image ID")
        self.binary = str(Path(binary).resolve(strict=True))
        self.config_dir = Path(config_dir)
        self.endpoint = endpoint
        self.image = image
        self.budgets = budgets
        self.env = {key: os.environ[key] for key in ('PATH', 'SystemRoot', 'TEMP', 'TMP')
                    if key in os.environ}

    def docker(self, *args):
        return subprocess.run([self.binary, '--config', str(self.config_dir), '--host', self.endpoint,
                               *args], env=self.env, capture_output=True, check=True, timeout=15)

    def preflight(self, probe):
        try:
            daemon = json.loads(self.docker('info', '--format', '{{json .}}').stdout)
            image = json.loads(self.docker('image', 'inspect', self.image).stdout)[0]
            if daemon['OSType'] != 'linux' or not any(item.split(',')[0] == 'name=seccomp'
                                                      for item in daemon['SecurityOptions'] or []):
                raise IsolationError("Require a Linux daemon with seccomp support")
            if image['Id'] != self.image or image['Config'].get('Volumes'):
                raise IsolationError("Require the pinned local image with no implicit writable volumes")
            # Real isolation probe. A working daemon alone is insufficient.
            if self.run_task(probe, {}, [{}]) != [[1, 1]]:
                raise IsolationError("Isolation probe did not confirm the expected restrictions")
            return dict(image=image['Id'], server=daemon['ServerVersion'],
                        security=daemon['SecurityOptions'], container_seccomp='builtin', probe_passed=True)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
            raise IsolationError("Container isolation preflight failed") from exc

    def run_task(self, candidate, setup, frames):
        name = f'v5ble-{uuid4().hex}'
        args = candidate_args(self.binary, self.config_dir, self.endpoint, self.image, name, candidate)
        deadline = monotonic() + self.budgets['task_s']
        responses = Queue(maxsize=4)
        outputs = []

        def receive(seconds):
            try:
                return responses.get(timeout=max(0.0, min(seconds, deadline - monotonic())))
            except Empty as exc:
                raise IsolationError("Candidate response timed out") from exc

        def send(payload, seconds):
            sent = Queue(maxsize=1)
            writer = Thread(target=send_line, args=(proc.stdin, payload, sent), daemon=True)
            writer.start()
            try:
                failure = sent.get(timeout=max(0.0, min(seconds, deadline - monotonic())))
            except Empty as exc:
                raise IsolationError("Candidate input timed out") from exc
            if failure is not None:
                raise IsolationError("Candidate stopped accepting input") from failure

        with subprocess.Popen(args, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as proc:
            try:
                reader = Thread(target=read_lines, args=(proc.stdout, responses), daemon=True)
                reader.start()
                send((canonical(setup) + '\n').encode('utf-8'), 30)
                for n, frame in enumerate(frames):
                    seconds = self.budgets['frame_s'] if n else 30
                    send((canonical(frame) + '\n').encode('utf-8'), seconds)
                    raw = receive(seconds)
                    if raw is None:
                        raise IsolationError("Candidate stopped before producing every response")
                    outputs.append(point(json.loads(raw)))
                proc.stdin.close()
                if receive(self.budgets['frame_s']) is not None:
                    raise IsolationError("Candidate emitted extra responses")
                if proc.wait(timeout=max(0.1, deadline - monotonic())) != 0:
                    raise IsolationError("Candidate exited unsuccessfully")
            except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as exc:
                raise IsolationError("Candidate execution or response failed") from exc
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                    try:
                        self.docker('rm', '-f', name)
                    except subprocess.SubprocessError as exc:
                        # Abort the whole research run if removal cannot be confirmed.
                        raise RuntimeError("Could not confirm candidate container cleanup") from exc
        return outputs


PROBE = """
import os
from pathlib import Path
import socket

class Probe:
    def step(self, frame):
        status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines()
                      if ':' in line)
        assert os.getuid() == 65534 and int(status['CapEff'], 16) == 0
        assert int(status['NoNewPrivs']) == 1 and int(status['Seccomp']) == 2
        assert os.statvfs('/').f_flag & os.ST_RDONLY
        assert os.statvfs('/v5ble_candidate.py').f_flag & os.ST_RDONLY
        assert not Path('/var/run/docker.sock').exists()
        assert not Path('/run/secrets').exists()
        assert all(name == 'lo' for _, name in socket.if_nameindex())
        return [1, 1]

def create(init):
    return Probe()
"""
