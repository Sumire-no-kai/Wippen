"""Count characters as wide as the Windows console draws them.

Unicode leaves the width of symbols such as `·` and `“` open, and prompt_toolkit
counts one cell. With a Chinese font, the legacy console gives many of them two,
but not all: with NSimSun, `·` takes two and `─` one. Counted wrong, later text
lands beside its place and covers what stood there.
"""

import sys
from collections.abc import Callable
from functools import cache
from unicodedata import east_asian_width

from prompt_toolkit import utils

if sys.platform == "win32":
    import ctypes as C
    from ctypes import wintypes as W

    from prompt_toolkit.win32_types import CONSOLE_SCREEN_BUFFER_INFO, COORD

    _kernel32 = C.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateConsoleScreenBuffer.argtypes = (W.DWORD, W.DWORD, C.c_void_p, W.DWORD, C.c_void_p)
    _kernel32.CreateConsoleScreenBuffer.restype = W.HANDLE
    _kernel32.SetConsoleCursorPosition.argtypes = (W.HANDLE, COORD)
    _kernel32.WriteConsoleW.argtypes = (W.HANDLE, W.LPCWSTR, W.DWORD, W.LPDWORD, C.c_void_p)
    _kernel32.GetConsoleScreenBufferInfo.argtypes = (W.HANDLE, C.POINTER(CONSOLE_SCREEN_BUFFER_INFO))
    _GENERIC_READ_WRITE = 0xC0000000
    _CONSOLE_TEXTMODE_BUFFER = 1

    def _checked(done: int) -> None:
        if not done:
            raise C.WinError(C.get_last_error())

    @cache
    def follow_console() -> None:
        """Measure each open width once, in a console buffer that is never shown."""
        # The buffer lives as long as the process, as the console itself does.
        buffer = _kernel32.CreateConsoleScreenBuffer(_GENERIC_READ_WRITE, 0, None, _CONSOLE_TEXTMODE_BUFFER, None)
        if buffer == W.HANDLE(-1).value:
            # Without a console, there is no width to follow.
            return

        def cells(char: str) -> int:
            """How far the console's cursor moves when it writes the character."""
            info, written = CONSOLE_SCREEN_BUFFER_INFO(), W.DWORD()
            _checked(_kernel32.SetConsoleCursorPosition(buffer, COORD(0, 0)))
            _checked(_kernel32.WriteConsoleW(buffer, char, len(char.encode("utf-16-le")) // 2, C.byref(written), None))
            _checked(_kernel32.GetConsoleScreenBufferInfo(buffer, C.byref(info)))
            return info.dwCursorPosition.X

        count_with(cells)
else:
    def follow_console() -> None:
        """Keep prompt_toolkit's widths, which other terminals share."""


def count_with(cells: Callable[[str], int]) -> None:
    """Let prompt_toolkit ask `cells` for every width that Unicode leaves open."""
    known = utils.wcwidth

    def width(char: str) -> int:
        # Combining marks are listed as ambiguous too, but take no cell of their own.
        return cells(char) if known(char) == 1 and east_asian_width(char) == "A" else known(char)

    # `get_cwidth` has no setting for this. It looks the function up on each
    # miss of its cache, and every part of prompt_toolkit goes through it.
    utils.wcwidth = width
    utils._CHAR_SIZES_CACHE.clear()
