"""Consistent Unicode output for terminals, redirected output and Windows CI."""

import os
import sys


def configure_console():
    # Do not reconfigure stdin: native console input/getpass retain their OS handling.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if callable(reconfigure):
            reconfigure(encoding='utf-8', errors='backslashreplace')


def _supports_color(stream):
    if ('NO_COLOR' in os.environ or os.environ.get('TERM') == 'dumb'
            or not stream.isatty()):
        return False
    if os.name != 'nt':
        return True

    import ctypes
    import msvcrt
    from ctypes import wintypes

    try:
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.GetConsoleMode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.SetConsoleMode.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        mode = wintypes.DWORD()
        handle = msvcrt.get_osfhandle(stream.fileno())
        return bool(kernel.GetConsoleMode(handle, ctypes.byref(mode))
                    and kernel.SetConsoleMode(handle, mode.value | 0x0004))
    except (OSError, ValueError):
        return False


def printable_console_text(text):
    return ''.join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def print_preview_matches(report):
    from sarex_loader.preview_matching import LEVEL_LABELS

    sheet = report['preview_sheet']
    print(f"Лист Excel: {sheet['name']}. Строк: {sheet['rows']}.")
    for level, label in LEVEL_LABELS.items():
        print(f"  {label}: {report['matching_levels'].get(level, 0)}")
    colors = {'ok': 32, 'review': 33, 'error': 31}
    color = _supports_color(sys.stdout)
    priorities = {'error': 0, 'review': 1, 'ok': 2}
    ordered = sorted(report['files'], key=lambda f: priorities[f['preview_match']['color']])
    for file in ordered[:20]:
        match = file['preview_match']
        text = printable_console_text(f"{file['filename']} — {match['label']}.")
        print(f"\x1b[{colors[match['color']]}m{text}\x1b[0m" if color else text)
    if len(report['files']) > 20:
        print('В терминале показано 20 PDF, сначала требующие внимания. Полный список — в CSV.')
