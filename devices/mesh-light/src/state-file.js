import fs from 'node:fs';
import path from 'node:path';
import { randomUUID } from 'node:crypto';

function fsyncDirectory(directory) {
  if (process.platform === 'win32') return;
  const descriptor = fs.openSync(directory, 'r');
  try {
    fs.fsyncSync(descriptor);
  } finally {
    fs.closeSync(descriptor);
  }
}

// Sous Windows, un antivirus, OneDrive ou un outil de sauvegarde peut tenir le fichier
// d'état ouvert un instant : `rename` échoue alors en EPERM/EBUSY/EACCES. On retente
// quelques fois (comme graceful-fs) avant de déclarer l'échec, environ 1,5 s au total.
const TRANSIENT_RENAME_CODES = new Set(['EPERM', 'EBUSY', 'EACCES']);
const RENAME_RETRY_DELAYS_MS = [25, 50, 100, 200, 400, 800];

async function renameWithRetry(from, to, { rename = fs.renameSync, delays = RENAME_RETRY_DELAYS_MS, sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms)) } = {}) {
  for (let attempt = 0; ; attempt += 1) {
    try {
      rename(from, to);
      return;
    } catch (error) {
      if (!TRANSIENT_RENAME_CODES.has(error?.code) || attempt >= delays.length) throw error;
      await sleep(delays[attempt]);
    }
  }
}

/**
 * Écrit `content` dans `file` de façon atomique (temporaire 0600, fsync, rename, fsync du
 * dossier). `options.rename`/`options.sleep` ne servent qu'aux tests.
 */
export async function atomicWrite(file, content, options = {}) {
  const directory = path.dirname(file);
  fs.mkdirSync(directory, { recursive: true });
  const temporary = path.join(directory, `.${path.basename(file)}.${process.pid}.${randomUUID()}.tmp`);
  let descriptor;
  try {
    descriptor = fs.openSync(temporary, 'wx', 0o600);
    fs.writeFileSync(descriptor, content, 'utf8');
    fs.fsyncSync(descriptor);
    fs.closeSync(descriptor);
    descriptor = undefined;
    await renameWithRetry(temporary, file, options);
    fsyncDirectory(directory);
  } catch (error) {
    if (descriptor !== undefined) {
      try { fs.closeSync(descriptor); } catch { /* déjà fermé */ }
    }
    try { fs.unlinkSync(temporary); } catch { /* rien à nettoyer */ }
    throw error;
  }
}

/**
 * Branche une persistance durable pour le mode headless. Sans fichier explicite,
 * toute mutation Mesh échoue avant l'émission afin d'éviter perte de DevKey ou
 * réutilisation des SEQ au prochain redémarrage.
 */
export function configureHeadlessMeshLightState(meshLightConfig, { cwd = process.cwd() } = {}) {
  if (!meshLightConfig?.enabled) return meshLightConfig;

  const configuredPath = String(meshLightConfig.meshStateFile || '').trim();
  if (!configuredPath) {
    meshLightConfig.onStateChange = async () => {
      const error = new Error('MESH_LIGHT_MESH_STATE_FILE est obligatoire en mode headless pour persister les clés et séquences Mesh');
      error.code = 'MESH_LIGHT_STATE_FILE_REQUIRED';
      throw error;
    };
    return meshLightConfig;
  }

  const file = path.resolve(cwd, configuredPath);
  try {
    fs.chmodSync(file, 0o600);
    const persisted = fs.readFileSync(file, 'utf8').trim();
    if (!persisted) {
      throw new Error('le fichier existe mais il est vide');
    }
    meshLightConfig.meshStateJson = persisted;
  } catch (error) {
    if (error?.code !== 'ENOENT') {
      throw new Error(`État Mesh illisible (${file}) : ${error.message}`, { cause: error });
    }
  }

  meshLightConfig.onStateChange = createStateWriter(file);
  meshLightConfig.meshStateFile = file;
  return meshLightConfig;
}

/**
 * Écrivain d'état SÉRIALISÉ : chaque écriture attend la fin de la précédente, donc le fichier
 * finit toujours sur le DERNIER état demandé. Sans ça, deux instantanés (borne SEQ H1 puis H2)
 * écrits en parallèle pouvaient se renommer dans le désordre et laisser la borne la plus
 * ancienne sur disque : des SEQ déjà émis seraient réutilisés au redémarrage.
 * @param {string} file
 * @param {(file: string, content: string) => Promise<void>} [writeFile]
 * @returns {(meshStateJson: string) => Promise<void>}
 */
export function createStateWriter(file, writeFile = atomicWrite) {
  let queue = Promise.resolve();
  return (meshStateJson) => {
    const run = queue.then(() => writeFile(file, `${meshStateJson}\n`));
    queue = run.catch(() => {});
    return run;
  };
}
