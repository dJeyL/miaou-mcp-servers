"""Lanceur confiné Linux (lot AY-3, spec § 5) : applique un ruleset Landlock
déjà construit par le serveur, puis un filtre seccomp, puis `execv` la
commande.

Lancé par le serveur en `python -I -S <ce fichier> <fd> <réseau> <cibles> --
<argv…>` (cibles : PID et groupes que la commande ne doit pas signaler, O3) :
le serveur tourne avec des fils (uvicorn, `to_thread`), et un `preexec_fn`
après `fork` y risquerait un verrou ; un processus neuf n'a pas ce risque
(~14 ms mesurés avec `-S`). Bibliothèque standard SEULE : `-I -S` n'ajoute ni
le dossier du script ni les site-packages, et le dossier du proxy n'est plus
lisible une fois le ruleset appliqué — d'où aussi les constantes recopiées ici
plutôt qu'importées (`sandbox_linux` les importe d'ici).

Ordre : `PR_SET_NO_NEW_PRIVS` (exigé par les deux), `landlock_restrict_self`
sur le fd hérité, filtre seccomp, `execv`. Tout échec sort en code 125 avec
un message sur stderr, sans lancer la commande.

Filtre seccomp (sondes du banc Linux, P1-P4) : `socket()` permis pour
`AF_INET`/`AF_INET6` en `SOCK_STREAM` (Landlock juge ensuite le port :
aucun n'est accordé réseau coupé), et en `SOCK_DGRAM` quand le réseau est
ouvert (DNS, E9) ; tout autre domaine `EPERM` — `AF_UNIX` compris : agent
SSH, `docker.sock`, bus de session (`systemd-run --user` écrivait hors
racine). `io_uring_setup` `EPERM` (`IORING_OP_SOCKET` contournerait
`socket()`) ; appels x32 `EPERM`. x86_64 seulement : toute autre architecture
est tuée (aarch64 sans banc, refusé en amont par `sandbox_linux`).

Signaux (O3) : `kill`, `tgkill`, `rt_sigqueueinfo`, `rt_tgsigqueueinfo` dont
la cible (premier argument, un entier : seccomp le lit) est le proxy, un de
ses ancêtres (PID 1 compris), un de leurs fils (`kill` vers le TID d'un fil
secondaire signale tout le processus), leur groupe ou `-1`, refusés — liste
relevée au lancement : un fil créé ensuite n'y est pas ; `tkill` (cible = un fil
quelconque, dont ceux du proxy) et `pidfd_send_signal` (un pidfd s'obtient
aussi en ouvrant `/proc/<pid>`) refusés en entier. Une commande signale
toujours ses propres processus ; les autres programmes de l'utilisateur
restent joignables avant l'ABI 6 de Landlock (limite dite).
"""

import ctypes
import os
import sys

SYS_LANDLOCK_RESTRICT_SELF = 446
PR_SET_NO_NEW_PRIVS = 38
PR_SET_SECCOMP = 22
SECCOMP_MODE_FILTER = 2

AUDIT_ARCH_X86_64 = 0xC000003E
NR_SOCKET = 41
NR_KILL = 62
NR_RT_SIGQUEUEINFO = 129
NR_TKILL = 200
NR_TGKILL = 234
NR_RT_TGSIGQUEUEINFO = 297
NR_PIDFD_SEND_SIGNAL = 424
NR_SETPGID = 109
NR_SETSID = 112
NR_IO_URING_SETUP = 425
X32_SYSCALL_BIT = 0x40000000
AF_INET, AF_INET6 = 2, 10
SOCK_STREAM, SOCK_DGRAM = 1, 2
IPPROTO_TCP, IPPROTO_UDP = 6, 17

RET_ALLOW = 0x7FFF0000
RET_KILL_PROCESS = 0x80000000
RET_EPERM = 0x00050000 | 1
LD_W_ABS, JEQ_K, JGE_K, RET_K, AND_K = 0x20, 0x15, 0x35, 0x06, 0x54

EXIT_CONFINE_FAILED = 125


class _SockFilter(ctypes.Structure):
    _fields_ = [("code", ctypes.c_uint16), ("jt", ctypes.c_uint8), ("jf", ctypes.c_uint8), ("k", ctypes.c_uint32)]


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_uint16), ("filter", ctypes.POINTER(_SockFilter))]


def _assemble(code: list) -> list:
    """Instructions à étiquettes → BPF : un saut nomme sa cible (chaîne) ;
    une entrée chaîne seule pose une étiquette."""
    labels, out = {}, []
    for item in code:
        if isinstance(item, str):
            labels[item] = len(out)
        else:
            out.append(item)
    prog = []
    for pc, (op, jt, jf, k) in enumerate(out):
        if isinstance(jt, str):
            jt = labels[jt] - pc - 1
        if isinstance(jf, str):
            jf = labels[jf] - pc - 1
        assert 0 <= jt < 256 and 0 <= jf < 256
        prog.append((op, jt, jf, k))
    return prog


