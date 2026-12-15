"""Processus de test, de la même façon sous POSIX et sous Windows (non collecté :
pas de préfixe `test_`).

Un upstream stdio de test écrit son PID dans le fichier que nomme
`PIDFILE_ENV` (`record_pid`, appelé par la fixture lancée en script) : le test
le relit pour tuer ce processus ou constater sa mort. Ni `pgrep`, absent sous
Windows, ni recherche parmi les enfants du test : sous Windows, l'interpréteur
d'un venv est un lanceur qui démarre le vrai en petit-enfant.

`alive` ne passe pas par `os.kill(pid, 0)` sous Windows : le signal 0 y est
`CTRL_C_EVENT`, envoyé au groupe de console du processus, pas une sonde.
"""

import os
import signal
import sys
from pathlib import Path

PIDFILE_ENV = "MIAOU_TEST_PIDFILE"

_WINDOWS = sys.platform == "win32"


def record_pid() -> None:
    """Écrit le PID du processus courant si `PIDFILE_ENV` le demande."""
    path = os.environ.get(PIDFILE_ENV)
    if path:
        Path(path).write_text(str(os.getpid()))


def read_pid(path: Path) -> int:
    return int(path.read_text())


def _alive_windows(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    process_query_limited_information = 0x1000
    still_active = 259
    error_access_denied = 5
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        # Accès refusé : le processus existe. Paramètre invalide : il n'existe plus.
        return ctypes.get_last_error() == error_access_denied
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def alive(pid: int) -> bool:
    if _WINDOWS:
        return _alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill(pid: int) -> None:
    """Tue `pid` sans lui laisser de quoi se terminer proprement ; sans effet
    s'il est déjà mort. Sous Windows, `os.kill` avec un autre signal que les
    deux événements de console appelle `TerminateProcess`."""
    try:
        os.kill(pid, signal.SIGTERM if _WINDOWS else signal.SIGKILL)
    except OSError:
        if alive(pid):
            raise
