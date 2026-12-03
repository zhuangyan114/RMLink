"""Port discovery shared by the Connector, terminal and Python SDK."""
import contextlib
import json
import os
from pathlib import Path
import time


DEFAULT_API_PORT = 3243
API_PORT_CANDIDATES = (DEFAULT_API_PORT, 13243, 23243, 33243, 43243, 0)
ENDPOINT_FILE = 'service-endpoint.json'


def read_api_port(directory):
    try:
        endpoint = json.loads((Path(directory) / ENDPOINT_FILE).read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError):
        return DEFAULT_API_PORT
    if isinstance(endpoint, dict) and endpoint.get('version') == 1:
        port = endpoint.get('port')
        if type(port) is int and 1 <= port <= 65535:
            return port
    return DEFAULT_API_PORT


@contextlib.contextmanager
def publish_endpoint(directory, port):
    path = Path(directory) / ENDPOINT_FILE
    temporary = path.with_suffix('.tmp')
    try:
        temporary.write_text(json.dumps({'version': 1, 'port': port}) + '\n', encoding='utf-8')
        os.replace(temporary, path)
        yield
    finally:
        temporary.unlink(missing_ok=True)
        path.unlink(missing_ok=True)


class LockUnavailable(OSError):
    pass


@contextlib.contextmanager
def file_lock(path, timeout=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt
            # Windows supports locking one byte beyond the end of an empty file.
            handle.seek(0)
            acquire = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            release = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            acquire = lambda: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = lambda: fcntl.flock(handle, fcntl.LOCK_UN)
        deadline = time.monotonic() + timeout
        while True:
            try:
                acquire()
                break
            except OSError as error:
                if time.monotonic() >= deadline:
                    raise LockUnavailable(str(path)) from error
                time.sleep(.1)
        try:
            yield
        finally:
            release()