def program(network: bool, protected: tuple = ()) -> list:
    """Filtre BPF (liste d'instructions), sans rien appliquer : testable.

    `setsid`/`setpgid` refusés : un processus qui quitte le groupe survit à
    la fin de la commande, et pouvait créer un dépôt APRÈS le parcours d'E10
    (relecture d'AY-3) ; bash non interactif n'en a pas besoin. Protocole de
    `socket()` contrôlé : 0 ou TCP en flux, 0 ou UDP en datagramme — MPTCP ou
    SCTP en `SOCK_STREAM` échapperaient au filtre TCP de Landlock."""
    code = [
        (LD_W_ABS, 0, 0, 4),                          # arch
        (JEQ_K, "nr", 0, AUDIT_ARCH_X86_64),
        (RET_K, 0, 0, RET_KILL_PROCESS),
        "nr",
        (LD_W_ABS, 0, 0, 0),                          # numéro d'appel
        (JGE_K, "deny", 0, X32_SYSCALL_BIT),
        (JEQ_K, "deny", 0, NR_IO_URING_SETUP),
        (JEQ_K, "deny", 0, NR_SETSID),
        (JEQ_K, "deny", 0, NR_SETPGID),
        (JEQ_K, "deny", 0, NR_TKILL),
        (JEQ_K, "deny", 0, NR_PIDFD_SEND_SIGNAL),
        (JEQ_K, "signal", 0, NR_KILL),
        (JEQ_K, "signal", 0, NR_TGKILL),
        (JEQ_K, "signal", 0, NR_RT_SIGQUEUEINFO),
        (JEQ_K, "signal", 0, NR_RT_TGSIGQUEUEINFO),
        (JEQ_K, 0, "allow", NR_SOCKET),
        (LD_W_ABS, 0, 0, 16),                         # args[0] : domaine
        (JEQ_K, "type", 0, AF_INET),
        (JEQ_K, "type", "deny", AF_INET6),
        "type",
        (LD_W_ABS, 0, 0, 24),                         # args[1] : type
        (AND_K, 0, 0, 0xF),                           # sans SOCK_NONBLOCK/CLOEXEC
        (JEQ_K, "stream", 0, SOCK_STREAM),
    ]
    if network:
        code += [(JEQ_K, "dgram", "deny", SOCK_DGRAM)]
    else:
        code += [(JEQ_K, "deny", "deny", SOCK_DGRAM)]
    code += [
        "stream",
        (LD_W_ABS, 0, 0, 32),                         # args[2] : protocole
        (JEQ_K, "allow", 0, 0),
        (JEQ_K, "allow", "deny", IPPROTO_TCP),
    ]
    if network:
        code += [
            "dgram",
            (LD_W_ABS, 0, 0, 32),
            (JEQ_K, "allow", 0, 0),
            (JEQ_K, "allow", "deny", IPPROTO_UDP),
        ]
    # Cible d'un signal : le noyau lit un `pid_t` (32 bits bas du registre).
    code += ["signal", (LD_W_ABS, 0, 0, 16)]
    code += [(JEQ_K, "deny", 0, int(target) & 0xFFFFFFFF) for target in protected]
    code += [(JEQ_K, "allow", "allow", 0)]
    code += ["allow", (RET_K, 0, 0, RET_ALLOW), "deny", (RET_K, 0, 0, RET_EPERM)]
    return _assemble(code)


def _fail(what: str, errno: int) -> None:
    sys.stderr.write(f"bac à sable : {what} en échec ({os.strerror(errno)}) ; commande non lancée\n")
    sys.stderr.flush()
    os._exit(EXIT_CONFINE_FAILED)


def main(argv: list) -> None:
    if len(argv) < 5 or argv[3] != "--":
        sys.stderr.write("usage : confine.py <fd> <0|1> <cibles> -- <argv…>\n")
        os._exit(EXIT_CONFINE_FAILED)
    fd, network, command = int(argv[0]), argv[1] == "1", argv[4:]
    protected = tuple(int(t) for t in argv[2].split(",") if t)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        _fail("PR_SET_NO_NEW_PRIVS", ctypes.get_errno())
    if libc.syscall(SYS_LANDLOCK_RESTRICT_SELF, fd, 0) != 0:
        _fail("landlock_restrict_self", ctypes.get_errno())
    os.close(fd)
    prog = program(network, protected)
    filters = (_SockFilter * len(prog))(*[_SockFilter(*i) for i in prog])
    fprog = _SockFprog(len(prog), filters)
    if libc.prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, ctypes.byref(fprog), 0, 0) != 0:
        _fail("seccomp", ctypes.get_errno())
    try:
        os.execv(command[0], command)
    except OSError as e:
        _fail(f"exec {command[0]}", e.errno or 0)


if __name__ == "__main__":
    main(sys.argv[1:])
