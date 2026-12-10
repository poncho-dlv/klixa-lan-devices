"""Persistance durable de l'état mesh : écriture atomique (fichier temporaire + fsync + rename), droits 0600.

Sans persistance fiable, une mutation mesh échoue AVANT l'émission : on évite ainsi la perte d'une DevKey ou la
réutilisation de numéros de séquence au prochain redémarrage."""
import asyncio
import concurrent.futures
import errno
import os
import time
import uuid
from pathlib import Path


def _fsync_directory(directory):
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


# Sous Windows, un antivirus, OneDrive ou un outil de sauvegarde peut tenir le fichier d'état ouvert un instant :
# `os.replace` échoue alors (PermissionError, WinError 5/32). On retente quelques fois avant de déclarer l'échec,
# environ 1,5 s au total. Exécuté dans un thread (make_state_writer) : l'attente ne gèle pas la boucle asyncio.
RENAME_RETRY_DELAYS_S = (0.025, 0.05, 0.1, 0.2, 0.4, 0.8)
_TRANSIENT_ERRNOS = {errno.EACCES, errno.EBUSY, errno.EPERM}
_TRANSIENT_WINERRORS = {5, 32, 33}


def _is_transient_rename_error(error):
    return (isinstance(error, PermissionError) or getattr(error, "winerror", None) in _TRANSIENT_WINERRORS
            or error.errno in _TRANSIENT_ERRNOS)


def _replace_with_retry(source, target, replace=os.replace, delays=RENAME_RETRY_DELAYS_S, sleep=time.sleep):
    for attempt in range(len(delays) + 1):
        try:
            replace(source, target)
            return
        except OSError as error:
            if attempt >= len(delays) or not _is_transient_rename_error(error):
                raise
            sleep(delays[attempt])


def atomic_write(file, content, *, replace=os.replace, delays=RENAME_RETRY_DELAYS_S, sleep=time.sleep):
    file = Path(file)
    directory = file.parent
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / f".{file.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(temporary, file, replace=replace, delays=delays, sleep=sleep)
        _fsync_directory(directory)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def load_persisted_state(file):
    """Renvoie le JSON de l'état ('' si le fichier n'existe pas encore). Lève si le fichier est illisible/vide."""
    file = Path(file)
    try:
        if os.name != "nt":
            os.chmod(file, 0o600)
        persisted = file.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except OSError as error:
        raise RuntimeError(f"État Mesh SmallRig illisible ({file}) : {error}") from error
    if not persisted:
        raise RuntimeError(f"État Mesh SmallRig illisible ({file}) : le fichier existe mais il est vide")
    return persisted


def make_state_writer(file, *, write_file=atomic_write):
    """Écrivain d'état SÉRIALISÉ : les écritures partent dans un thread unique, donc sur disque dans l'ordre des appels.

    Avec le pool par défaut, deux instantanés (borne SEQ H1 puis H2, par ex. un chemin d'erreur puis le Segment Ack
    en tâche de fond) pouvaient s'écrire dans deux threads : si H1 faisait son `os.replace` en dernier (fsync lent sur
    carte SD), le fichier gardait la borne la plus ANCIENNE et des SEQ déjà émis étaient réutilisés au redémarrage.
    `run_in_executor` soumet la tâche au moment de l'appel : l'ordre tient même si l'appelant est annulé ensuite."""
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="smallrig-state")

    async def write(mesh_state_json):
        await asyncio.get_running_loop().run_in_executor(executor, write_file, file, mesh_state_json + "\n")
    return write
