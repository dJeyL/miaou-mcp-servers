"""Shell sous Windows (lot AY-4, `AY-4-spec.md`) : pas de bac à sable, un filet.

Lanceur (§ 2, F9) : jeton dupliqué au niveau d'intégrité BAS (S-1-16-4096),
`CreateProcessAsUserW` en `CREATE_SUSPENDED`, tubes hérités par liste
explicite (`PROC_THREAD_ATTRIBUTE_HANDLE_LIST` : aucun autre handle du proxy
ne passe), assignation au Job Object (`KILL_ON_JOB_CLOSE`), puis
`ResumeThread` : aucun descendant ne naît hors du Job. Tout échec (jeton, Job,
création) refuse la commande ; jamais de relance dégradée (F9) — le
processus suspendu est tué avant d'avoir exécuté quoi que ce soit. Arrêt :
`TerminateJobObject`, à l'échéance comme à la fin de bash ; les tubes se
ferment APRÈS, quand les lecteurs voient la fin (fermer un tube qu'un
descendant tient encore bloque sous Windows).

Étiquettes (§ 4, F5) : un processus Low n'écrit que dans un objet étiqueté
Low (ou moins). `set_label` / `clear_label` posent ou retirent l'étiquette
explicite d'un dossier, héritée `(OI)(CI)` par tout ce qu'il contient, sans
drapeau PROTECTED / UNPROTECTED (qui exigent SeSecurityPrivilege : 1314
mesuré). `LabelBook` tient l'inventaire `state/local/labels.json`.

Handles (F5 (ii), F6 (b'')) : `hold` ouvre un dossier ou un fichier en
lecture (0x81 : un handle aux seuls attributs n'entre pas dans le contrôle
de partage, mesuré) SANS `FILE_SHARE_DELETE` : tant qu'il est tenu, ni le
nom ni aucun de ses ancêtres ne se renomme ni ne s'efface (M-g, 0/9).

Importable partout (les tests purs le chargent) ; les appels Windows ne se
font que sous `sys.platform == "win32"`.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .paths import is_link

IS_WINDOWS = sys.platform == "win32"

FALLBACK = "integrity-levels"
# Texte de `status.sandbox.reason` (F4).
REASON = (
    "Windows : pas de bac à sable ; chaque commande est approuvée, sauf en "
    "`unrestricted` et sous un accord « toujours », et n'écrit que dans les "
    "racines, les dossiers de travail et les dossiers que Windows laisse en "
    "intégrité basse ; lecture et réseau ouverts"
)

IL_SIDS = {"untrusted": "S-1-16-0", "low": "S-1-16-4096", "medium": "S-1-16-8192"}
_IL_SDDL = {"untrusted": "S-1-16-0", "low": "LW", "medium": "ME"}
# Abréviations SDDL d'un SID d'intégrité → niveau.
_SDDL_LEVEL = {"LW": "low", "ME": "medium", "MP": "medium-plus", "HI": "high", "SI": "system", "S-1-16-0": "untrusted"}


# Jobs des commandes en cours (handle → None), lus par `peer_confined` : une
# requête au proxy venue d'un de leurs processus est refusée (relecture A1 : le
# profil du navigateur, donc la clef d'appairage, est lisible depuis Low).
_LIVE_JOBS: dict[int, None] = {}
_LIVE_LOCK = threading.Lock()


def peer_confined(host: str | None, port: int | None, server_port: int | None) -> bool:
    """La connexion TCP `host:port` → `server_port` vient-elle d'un processus
    d'une commande en cours ? Sans commande en cours : non, sans rien lire.
    Hors Windows : toujours non. Pair introuvable ou illisible pendant une
    commande : oui (fermé)."""
    if not IS_WINDOWS:
        return False
    with _LIVE_LOCK:
        jobs = list(_LIVE_JOBS)
    if not jobs:
        return False
    if not host or not port or not server_port:
        return True
    pid = _peer_pid(host, port, server_port)  # pragma: no cover - Windows
    return pid is None or _in_jobs(pid, jobs)  # pragma: no cover - Windows


class LaunchFailed(Exception):
    """Lanceur en échec (jeton, Job, création) : la commande n'a rien exécuté."""


# -- étiquette lue (pure) -----------------------------------------------------


@dataclass(frozen=True)
class Label:
    level: str  # "low", "medium", "untrusted"… ; "medium" quand aucune étiquette
    explicit: bool  # posée sur l'objet lui-même (pas héritée)


def parse_label(sddl: str) -> Label:
    """SDDL de la SACL d'étiquette (« S:(ML;OICI;NW;;;LW) ») → `Label`.
    Plusieurs ACE : la première l'emporte (explicites d'abord). Aucune :
    Medium implicite, non explicite."""
    text = sddl or ""
    start = text.find("(ML;")
    if start < 0:
        return Label("medium", False)
    end = text.find(")", start)
    parts = text[start + 1:end].split(";")
    # ML ; drapeaux ; droits ; ; ; SID
    flags = parts[1] if len(parts) > 1 else ""
    sid = parts[5] if len(parts) > 5 else ""
    level = _SDDL_LEVEL.get(sid, sid.lower() or "medium")
    return Label(level, "ID" not in flags)


def writable_by_low(label: Label) -> bool:
    return label.level in ("low", "untrusted")


# -- ctypes (Windows seulement) ----------------------------------------------

