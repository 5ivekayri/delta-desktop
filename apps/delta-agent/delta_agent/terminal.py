"""Opt-in Linux execution. Policies are local; the wire never selects privilege."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import time

OUTPUT_LIMIT = 32768  # per stream, bytes
DIAGNOSTICS = {
    'system': ['/usr/bin/uname', '-a'],
    'disk': ['/usr/bin/df', '-h'],
    'memory': ['/usr/bin/free', '-m'],
    'processes': ['/usr/bin/ps', '-eo', 'pid,comm,%cpu,%mem', '--sort=-%cpu'],
}


def root_id(path: str) -> str:
    return hashlib.sha256(path.encode()).hexdigest()[:24]


class ExecutionDenied(ValueError):
    pass


class LinuxTerminal:
    def __init__(self, mode='off', roots=()):
        self.mode = mode
        self.roots = {root_id(str(Path(p).absolute())): Path(p).absolute() for p in roots}

    def public(self):
        return {'mode': self.mode, 'roots': [{'id': key, 'name': path.name}
                for key, path in self.roots.items()], 'diagnostics': list(DIAGNOSTICS),
                'max_seconds': 120, 'sandbox_available': Path('/usr/bin/bwrap').is_file()}

    def prepare(self, request, root_fd=None):
        if not sys.platform.startswith('linux'):
            raise NotImplementedError
        if self.mode == 'off' or os.geteuid() == 0:
            raise ExecutionDenied('Выполнение команд отключено; запуск Agent от root не поддерживается.')
        # No inherited tokens, SSH agent, loader overrides or shell startup files.
        env = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': '/tmp/delta-home',
               'TERM': 'dumb'}
        if self.mode == 'observe':
            if request.command not in DIAGNOSTICS or request.root_id or request.cwd != '.':
                raise ExecutionDenied('Наблюдение: доступны только system, disk, memory, processes.')
            return DIAGNOSTICS[request.command], '/', env
        if self.mode not in {'workspace', 'user'}:
            raise ExecutionDenied('Неизвестный уровень доступа.')
        if not Path('/usr/bin/bwrap').is_file():
            raise ExecutionDenied('Для команд установите bubblewrap. Запуск без изоляции не выполняется.')
        base = ['/usr/bin/bwrap', '--die-with-parent', '--new-session', '--unshare-pid',
                '--unshare-user', '--unshare-ipc', '--unshare-uts', '--cap-drop', 'ALL']
        if self.mode == 'workspace':
            root = self.roots.get(request.root_id)
            if root is None or not root.is_dir() or root.resolve() != root:
                raise ExecutionDenied('Выберите разрешённую папку из devices.command_access.')
            cwd = (root / request.cwd).resolve(strict=True)
            if not cwd.is_dir() or not cwd.is_relative_to(root):
                raise ExecutionDenied('Рабочая папка вне разрешённого проекта.')
            base += ['--unshare-net', '--ro-bind', '/usr', '/usr', '--proc', '/proc',
                     '--dev', '/dev', '--tmpfs', '/tmp', '--dir', '/tmp/delta-home']
            for path in ('/bin', '/sbin', '/lib', '/lib64'):
                if Path(path).exists():
                    if Path(path).is_symlink():
                        base += ['--symlink', os.readlink(path), path]
                    else:
                        base += ['--ro-bind', path, path]
            base += ['--bind-fd', str(root_fd), '/workspace', '--chdir',
                     '/workspace/' + str(cwd.relative_to(root))]
        else:
            # Broad access is explicitly labelled in the local consent UI. bwrap
            # still prevents privilege elevation and contains descendant lifetimes.
            cwd = (Path.home() / request.cwd).resolve(strict=True)
            if not cwd.is_dir():
                raise ExecutionDenied('Рабочая папка не существует.')
            base += ['--bind', '/', '/', '--proc', '/proc', '--dev', '/dev', '--chdir', str(cwd)]
            env['HOME'] = str(Path.home())
        base += ['--clearenv']
        for key, value in env.items():
            base += ['--setenv', key, value]
        base += ['--', '/usr/bin/bash', '--noprofile', '--norc', '-c', request.command]
        # prlimit runs as a normal executable: no unsafe preexec_fn in a Qt thread.
        if not Path('/usr/bin/prlimit').is_file():
            raise ExecutionDenied('Для команд требуется prlimit (util-linux).')
        return ['/usr/bin/prlimit', '--as=2147483648', '--fsize=67108864',
                '--nofile=256', '--cpu=120', '--', *base], '/', env

    def execute(self, request, expired=lambda: False):
        root_fd = None
        try:
            if self.mode == 'workspace':
                root = self.roots.get(request.root_id)
                if root is None:
                    raise ExecutionDenied('Выберите разрешённую папку проекта.')
                root_fd = os.open(root, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
                if Path(os.readlink(f'/proc/self/fd/{root_fd}')) != root:
                    raise ExecutionDenied('Папка проекта была перемещена.')
            return self._execute(request, expired, root_fd)
        finally:
            if root_fd is not None:
                os.close(root_fd)

    def _execute(self, request, expired, root_fd):
        args, cwd, env = self.prepare(request, root_fd)
        if expired():
            return self.result(None, {}, 'COMMAND_EXPIRED', 0, False)
        start = time.monotonic()
        output = {'stdout': bytearray(), 'stderr': bytearray()}
        truncated = False
        reason = None
        # No interactive terminal, inherited descriptors, or shell=True.
        with subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              start_new_session=True, close_fds=True,
                              pass_fds=(() if root_fd is None else (root_fd,))) as process:
            with selectors.DefaultSelector() as selector:
                for name, stream in [('stdout', process.stdout), ('stderr', process.stderr)]:
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, selectors.EVENT_READ, name)
                try:
                    while selector.get_map() or process.poll() is None:
                        if expired():
                            reason = 'COMMAND_CANCELLED'
                            break
                        if time.monotonic() - start >= request.timeout_seconds:
                            reason = 'COMMAND_TIMEOUT'
                            break
                        for key, _ in selector.select(.05):
                            chunk = os.read(key.fd, 8192)
                            if not chunk:
                                selector.unregister(key.fileobj)
                                continue
                            buffer = output[key.data]
                            available = OUTPUT_LIMIT - len(buffer)
                            buffer.extend(chunk[:available])
                            truncated |= len(chunk) > available
                finally:
                    # Also kill descendants after normal command exit. bwrap's PID
                    # namespace prevents daemonized jobs surviving the request.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=5)
        return self.result(process.returncode, output, reason,
                           round((time.monotonic() - start) * 1000), truncated)

    @staticmethod
    def result(code, output, reason, duration, truncated):
        return {'exit_code': code, 'stdout': bytes(output.get('stdout', b'')).decode('utf-8', 'replace'),
                'stderr': bytes(output.get('stderr', b'')).decode('utf-8', 'replace'),
                'duration_ms': duration, 'truncated': truncated, 'termination': reason}
