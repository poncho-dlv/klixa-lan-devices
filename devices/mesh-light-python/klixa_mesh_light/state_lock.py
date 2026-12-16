"""Verrou exclusif sur l'état mesh : un seul processus à la fois peut s'en servir.

Deux processus sur le même fichier d'état (`run` + `pair`/`forget`/`set`, ou l'agent Python et l'agent Node, qui
ont le même nom de fichier par défaut) gardent chacun une copie en mémoire et l'écrivent tour à tour : le dernier
écrit efface la lampe appairée par l'autre (DevKey perdue), recule l'adresse unicast et la borne des SEQ, et des
numéros de séquence déjà émis repartent (les lampes les ignorent). Revue 2026-12.

Format partagé avec l'agent Node (devices/mesh-light/src/state-lock.js) : fichier `<état>.lock` créé en exclusif,
contenu JSON `{pid, host, runtime, command, since}`. Un verrou dont le processus n'existe plus sur CETTE machine
est repris ; un verrou d'une autre machine (dossier partagé) ne l'est jamais automatiquement."""
import atexit
import json
import os
import socket
import time
from datetime import datetime, timezone
from pathlib import Path

UNREADABLE_LOCK_GRACE_S = 5.0


class StateLockedError(RuntimeError):
    def __init__(self, message, holder=None):
        super().__init__(message)
        self.code = "MESH_LIGHT_STATE_LOCKED"
        self.holder = holder


def _windows_process_alive(pid):
    # os.kill(pid, 0) TERMINE le processus sous Windows : on interroge l'API à la place.
    import ctypes

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.GetLastError() == 5  # ERROR_ACCESS_DENIED : le processus existe
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _process_alive(pid):
    if os.name == "nt":
        return _windows_process_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # existe, mais appartient à un autre utilisateur
    return True


def _read_lock(lock_file):
    try:
        return json.loads(Path(lock_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _is_stale(lock_file, holder, host, now):
    if not isinstance(holder, dict) or not isinstance(holder.get("pid"), int) or isinstance(holder.get("pid"), bool):
        # Contenu illisible : un processus tué entre la création et l'écriture du verrou. Délai de grâce pour ne
        # pas voler le verrou d'un processus en train de l'écrire.
        try:
            return now() - os.stat(lock_file).st_mtime > UNREADABLE_LOCK_GRACE_S
        except OSError:
            return True
    return holder.get("host") == host and not _process_alive(holder["pid"])


def _describe(holder):
    if not isinstance(holder, dict):
        return "un autre processus"
    what = " ".join(str(part) for part in (holder.get("runtime"), holder.get("command")) if part)
    where = f" sur {holder['host']}" if holder.get("host") else ""
    return f"{what or 'un autre processus'} (pid {holder.get('pid')}{where})"


class StateLock:
    def __init__(self, lock_file, pid):
        self.lock_file = lock_file
        self._pid = pid
        self._released = False

    def release(self):
        if self._released:
            return
        self._released = True
        atexit.unregister(self.release)
        # Ne retire que NOTRE verrou (pas celui d'un processus qui l'aurait repris).
        holder = _read_lock(self.lock_file)
        if isinstance(holder, dict) and holder.get("pid") == self._pid:
            try:
                os.unlink(self.lock_file)
            except OSError:
                pass


def acquire_state_lock(state_file, command="", host=None, pid=None, now=time.time):
    """Prend le verrou exclusif de l'état mesh, ou lève StateLockedError en nommant le processus qui le détient."""
    host = host or socket.gethostname()
    pid = os.getpid() if pid is None else pid
    lock_file = f"{Path(state_file)}.lock"
    content = json.dumps({
        "pid": pid, "host": host, "runtime": "python", "command": command,
        "since": datetime.fromtimestamp(now(), timezone.utc).isoformat(),
    }) + "\n"

    for attempt in range(2):
        try:
            Path(lock_file).parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(lock_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            holder = _read_lock(lock_file)
            if attempt == 0 and _is_stale(lock_file, holder, host, now):
                try:
                    os.unlink(lock_file)
                except OSError:
                    pass
                continue
            raise StateLockedError(
                f"État mesh déjà utilisé par {_describe(holder)} : arrêtez-le avant de lancer cette commande "
                f"(ex. systemctl stop klixa-mesh-light). Verrou : {lock_file}",
                holder,
            ) from None
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
        lock = StateLock(lock_file, pid)
        atexit.register(lock.release)
        return lock
    raise StateLockedError(f"État mesh verrouillé par un autre processus : {lock_file}")