if IS_WINDOWS:  # pragma: no cover - exercé par la suite Windows
    import ctypes
    import msvcrt
    import subprocess
    from ctypes import wintypes as W

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _P = ctypes.c_void_p
    _INVALID = W.HANDLE(-1).value

    CREATE_SUSPENDED = 0x4
    CREATE_UNICODE_ENVIRONMENT = 0x400
    CREATE_NO_WINDOW = 0x08000000
    EXTENDED_STARTUPINFO_PRESENT = 0x00080000
    STARTF_USESTDHANDLES = 0x100
    PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x20002
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    WAIT_TIMEOUT = 0x102
    LABEL_SECURITY_INFORMATION = 0x10
    SE_FILE_OBJECT = 1
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    # Lecture (FILE_LIST_DIRECTORY / FILE_READ_DATA) + attributs : 0x80 seul
    # n'entre pas dans le contrôle de partage (M-g, premier essai).
    HOLD_ACCESS = 0x1 | 0x80
    FILE_SHARE_READ_WRITE = 0x1 | 0x2

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [("cb", W.DWORD), ("lpReserved", W.LPWSTR), ("lpDesktop", W.LPWSTR), ("lpTitle", W.LPWSTR),
                    ("dwX", W.DWORD), ("dwY", W.DWORD), ("dwXSize", W.DWORD), ("dwYSize", W.DWORD),
                    ("dwXCountChars", W.DWORD), ("dwYCountChars", W.DWORD), ("dwFillAttribute", W.DWORD),
                    ("dwFlags", W.DWORD), ("wShowWindow", W.WORD), ("cbReserved2", W.WORD),
                    ("lpReserved2", _P), ("hStdInput", W.HANDLE), ("hStdOutput", W.HANDLE),
                    ("hStdError", W.HANDLE)]

    class _STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", _P)]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("hProcess", W.HANDLE), ("hThread", W.HANDLE), ("dwProcessId", W.DWORD),
                    ("dwThreadId", W.DWORD)]

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("nLength", W.DWORD), ("lpSecurityDescriptor", _P), ("bInheritHandle", W.BOOL)]

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", _P), ("Attributes", W.DWORD)]

    class _TOKEN_MANDATORY_LABEL(ctypes.Structure):
        _fields_ = [("Label", _SID_AND_ATTRIBUTES)]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", W.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", W.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", W.DWORD), ("SchedulingClass", W.DWORD)]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount",
                                                    "OtherOperationCount", "ReadTransferCount",
                                                    "WriteTransferCount", "OtherTransferCount")]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION), ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
        _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                    ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                    ("TotalPageFaultCount", W.DWORD), ("TotalProcesses", W.DWORD),
                    ("ActiveProcesses", W.DWORD), ("TotalTerminatedProcesses", W.DWORD)]

    # Signatures complètes : sans argtypes, un HANDLE 64 bits passerait tronqué.
    _k32.GetCurrentProcess.restype = W.HANDLE
    _k32.CloseHandle.argtypes = [W.HANDLE]
    _k32.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
    _k32.WaitForSingleObject.restype = W.DWORD
    _k32.GetExitCodeProcess.argtypes = [W.HANDLE, ctypes.POINTER(W.DWORD)]
    _k32.TerminateProcess.argtypes = [W.HANDLE, ctypes.c_uint]
    _k32.ResumeThread.argtypes = [W.HANDLE]
    _k32.ResumeThread.restype = W.DWORD
    _k32.CreatePipe.argtypes = [ctypes.POINTER(W.HANDLE), ctypes.POINTER(W.HANDLE), _P, W.DWORD]
    _k32.SetHandleInformation.argtypes = [W.HANDLE, W.DWORD, W.DWORD]
    _k32.CreateFileW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, _P, W.DWORD, W.DWORD, W.HANDLE]
    _k32.CreateFileW.restype = W.HANDLE
    _k32.InitializeProcThreadAttributeList.argtypes = [_P, W.DWORD, W.DWORD, ctypes.POINTER(ctypes.c_size_t)]
    _k32.UpdateProcThreadAttribute.argtypes = [_P, W.DWORD, ctypes.c_size_t, _P, ctypes.c_size_t, _P, _P]
    _k32.DeleteProcThreadAttributeList.argtypes = [_P]
    _k32.CreateJobObjectW.argtypes = [_P, W.LPCWSTR]
    _k32.CreateJobObjectW.restype = W.HANDLE
    _k32.SetInformationJobObject.argtypes = [W.HANDLE, ctypes.c_int, _P, W.DWORD]
    _k32.QueryInformationJobObject.argtypes = [W.HANDLE, ctypes.c_int, _P, W.DWORD, _P]
    _k32.AssignProcessToJobObject.argtypes = [W.HANDLE, W.HANDLE]
    _k32.TerminateJobObject.argtypes = [W.HANDLE, ctypes.c_uint]
    _k32.LocalFree.argtypes = [_P]
    _adv.OpenProcessToken.argtypes = [W.HANDLE, W.DWORD, ctypes.POINTER(W.HANDLE)]
    _adv.CreateRestrictedToken.argtypes = [W.HANDLE, W.DWORD, W.DWORD, _P, W.DWORD, _P, W.DWORD, _P,
                                           ctypes.POINTER(W.HANDLE)]
    _adv.ConvertStringSidToSidW.argtypes = [W.LPCWSTR, ctypes.POINTER(_P)]
    _adv.GetLengthSid.argtypes = [_P]
    _adv.GetLengthSid.restype = W.DWORD
    _adv.SetTokenInformation.argtypes = [W.HANDLE, ctypes.c_int, _P, W.DWORD]
    _adv.CreateProcessAsUserW.argtypes = [W.HANDLE, W.LPCWSTR, W.LPWSTR, _P, _P, W.BOOL, W.DWORD, _P,
                                          W.LPCWSTR, _P, _P]
    _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [W.LPCWSTR, W.DWORD,
                                                                          ctypes.POINTER(_P), _P]
    _adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [_P, W.DWORD, W.DWORD,
                                                                          ctypes.POINTER(W.LPWSTR), _P]
    _adv.GetSecurityDescriptorSacl.argtypes = [_P, ctypes.POINTER(W.BOOL), ctypes.POINTER(_P),
                                               ctypes.POINTER(W.BOOL)]
    _adv.SetNamedSecurityInfoW.argtypes = [W.LPWSTR, ctypes.c_int, W.DWORD, _P, _P, _P, _P]
    _adv.SetNamedSecurityInfoW.restype = W.DWORD
    _adv.GetNamedSecurityInfoW.argtypes = [W.LPCWSTR, ctypes.c_int, W.DWORD, _P, _P, _P, _P,
                                           ctypes.POINTER(_P)]
    _adv.GetNamedSecurityInfoW.restype = W.DWORD

    def _fail(what: str) -> LaunchFailed:
        err = ctypes.get_last_error()
        return LaunchFailed(f"{what} (erreur Windows {err})")

    def _token(level: str) -> Any:
        """Jeton primaire du proxy, restreint, étiqueté au niveau `level`.
        Restreint par DISABLE_MAX_PRIVILEGE (relecture S4-4) : la commande ne
        garde que SeChangeNotifyPrivilege, quels que soient les privilèges du
        proxy (lancé élevé : sauvegarde, restauration, débogage…)."""
        own = W.HANDLE()
        # TOKEN_ASSIGN_PRIMARY | TOKEN_DUPLICATE | TOKEN_QUERY | TOKEN_ADJUST_DEFAULT
        if not _adv.OpenProcessToken(_k32.GetCurrentProcess(), 0x1 | 0x2 | 0x8 | 0x80, ctypes.byref(own)):
            raise _fail("jeton du serveur illisible (OpenProcessToken)")
        new = W.HANDLE()
        try:
            # DISABLE_MAX_PRIVILEGE = 0x1 ; jeton du même type (primaire).
            if not _adv.CreateRestrictedToken(own, 0x1, 0, None, 0, None, 0, None, ctypes.byref(new)):
                raise _fail("jeton restreint impossible (CreateRestrictedToken)")
        finally:
            _k32.CloseHandle(own)
        sid = _P()
        if not _adv.ConvertStringSidToSidW(IL_SIDS[level], ctypes.byref(sid)):
            err = _fail("SID d'intégrité invalide")  # code lu avant CloseHandle
            _k32.CloseHandle(new)
            raise err
        try:
            tml = _TOKEN_MANDATORY_LABEL(_SID_AND_ATTRIBUTES(sid, 0x20))  # SE_GROUP_INTEGRITY
            # TokenIntegrityLevel = 25
            if not _adv.SetTokenInformation(new, 25, ctypes.byref(tml),
                                            ctypes.sizeof(tml) + _adv.GetLengthSid(sid)):
                err = _fail(f"jeton d'intégrité {level} impossible (SetTokenInformation)")
                _k32.CloseHandle(new)
                raise err
        finally:
            _k32.LocalFree(sid)
        return new

    def _job() -> Any:
        job = _k32.CreateJobObjectW(None, None)
        if not job:
            raise _fail("Job Object impossible (CreateJobObjectW)")
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        # JobObjectExtendedLimitInformation = 9
        if not _k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            err = _fail("Job Object impossible (SetInformationJobObject)")
            _k32.CloseHandle(job)
            raise err
        return job

    def _pipe() -> tuple[Any, Any]:
        sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
        r, w = W.HANDLE(), W.HANDLE()
        if not _k32.CreatePipe(ctypes.byref(r), ctypes.byref(w), ctypes.byref(sa), 0):
            raise _fail("tube impossible (CreatePipe)")
        _k32.SetHandleInformation(r, 1, 0)  # côté lecture : jamais hérité
        return r, w

    def _nul() -> Any:
        sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
        h = _k32.CreateFileW("NUL", 0x80000000, 3, ctypes.byref(sa), 3, 0, None)
        if h in (None, _INVALID):
            raise _fail("NUL illisible (CreateFileW)")
        return W.HANDLE(h)

    def _env_block(env: dict[str, str]) -> Any:
        # Bloc trié sans égard à la casse, comme l'exige CreateProcess.
        text = "\0".join(f"{k}={v}" for k, v in sorted(env.items(), key=lambda kv: kv[0].upper())) + "\0\0"
        return ctypes.create_unicode_buffer(text)

    def _sacl(sddl: str) -> tuple[Any, Any]:
        sd = _P()
        if not _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
            raise OSError(ctypes.get_last_error(), f"descripteur invalide : {sddl}")
        present, defaulted, sacl = W.BOOL(), W.BOOL(), _P()
        if not _adv.GetSecurityDescriptorSacl(sd, ctypes.byref(present), ctypes.byref(sacl),
                                              ctypes.byref(defaulted)):
            err = ctypes.get_last_error()
            _k32.LocalFree(sd)
            raise OSError(err, "GetSecurityDescriptorSacl")
        return sd, sacl

    def _set_sacl(path: str, sddl: str) -> None:
        sd, sacl = _sacl(sddl)
        try:
            # Ni PROTECTED ni UNPROTECTED : exigent SeSecurityPrivilege (1314).
            rc = _adv.SetNamedSecurityInfoW(path, SE_FILE_OBJECT, LABEL_SECURITY_INFORMATION,
                                            None, None, None, sacl)
        finally:
            _k32.LocalFree(sd)
        if rc:
            raise OSError(rc, f"étiquette impossible à poser ({rc}) : {path}")

    def read_label(path: str) -> Label:
        sd = _P()
        rc = _adv.GetNamedSecurityInfoW(path, SE_FILE_OBJECT, LABEL_SECURITY_INFORMATION, None, None, None,
                                        None, ctypes.byref(sd))
        if rc:
            raise OSError(rc, f"étiquette illisible ({rc}) : {path}")
        text = W.LPWSTR()
        try:
            ok = _adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, 1, LABEL_SECURITY_INFORMATION,
                                                                           ctypes.byref(text), None)
            if not ok:
                raise OSError(ctypes.get_last_error(), f"étiquette illisible : {path}")
            sddl = text.value or ""
            _k32.LocalFree(ctypes.cast(text, _P))
        finally:
            _k32.LocalFree(sd)
        return parse_label(sddl)

    def set_label(path: str, level: str, inherit: bool = True) -> None:
        """Étiquette explicite NO_WRITE_UP ; `(OI)(CI)` sur un dossier : posée
        aussi sur tout ce qu'il contient (propagation, ~15 s pour 100 000
        fichiers, M-b)."""
        flags = "OICI" if inherit else ""
        _set_sacl(path, f"S:(ML;{flags};NW;;;{_IL_SDDL[level]})")

    def clear_label(path: str) -> None:
        """Retire l'étiquette explicite : l'objet hérite de nouveau de son
        parent (propagé au contenu)."""
        _set_sacl(path, "S:")

    def hold(path: str) -> Any:
        """Handle en lecture sans `FILE_SHARE_DELETE` sur `path` (dossier ou
        fichier, le lien lui-même s'il en est un) ; à fermer par `release`."""
        h = _k32.CreateFileW(path, HOLD_ACCESS, FILE_SHARE_READ_WRITE, None, 3,
                             FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, None)
        if h in (None, _INVALID):
            raise OSError(ctypes.get_last_error(), f"impossible de tenir {path}")
        return W.HANDLE(h)

    def release(handle: Any) -> None:
        _k32.CloseHandle(handle)

    _k32.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
    _k32.OpenProcess.restype = W.HANDLE
    _k32.IsProcessInJob.argtypes = [W.HANDLE, W.HANDLE, ctypes.POINTER(W.BOOL)]
    _iphlp = ctypes.WinDLL("iphlpapi", use_last_error=True)
    _iphlp.GetExtendedTcpTable.argtypes = [_P, ctypes.POINTER(W.DWORD), W.BOOL, W.ULONG, ctypes.c_int, W.ULONG]
    _iphlp.GetExtendedTcpTable.restype = W.DWORD

    def _tcp_table(family: int) -> bytes:
        # TCP_TABLE_OWNER_PID_CONNECTIONS = 4 ; ERROR_INSUFFICIENT_BUFFER = 122
        size = W.DWORD(0)
        _iphlp.GetExtendedTcpTable(None, ctypes.byref(size), False, family, 4, 0)
        for _ in range(5):
            buf = ctypes.create_string_buffer(size.value + 4096)
            size = W.DWORD(len(buf))
            rc = _iphlp.GetExtendedTcpTable(buf, ctypes.byref(size), False, family, 4, 0)
            if rc == 0:
                return buf.raw[: size.value]
            if rc != 122:
                break
        return b""

    def _peer_pid(host: str, port: int, server_port: int) -> int | None:
        """PID du processus qui tient la connexion `host:port` → `server_port`
        (table TCP du système), ou None."""
        import ipaddress
        import struct

        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return None
        v4 = ip.version == 4 or getattr(ip, "ipv4_mapped", None) is not None
        if v4:
            want = (ip.ipv4_mapped if ip.version == 6 else ip).packed
            table = _tcp_table(2)  # AF_INET
            # MIB_TCPROW_OWNER_PID : état, adresse locale, port local, adresse
            # distante, port distant, PID (6 DWORD ; ports réseau sur 16 bits bas).
            row, offset = 24, 4
            for i in range(struct.unpack_from("<I", table, 0)[0] if len(table) >= 4 else 0):
                _, laddr, lport, _, rport, pid = struct.unpack_from("<6I", table, offset + i * row)
                if (struct.pack("<I", laddr) == want and _port(lport) == port and _port(rport) == server_port):
                    return pid
            return None
        table = _tcp_table(23)  # AF_INET6
        # MIB_TCP6ROW_OWNER_PID : adresse locale (16), portée, port, adresse
        # distante (16), portée, port, état, PID.
        row, offset = 56, 4
        for i in range(struct.unpack_from("<I", table, 0)[0] if len(table) >= 4 else 0):
            base = offset + i * row
            laddr = table[base: base + 16]
            _, lport = struct.unpack_from("<2I", table, base + 16)
            _, rport, _, pid = struct.unpack_from("<4I", table, base + 40)
            if laddr == ip.packed and _port(lport) == port and _port(rport) == server_port:
                return pid
        return None

    def _port(raw: int) -> int:
        return ((raw & 0xFF) << 8) | ((raw >> 8) & 0xFF)

    def _in_jobs(pid: int, jobs: list[int]) -> bool:
        # PROCESS_QUERY_LIMITED_INFORMATION ; illisible = fermé.
        h = _k32.OpenProcess(0x1000, False, pid)
        if not h:
            return True
        try:
            for job in jobs:
                inside = W.BOOL()
                if not _k32.IsProcessInJob(h, W.HANDLE(job), ctypes.byref(inside)) or inside.value:
                    return True
            return False
        finally:
            _k32.CloseHandle(h)

    class Proc:
        """Une commande lancée en Low IL dans son Job (lancement suspendu)."""

        def __init__(self, application: str, argv: list[str], cwd: str, env: dict[str, str],
                     level: str = "low") -> None:
            self.job = None
            self.pi = _PROCESS_INFORMATION()
            token = _token(level)
            held: list[Any] = [token]
            attrs = None
            try:
                stdin = _nul()
                held.append(stdin)
                out_r, out_w = _pipe()
                held.append(out_w)
                self._readers_h = (out_r,)  # fermé par l'`except` si la suite échoue
                err_r, err_w = _pipe()
                held.append(err_w)
                self._readers_h = (out_r, err_r)
                self.job = _job()
                with _LIVE_LOCK:
                    _LIVE_JOBS[int(self.job)] = None
                handles = (W.HANDLE * 3)(stdin, out_w, err_w)
                size = ctypes.c_size_t()
                _k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
                attrs = ctypes.create_string_buffer(size.value)
                if not _k32.InitializeProcThreadAttributeList(attrs, 1, 0, ctypes.byref(size)):
                    attrs = None
                    raise _fail("liste d'attributs impossible")
                if not _k32.UpdateProcThreadAttribute(attrs, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handles,
                                                      ctypes.sizeof(handles), None, None):
                    raise _fail("liste de handles impossible")
                si = _STARTUPINFOEXW()
                si.StartupInfo.cb = ctypes.sizeof(si)
                si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
                si.StartupInfo.hStdInput, si.StartupInfo.hStdOutput, si.StartupInfo.hStdError = stdin, out_w, err_w
                si.lpAttributeList = ctypes.cast(attrs, _P)
                cmdline = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
                flags = EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT | CREATE_NO_WINDOW | CREATE_SUSPENDED
                block = _env_block(env)
                if not _adv.CreateProcessAsUserW(token, application, cmdline, None, None, True, flags, block, cwd,
                                                 ctypes.byref(si), ctypes.byref(self.pi)):
                    raise _fail("création du processus impossible (CreateProcessAsUserW)")
                if not _k32.AssignProcessToJobObject(self.job, self.pi.hProcess):
                    err = _fail("assignation au Job Object impossible")
                    # F9 : suspendu, rien n'a tourné ; jamais de relance sans Job.
                    _k32.TerminateProcess(self.pi.hProcess, 1)
                    _k32.WaitForSingleObject(self.pi.hProcess, 5000)
                    raise err
                if _k32.ResumeThread(self.pi.hThread) == 0xFFFFFFFF:
                    err = _fail("reprise du processus impossible (ResumeThread)")
                    _k32.TerminateJobObject(self.job, 1)
                    raise err
            except BaseException:
                for h in getattr(self, "_readers_h", ()):
                    _k32.CloseHandle(h)
                self._close_process()
                raise
            finally:
                if attrs is not None:
                    _k32.DeleteProcThreadAttributeList(attrs)
                # Côtés hérités fermés dans le proxy : seul l'enfant (et le Job)
                # les tient ; la fin de tous les détenteurs donne EOF.
                for h in held:
                    _k32.CloseHandle(h)
            out_r, err_r = self._readers_h
            self.stdout = os.fdopen(msvcrt.open_osfhandle(out_r.value, os.O_RDONLY), "rb", buffering=0)
            self.stderr = os.fdopen(msvcrt.open_osfhandle(err_r.value, os.O_RDONLY), "rb", buffering=0)

        @property
        def pid(self) -> int:
            return int(self.pi.dwProcessId)

        def wait(self, timeout_s: float | None) -> int | None:
            """Code de sortie de bash, ou None à l'échéance."""
            ms = 0xFFFFFFFF if timeout_s is None else max(0, int(timeout_s * 1000))
            if _k32.WaitForSingleObject(self.pi.hProcess, ms) == WAIT_TIMEOUT:
                return None
            code = W.DWORD()
            _k32.GetExitCodeProcess(self.pi.hProcess, ctypes.byref(code))
            value = int(code.value)
            return value - (1 << 32) if value >= 1 << 31 else value

        def active(self) -> int:
            acc = _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
            _k32.QueryInformationJobObject(self.job, 1, ctypes.byref(acc), ctypes.sizeof(acc), None)
            return int(acc.ActiveProcesses)

        def terminate(self) -> None:
            """Le Job entier : bash et tout descendant, détaché compris."""
            if self.job:
                _k32.TerminateJobObject(self.job, 1)

        def _close_process(self) -> None:
            for name in ("hProcess", "hThread"):
                h = getattr(self.pi, name)
                if h:
                    _k32.CloseHandle(h)
                    setattr(self.pi, name, None)
            if self.job:
                with _LIVE_LOCK:
                    _LIVE_JOBS.pop(int(self.job), None)
                _k32.CloseHandle(self.job)  # KILL_ON_JOB_CLOSE : tue ce qui resterait
                self.job = None

        def close(self) -> None:
            self._close_process()


