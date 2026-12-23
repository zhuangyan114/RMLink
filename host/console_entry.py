"""Windowless GUI launcher entrypoint for packaged RMLinkConsole.exe."""
import contextlib
import io
import os
import subprocess
import sys

from rmlink_connector import cli
from rmlink_connector.client import RMLinkError
from rmlink_connector.controller import Controller
from rmlink_connector.formatters import safe_text
from rmlink_connector.local_service import ClientError

DIALOG_TITLE = 'RMLink 控制台'
MB_OK = 0x00000000
MB_ICONERROR = 0x00000010
_OPTIONS_WITH_VALUE = {'--state-dir', '--api-port', '--device'}


def show_error(message, title=DIALOG_TITLE):
    """Display a native Windows error dialog without requiring a console window."""
    text = str(message)
    if os.name == 'nt':
        try:
            import ctypes
            user32 = ctypes.WinDLL('user32', use_last_error=True)
            user32.MessageBoxW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_uint,
            ]
            user32.MessageBoxW.restype = ctypes.c_int
            user32.MessageBoxW(None, text, str(title), MB_OK | MB_ICONERROR)
            return
        except Exception:
            pass
    if sys.stderr is not None:
        with contextlib.suppress(Exception):
            print(f'{title}：{text}', file=sys.stderr)


@contextlib.contextmanager
def _safe_stdio():
    """Ensure stdout/stderr/stdin are usable under PyInstaller console=False."""
    orig_out, orig_err, orig_in = sys.stdout, sys.stderr, sys.stdin
    try:
        if sys.stdout is None:
            sys.stdout = io.StringIO()
        elif hasattr(sys.stdout, 'reconfigure'):
            with contextlib.suppress(AttributeError, OSError, ValueError):
                sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        if sys.stderr is None:
            sys.stderr = io.StringIO()
        elif hasattr(sys.stderr, 'reconfigure'):
            with contextlib.suppress(AttributeError, OSError, ValueError):
                sys.stderr.reconfigure(encoding='utf-8', errors='replace')
        if sys.stdin is None:
            sys.stdin = io.StringIO('')
        yield
    finally:
        sys.stdout, sys.stderr, sys.stdin = orig_out, orig_err, orig_in


def _normalize_argv(argv):
    args = list(argv)
    if not args:
        return ['web']
    has_subcommand = False
    index = 0
    while index < len(args):
        token = args[index]
        if token in ('-h', '--help', '--version'):
            return args
        if token in _OPTIONS_WITH_VALUE:
            if index + 1 >= len(args):
                return ['web', *args]
            index += 2
            continue
        if token.startswith('-'):
            index += 1
            continue
        has_subcommand = True
        break
    if has_subcommand:
        return args
    web_only = [token for token in args if token == '--no-open']
    prefix = [token for token in args if token != '--no-open']
    return [*prefix, 'web', *web_only]


def _format_error(error, unexpected=False):
    detail = safe_text(error).strip()
    if not detail:
        detail = type(error).__name__ if isinstance(error, BaseException) else '未知错误'
    if unexpected:
        return (
            f'启动 RMLink Web 控制台时发生未预期错误：\n\n{detail}\n\n'
            '请尝试在终端运行 rmlink doctor 检查服务状态。'
        )
    return f'无法打开 RMLink Web 控制台：\n\n{detail}'


def launch_console(argv=None):
    """Start or reuse the background service and open the local Web Console."""
    normalized = _normalize_argv(sys.argv[1:] if argv is None else argv)
    parse_err = io.StringIO()
    with _safe_stdio():
        try:
            with contextlib.redirect_stderr(parse_err):
                args = cli.parser().parse_args(normalized)
            controller = Controller(args)
            try:
                result = cli.run(args, controller)
            finally:
                controller.runtime.close()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
            if code != 0:
                detail = safe_text(parse_err.getvalue().strip())
                show_error(_format_error(detail or '启动参数无效，请直接双击 RMLink 图标打开控制台。'))
            return code
        except KeyboardInterrupt:
            return 130
        except (ClientError, RMLinkError, OSError, ValueError, subprocess.SubprocessError) as exc:
            code = exc.code if isinstance(exc, ClientError) else 1
            show_error(_format_error(exc))
            return code
        except Exception as exc:
            show_error(_format_error(exc, unexpected=True))
            return 1

    if not getattr(args, 'no_open', False) and isinstance(result, dict) and result.get('opened') is False:
        show_error(
            '无法自动打开系统默认浏览器。\n\n'
            '请确认系统已配置默认浏览器，或在终端运行 rmlink web --no-open 获取控制台地址。'
        )
        return 1
    return 0


def main(argv=None):
    return launch_console(argv)


if __name__ == '__main__':
    raise SystemExit(main())
