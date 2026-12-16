// Verrou exclusif sur l'état mesh : un seul processus à la fois peut s'en servir.
//
// Deux processus sur le même fichier d'état (`run` + `pair`/`forget`/`status`, ou l'agent
// Node et l'agent Python, qui ont le même nom de fichier par défaut) gardent chacun une
// copie en mémoire et l'écrivent tour à tour : le dernier écrit efface la lampe appairée
// par l'autre (DevKey perdue), recule l'adresse unicast et la borne des SEQ, et des numéros
// de séquence déjà émis repartent (les lampes les ignorent). Revue 2026-12.
//
// Format partagé avec l'agent Python (klixa_mesh_light/state_lock.py) : fichier
// `<état>.lock` créé en exclusif, contenu JSON `{ pid, host, runtime, command, since }`.
// Un verrou dont le processus n'existe plus sur CETTE machine est repris ; un verrou
// d'une autre machine (dossier partagé) n'est jamais repris automatiquement.
import fs from 'node:fs';
import os from 'node:os';

const UNREADABLE_LOCK_GRACE_MS = 5000;

function isProcessAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    // EPERM : le processus existe mais appartient à un autre utilisateur.
    return error?.code === 'EPERM';
  }
}

function readLock(lockFile) {
  try {
    return JSON.parse(fs.readFileSync(lockFile, 'utf8'));
  } catch {
    return null;
  }
}

function isStale(lockFile, holder, { host, now }) {
  if (!holder || !Number.isInteger(holder.pid)) {
    // Contenu illisible : un processus tué entre la création et l'écriture du verrou.
    // Délai de grâce pour ne pas voler le verrou d'un processus en train de l'écrire.
    try {
      return now() - fs.statSync(lockFile).mtimeMs > UNREADABLE_LOCK_GRACE_MS;
    } catch {
      return true;
    }
  }
  return holder.host === host && !isProcessAlive(holder.pid);
}

function describeHolder(holder) {
  if (!holder) return 'un autre processus';
  const what = [holder.runtime, holder.command].filter(Boolean).join(' ');
  return `${what || 'un autre processus'} (pid ${holder.pid}${holder.host ? ` sur ${holder.host}` : ''})`;
}

/**
 * Prend le verrou exclusif de l'état mesh `stateFile`, ou lève `MESH_LIGHT_STATE_LOCKED`
 * avec un message qui nomme le processus qui le détient.
 *
 * @param {string} stateFile Chemin absolu du fichier d'état mesh.
 * @param {{ command?: string, host?: string, pid?: number, now?: () => number }} [options]
 * @returns {{ lockFile: string, release: () => void }}
 */
export function acquireStateLock(stateFile, { command = '', host = os.hostname(), pid = process.pid, now = Date.now } = {}) {
  const lockFile = `${stateFile}.lock`;
  const content = `${JSON.stringify({ pid, host, runtime: 'node', command, since: new Date(now()).toISOString() })}\n`;

  for (let attempt = 0; attempt < 2; attempt += 1) {
    let descriptor;
    try {
      descriptor = fs.openSync(lockFile, 'wx', 0o600);
    } catch (error) {
      if (error?.code !== 'EEXIST') throw error;
      const holder = readLock(lockFile);
      if (attempt === 0 && isStale(lockFile, holder, { host, now })) {
        try { fs.unlinkSync(lockFile); } catch { /* déjà repris par un autre */ }
        continue;
      }
      const locked = new Error(
        `État mesh déjà utilisé par ${describeHolder(holder)} : arrêtez-le avant de lancer cette commande `
        + `(ex. systemctl stop klixa-mesh-light). Verrou : ${lockFile}`
      );
      locked.code = 'MESH_LIGHT_STATE_LOCKED';
      locked.holder = holder;
      throw locked;
    }
    try {
      fs.writeFileSync(descriptor, content, 'utf8');
    } finally {
      fs.closeSync(descriptor);
    }

    let released = false;
    const release = () => {
      if (released) return;
      released = true;
      process.removeListener('exit', release);
      // Ne retire que NOTRE verrou (pas celui d'un processus qui l'aurait repris).
      if (readLock(lockFile)?.pid === pid) {
        try { fs.unlinkSync(lockFile); } catch { /* déjà retiré */ }
      }
    };
    process.on('exit', release);
    return { lockFile, release };
  }
  // Atteint seulement si un autre processus reprend le verrou entre deux essais.
  const locked = new Error(`État mesh verrouillé par un autre processus : ${lockFile}`);
  locked.code = 'MESH_LIGHT_STATE_LOCKED';
  throw locked;
}