# -- inventaire des étiquettes (F5 (i)) ----------------------------------------


@dataclass
class _Ops:
    """Primitives d'étiquetage, injectables (tests purs hors Windows)."""

    read: Callable[[str], Label]
    set: Callable[[str, str, bool], None]
    clear: Callable[[str], None]


def _native_ops() -> _Ops:  # pragma: no cover - Windows
    return _Ops(read_label, set_label, clear_label)


def hold_inventory(path: str) -> Any | None:
    """Verrou exclusif de l'inventaire `path` (`<path>.lock`), tenu tant que le
    descripteur rendu reste ouvert ; None s'il est tenu ailleurs (seconde
    relecture, n° 12 : un AUTRE proxy du même clone — une suite de tests, un
    proxy de test — partage `state/local/labels.json` et retirait les
    étiquettes du proxy en service). Non bloquant. `msvcrt.locking` sous
    Windows, `flock` ailleurs (tests). Partagé dans un même processus (deux
    entrées `local` d'un proxy, accepté) : le second détenteur reçoit une
    prise sans effet, le verrou reste au premier."""
    key = os.path.normcase(os.path.realpath(path))
    with _HELD_LOCK:
        if key in _HELD:
            return _SharedHold()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        handle = _InventoryHold(open(path + ".lock", "a+b"), key)
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.file.seek(0)
                msvcrt.locking(handle.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.file.close()
            return None
        _HELD[key] = handle
        return handle


_HELD: dict[str, Any] = {}
_HELD_LOCK = threading.Lock()


class _InventoryHold:
    def __init__(self, file: Any, key: str) -> None:
        self.file, self.key = file, key

    def close(self) -> None:
        with _HELD_LOCK:
            if _HELD.get(self.key) is self:
                del _HELD[self.key]
            self.file.close()


class _SharedHold:
    def close(self) -> None:
        pass


INVENTORY_BUSY = ("inventaire des étiquettes tenu par un autre proxy qui partage cet état "
                  "(même clone, ou même MIAOU_LOCAL_STATE_DIR)")


@dataclass
class LabelBook:
    """Étiquettes posées par le serveur, et leur inventaire
    `state/local/labels.json`, écrit AVANT chaque pose et chaque retrait : un
    arrêt brutal laisse une entrée `posing` ou `removing`, reprise au
    démarrage suivant. Seul ce que l'inventaire dit posé par nous est retiré ;
    une racine déjà Low avant nous n'est jamais touchée.

    - `targets` : racines à étiqueter Low (plafond au-dessus de `read-only`,
      famille `shell` active) ;
    - `protected` : dossiers qui ne doivent pas hériter de la Low d'une racine
      (clone du proxy, `%APPDATA%`, `%LOCALAPPDATA%`, `.ssh`, `.gnupg`) :
      Medium explicite quand ils sont sous une racine étiquetée ;
    - `work` : dossier de TOUS les dossiers de travail, Low explicite [choix :
      Low plutôt qu'Untrusted, le niveau des commandes ; rien ne gagne à
      l'ouvrir plus bas] — posé après les Medium, il l'emporte quand l'état
      du proxy est sous une racine.

    La pose d'une racine se fait en tâche de fond (`start`) : le démarrage du
    proxy n'attend pas ; `pending(root)` dit qu'une commande y est refusée
    pour l'instant."""

    path: str
    targets: list[str]
    protected: list[str]
    work: str
    within: Callable[[str, str], bool]
    ops: _Ops | None = None
    log: Callable[[str], None] = lambda _msg: None
    data: dict[str, Any] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _pending: set[str] = field(default_factory=set)
    _failed: dict[str, str] = field(default_factory=dict)
    _thread: threading.Thread | None = None
    # Verrou de l'inventaire (`hold_inventory`), gardé ouvert par le livre ;
    # `release_when_done` : rendu à la fin des poses et retraits (ménage
    # d'un proxy sans entrée `local`), sinon tenu jusqu'à la fin du processus.
    hold: Any = None
    release_when_done: bool = False

    def __post_init__(self) -> None:
        if self.ops is None:
            self.ops = _native_ops()
        self.data = self._load()

    # -- inventaire ---------------------------------------------------------------

    def _load(self) -> dict[str, Any]:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError) as e:
            # Illisible : rien n'est retiré (on ne sait plus ce qui est à nous),
            # le fichier est mis de côté. [choix, échoue fermé]
            self.log(f"inventaire des étiquettes illisible ({e}) : mis de côté, rien n'est retiré")
            try:
                os.replace(self.path, self.path + f".bad-{int(time.time())}")
            except OSError:
                pass
            data = {}
        if not isinstance(data, dict):
            data = {}
        roots = data.get("roots")
        medium = data.get("medium")
        return {
            "roots": {k: v for k, v in roots.items() if isinstance(k, str) and v in ("posing", "done", "removing")}
            if isinstance(roots, dict) else {},
            "medium": [p for p in medium if isinstance(p, str)] if isinstance(medium, list) else [],
            "work": data.get("work") if isinstance(data.get("work"), str) else None,
        }

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, self.path)

    # -- état ----------------------------------------------------------------------

    def pending(self, root: str) -> str | None:
        """Raison de refuser une commande dans `root` pour l'instant, ou None."""
        with self._lock:
            if root in self._failed:
                return f"étiquetage de la racine en échec : {self._failed[root]}"
            if root in self._pending:
                return "étiquetage en cours"
            if "work" in self._failed:
                return f"étiquetage du dossier de travail en échec : {self._failed['work']}"
            if "protected" in self._failed:
                return f"protection d'un dossier en échec : {self._failed['protected']}"
            if "work" in self._pending:
                return "étiquetage du dossier de travail en cours"
        return None

    def fail_protected(self, why: str) -> None:
        """Un dossier protégé n'a pas pu être fermé : toute commande refusée
        jusqu'au redémarrage. [choix, échoue fermé]"""
        self.log(f"protection en échec : {why}")
        with self._lock:
            self._failed["protected"] = why

    def labeled(self) -> list[str]:
        """Racines étiquetées Low par le serveur, pose finie (`status.sandbox.labeled`)."""
        with self._lock:
            return sorted(r for r, state in self.data["roots"].items() if state == "done" and r in self.targets)

    # -- pose et retrait -------------------------------------------------------------

    def plan(self) -> list[tuple[str, str]]:
        """(action, chemin) dans l'ordre : retraits, poses de racines, puis
        Medium explicites des dossiers protégés, puis dossier de travail.
        Lit l'étiquette actuelle des racines nouvelles (jamais touchée si
        déjà Low)."""
        actions: list[tuple[str, str]] = []
        roots = self.data["roots"]
        for root, state in sorted(roots.items()):
            if root not in self.targets:
                actions.append(("remove", root))
        for root in self.targets:
            state = roots.get(root)
            if state == "done":
                try:
                    if writable_by_low(self.ops.read(root)):
                        continue
                except OSError:
                    pass
                actions.append(("pose", root))  # étiquette retirée entre-temps : reposée
            elif state in ("posing", "removing"):
                actions.append(("pose", root))  # interrompue : reprise
            else:
                try:
                    current = self.ops.read(root)
                except OSError as e:
                    actions.append(("fail", root + "\0" + str(e)))
                    continue
                if writable_by_low(current):
                    continue  # déjà Low avant nous : jamais touchée
                actions.append(("pose", root))
        for path in self.protected:
            if any(self.within(path, root) for root in self.targets):
                actions.append(("medium", path))
        if self.targets:
            actions.append(("work", self.work))
        elif self.data["work"]:
            actions.append(("unwork", self.data["work"]))  # plus aucune racine : rien de nous ne reste
        return actions

    def start(self, background: bool = True) -> None:
        actions = self.plan()
        with self._lock:
            for action, path in actions:
                if action == "pose":
                    self._pending.add(path)
                elif action == "fail":
                    root, _, why = path.partition("\0")
                    self._failed[root] = why
            if self.targets:
                self._pending.add("work")
        if background:
            self._thread = threading.Thread(target=self._run, args=(actions,), name="miaou-local-labels", daemon=True)
            self._thread.start()
        else:
            self._run(actions)

    def wait(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def _run(self, actions: list[tuple[str, str]]) -> None:
        try:
            self._run_actions(actions)
        finally:
            if self.release_when_done and self.hold is not None:
                self.hold.close()
                self.hold = None

    def _run_actions(self, actions: list[tuple[str, str]]) -> None:
        for action, path in actions:
            try:
                if action == "remove":
                    self._remove(path)
                elif action == "pose":
                    self._pose(path)
                elif action == "medium":
                    self.protect(path)
                elif action == "work":
                    self._work(path)
                elif action == "unwork":
                    if os.path.isdir(path):
                        self.ops.clear(path)
                    with self._lock:
                        self.data["work"] = None
                        self._save()
            except OSError as e:
                key = "work" if action in ("work", "unwork") else path
                self.log(f"étiquette ({action}) en échec sur {path} : {e}")
                with self._lock:
                    if action in ("pose", "work", "medium"):
                        # Un dossier protégé non fermé : TOUTES les commandes
                        # sont refusées, une commande lancée dans une autre
                        # racine pouvant écrire dans celle qui le contient.
                        # [choix, échoue fermé]
                        if action == "medium":
                            self._failed["protected"] = f"{path} : {e}"
                        else:
                            self._failed[key] = str(e)
                    self._pending.discard(key)

    def _pose(self, root: str) -> None:
        with self._lock:
            self.data["roots"][root] = "posing"
            self._save()
        started = time.monotonic()
        self.ops.set(root, "low", True)
        with self._lock:
            self.data["roots"][root] = "done"
            self._save()
            self._pending.discard(root)
        self.log(f"racine étiquetée Low en {time.monotonic() - started:.1f} s : {root}")

    def _remove(self, root: str) -> None:
        with self._lock:
            self.data["roots"][root] = "removing"
            self._save()
        if os.path.isdir(root):
            self.ops.clear(root)
        # Les Medium explicites posés sous cette racine (dossiers protégés,
        # `.git`) retournent à l'héritage : rien de nous ne reste.
        for path in [p for p in self.data["medium"] if self.within(p, root)]:
            try:
                if os.path.lexists(path):
                    self.ops.clear(path)
            except OSError as e:
                self.log(f"étiquette Medium non retirée de {path} : {e}")
            with self._lock:
                self.data["medium"].remove(path)
        with self._lock:
            del self.data["roots"][root]
            self._save()
        self.log(f"étiquette Low retirée : {root}")

    def _work(self, work: str) -> None:
        os.makedirs(work, exist_ok=True)
        current = self.ops.read(work)
        if not (current.explicit and current.level == "low"):
            with self._lock:
                self.data["work"] = work
                self._save()
            self.ops.set(work, "low", True)
        with self._lock:
            self._pending.discard("work")

    def ensure_medium(self, path: str, inherit: bool) -> None:
        """Medium explicite sur `path` (dossier protégé, `.git`), inscrit dans
        l'inventaire AVANT la pose ; rien si déjà là."""
        current = self.ops.read(path)
        if current.explicit and current.level == "medium":
            return
        with self._lock:
            if path not in self.data["medium"]:
                self.data["medium"].append(path)
                self._save()
        self.ops.set(path, "medium", inherit)

    def protect(self, path: str) -> None:
        """Ferme un dossier protégé sous une racine étiquetée.

        - absent : CRÉÉ vide puis Medium (relecture S4-1) — sinon une commande
          le crée, hérite la Low de sa racine et y écrit (`~/.ssh/config` à
          `ProxyCommand`) avant que le Medium posé après elle ne la fige ;
        - lien (jonction, lien symbolique) ou fichier : Medium sur l'objet
          lui-même, sans propagation (relecture S4-3 : jugé jusque-là par sa
          seule cible, le lien `~/.ssh` gardait la Low de sa racine et se
          laissait repointer). `SetNamedSecurityInfoW` ne suit pas le lien,
          mesuré sur jonction et lien symbolique (2026-12-14) ; le handle tenu
          par la commande en empêche le retrait ;
        - dossier : Medium propagé."""
        if not os.path.lexists(path):
            os.makedirs(path, exist_ok=True)
        if is_link(path) or not os.path.isdir(path):
            self.ensure_medium(path, inherit=False)
        else:
            self.ensure_medium(path, inherit=True)


# -- copie privée de Git (Git Bash en Low IL) --------------------------------------

# Le runtime MSYS ouvre ou crée un répertoire d'objets GLOBAL nommé d'après son
# installation (`\BaseNamedObjects\msys-2.0S5-<clef>`). Créé par un processus
# Medium (le Git Bash de l'utilisateur), il est fermé au Low : un bash Low de la
# même installation meurt au démarrage (0xC0000142, stderr
# `NtCreateDirectoryObject(...): 0xC0000022`, mesuré le 2026-12-14). Une copie
# de l'installation a sa propre clef, et donc son propre espace d'objets, que
# seules les commandes du serveur ouvrent : créé Low par la première d'entre
# elles (mesuré : bash de la copie lancé Low pendant qu'un Git Bash Medium
# tourne, code 0). Copie ENTIÈRE et non `usr` seul : git lance ses hooks et ses
# outils (`sh`, `ssh`, `perl`) depuis sa propre installation.

STATUS_DLL_INIT_FAILED = 0xC0000142
_GIT_COPY_SKIP = frozenset(n.casefold() for n in ("unins000.exe", "unins000.dat", "unins000.msg", "ReleaseNotes.html"))
_COMPLETE = ".miaou-complete"
MSYS_BLOCKED = (
    "Git Bash n'a pas pu démarrer en intégrité basse : un programme de Git for Windows "
    "lancé normalement (un terminal Git Bash, par exemple) tient l'espace d'objets partagé "
    "de cette installation de Git, fermé aux commandes du serveur. Commande non lancée ; "
    "fermer ces programmes, ou attendre la copie privée de Git du serveur, puis réessayer."
)


def msys_blocked_message(copy_failed: str | None) -> str:
    """Refus d'un démarrage bloqué. Copie privée en échec : le dire d'abord,
    avec sa cause — c'est elle qui fait servir le bash d'origine. Pur."""
    if not copy_failed:
        return MSYS_BLOCKED
    return (
        f"Git Bash n'a pas pu démarrer en intégrité basse : la copie privée de Git du "
        f"serveur a échoué ({copy_failed}), et l'installation d'origine, qui sert à sa "
        f"place, est tenue par un programme de Git for Windows lancé normalement (un "
        f"terminal Git Bash, par exemple). Commande non lancée ; fermer ces programmes, "
        f"ou relancer le proxy pour retenter la copie, puis réessayer."
    )


def msys_blocked(code: int | None, stderr: bytes) -> bool:
    """Bash mort au démarrage sur l'espace d'objets MSYS fermé au Low. Pur."""
    if code is None or (code & 0xFFFFFFFF) != STATUS_DLL_INIT_FAILED:
        return False
    return b"NtCreateDirectoryObject" in stderr and b"0xC0000022" in stderr


def git_top_of_bash(bash: str) -> str:
    """`<Git>` depuis `<Git>\\usr\\bin\\bash.exe`. Pur."""
    return os.path.dirname(os.path.dirname(os.path.dirname(bash)))


def git_install_key(top: str) -> str:
    """Empreinte du `msys-2.0.dll` ET de `git.exe` de l'installation : une
    mise à jour de Git qui ne touche pas la couche MSYS change quand même la
    clef, et la copie est refaite (relecture S4-7 : la dll seule laissait servir
    un vieux git). `git.exe` absent (installation partielle) : la dll seule."""
    import hashlib

    digest = hashlib.sha256()
    for rel in (("usr", "bin", "msys-2.0.dll"), ("mingw64", "bin", "git.exe")):
        path = os.path.join(top, *rel)
        if rel[-1] == "git.exe" and not os.path.isfile(path):
            continue
        digest.update("/".join(rel).encode() + b"\0")
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
    return digest.hexdigest()[:16]


# Nom d'une copie (clef) et d'une copie partielle : seuls noms que le ménage
# efface (relecture S4-5 : il effaçait TOUT ce qui n'était pas la clef du
# dossier, fichiers de l'utilisateur compris quand MIAOU_LOCAL_GIT_COPY_DIR
# désigne un dossier à lui).
_COPY_NAME = re.compile(r"^[0-9a-f]{16}$")
_PARTIAL_NAME = re.compile(r"^[0-9a-f]{16}\.partial-[0-9A-Za-z-]+$")

# Renommage de la copie finie : un antivirus garde ouverts, le temps de les
# analyser, des exécutables à peine écrits, et Windows refuse alors de renommer
# le dossier qui les contient (WinError 5, constaté sur un poste d'entreprise
# le 2026-12-16 : copie complète, renommage refusé). Quelques essais espacés,
# puis la copie sert sous son nom partiel.
_PUBLISH_DELAYS = (0.5, 1.0, 2.0, 4.0)
# Copie partielle complète laissée par un renommage refusé : reprise sur place
# (jamais renommée : un autre proxy peut s'en servir) une fois sa marque assez
# vieille pour que son auteur ait fini ses essais de renommage.
_ADOPT_AFTER_S = 60.0


def _complete(path: str) -> bool:
    return os.path.isfile(os.path.join(path, _COMPLETE))


@dataclass
class PrivateGit:
    """Copie de l'installation de Git sous `base/<clef>`, faite en tâche de fond
    au démarrage (`start`) ; `bash` rend le bash de la copie une fois finie,
    celui d'origine sinon. Pendant la copie, `pending` dit qu'une commande est
    refusée pour l'instant ; en échec, le bash d'origine sert, et un démarrage
    bloqué est reconnu après coup (`msys_blocked`). Les copies d'autres
    clefs (Git mis à jour) sont effacées une fois la nouvelle finie. Renommage
    final refusé (antivirus) : la copie sert sous son nom partiel, et les
    démarrages suivants la reprennent sur place au lieu de recopier."""

    source_bash: str
    base: str
    log: Callable[[str], None] = lambda _msg: None
    copytree: Callable[..., Any] | None = None
    replace: Callable[[str, str], Any] | None = None
    sleep: Callable[[float], Any] = time.sleep
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _ready: str | None = None
    _pending: bool = False
    _failed: str | None = None
    _thread: threading.Thread | None = None

    @property
    def bash(self) -> str:
        with self._lock:
            return self._ready or self.source_bash

    @property
    def failed(self) -> str | None:
        with self._lock:
            return self._failed

    def pending(self) -> str | None:
        with self._lock:
            return "copie privée de Git en cours de préparation (quelques secondes)" if self._pending else None

    def start(self, background: bool = True) -> None:
        with self._lock:
            self._pending = True
        if background:
            self._thread = threading.Thread(target=self._run, name="miaou-local-git-copy", daemon=True)
            self._thread.start()
        else:
            self._run()

    def wait(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def _run(self) -> None:
        import shutil

        try:
            top = git_top_of_bash(self.source_bash)
            key = git_install_key(top)
            dest = os.path.join(self.base, key)
            rel = os.path.relpath(self.source_bash, top)
            if _complete(dest):
                root = dest
            else:
                root = self._adoptable(key)
                if root is not None:
                    self.log(f"copie privée de Git reprise sous son nom partiel : {root}")
                else:
                    root = self._prepare(top, dest)
            bash = os.path.join(root, rel)
            if not os.path.isfile(bash):
                raise OSError(f"bash absent de la copie : {bash}")
            with self._lock:
                self._ready = bash
            self._sweep(key, keep=root)
        except (OSError, shutil.Error) as e:
            self.log(f"copie privée de Git en échec ({e}) : bash d'origine, refusé si un Git Bash tourne")
            with self._lock:
                self._failed = str(e)
        finally:
            with self._lock:
                self._pending = False

    def _prepare(self, top: str, dest: str) -> str:
        """Copie sous un nom partiel, marquée, puis renommée en `dest` ; rend le
        dossier qui sert. Copie en échec : le nom partiel est effacé."""
        import shutil

        started = time.monotonic()
        # Nom propre au processus : deux proxys (ou un proxy et une suite de
        # tests) peuvent préparer la même copie en même temps. Et à
        # l'instance : deux entrées `local` du même proxy préparent la même
        # copie en même temps (relecture S4-8).
        partial = f"{dest}.partial-{os.getpid()}-{secrets.token_hex(4)}"
        os.makedirs(self.base, exist_ok=True)
        try:
            (self.copytree or shutil.copytree)(
                top, partial, symlinks=True,
                ignore=lambda d, names: [n for n in names if d == top and n.casefold() in _GIT_COPY_SKIP])
            with open(os.path.join(partial, _COMPLETE), "w", encoding="utf-8") as f:
                f.write(top + "\n")
        except BaseException:
            shutil.rmtree(partial, ignore_errors=True)
            raise
        if os.path.lexists(dest) and not _complete(dest):
            shutil.rmtree(dest)  # reste d'une copie sans marque : jamais utilisée
        root = self._publish(partial, dest)
        self.log(f"copie privée de Git faite en {time.monotonic() - started:.1f} s : {root}")
        return root

    def _publish(self, partial: str, dest: str) -> str:
        """`partial` renommé en `dest`, essayé plusieurs fois si Windows le
        refuse (fichiers tenus par un antivirus) ; `dest` fini par un autre
        processus entre-temps : le sien sert. Refus persistant : `partial`
        sert tel quel. Toute autre erreur : `partial` effacé, erreur levée."""
        import shutil

        replace = self.replace or os.replace
        for delay in (*_PUBLISH_DELAYS, None):
            try:
                replace(partial, dest)
                return dest
            except OSError as e:
                if _complete(dest):
                    shutil.rmtree(partial, ignore_errors=True)  # un autre processus a fini avant
                    return dest
                if not isinstance(e, PermissionError):
                    shutil.rmtree(partial, ignore_errors=True)
                    raise
                if delay is None:
                    self.log(f"copie privée de Git non renommée ({e}) : servie sous son nom partiel")
                    return partial
                self.sleep(delay)
        raise AssertionError("inatteignable")

    def _adoptable(self, key: str) -> str | None:
        """Copie partielle COMPLÈTE de cette clef, marquée depuis plus de
        `_ADOPT_AFTER_S` (son auteur a fini de tenter le renommage), ou None."""
        try:
            names = sorted(os.listdir(self.base))
        except OSError:
            return None
        for name in names:
            path = os.path.join(self.base, name)
            if not (_PARTIAL_NAME.match(name) and name.startswith(key + ".")) or os.path.islink(path):
                continue
            try:
                age = time.time() - os.stat(os.path.join(path, _COMPLETE)).st_mtime
            except OSError:
                continue
            if age >= _ADOPT_AFTER_S:
                return path
        return None

    def _sweep(self, key: str, keep: str) -> None:
        """Copies FINIES d'autres clefs (Git mis à jour depuis : nom de clef ET
        marque de fin, sous son nom final ou partiel) et copies partielles
        inachevées abandonnées depuis plus d'une heure : effacées, au mieux (un
        fichier encore ouvert par une commande d'un autre proxy reste). Une
        copie partielle complète de la clef courante reste : elle peut servir
        sur place, ici ou à un autre proxy. Rien d'autre n'est touché."""
        import shutil

        for name in os.listdir(self.base):
            path = os.path.join(self.base, name)
            if name == key or path == keep or os.path.islink(path) or not os.path.isdir(path):
                continue
            if _COPY_NAME.match(name):
                if not _complete(path):
                    continue  # pas une copie à nous, ou une copie en cours de renommage
            elif _PARTIAL_NAME.match(name):
                if _complete(path):
                    if name.startswith(key + "."):
                        continue
                elif _younger_than(path, 3600):
                    continue
            else:
                continue
            shutil.rmtree(path, ignore_errors=True)


def _younger_than(path: str, seconds: float) -> bool:
    try:
        return time.time() - os.stat(path).st_mtime < seconds
    except OSError:
        return False
