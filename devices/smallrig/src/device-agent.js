// Client du protocole des appareils LAN du compagnon Klixa (klixa-companion/protocol/devices-messages.md)
// pour Node.js : connexion WebSocket SORTANTE vers le compagnon, annonce des éléments (`hello`),
// exécution des commandes (`command` → `ack`), reconnexion automatique avec délai croissant.
import WebSocket from 'ws';
import { createLogger } from './logger.js';

const log = createLogger('device-agent');

// Le compagnon envoie un ping WebSocket toutes les 30 s. Sans ping pendant 2,5 intervalles,
// la connexion est tenue pour morte (PC du compagnon planté, Wi-Fi coupé sans fermeture TCP) :
// l'agent n'émet rien de lui-même, il ne verrait jamais la coupure autrement.
export const DEFAULT_HEARTBEAT_TIMEOUT_MS = 75000;

/**
 * Vrai si l'URL désigne la machine locale (boucle locale) : seule configuration où le token,
 * envoyé en clair sur `ws://`, ne peut pas être reçu par une autre machine du réseau.
 * @param {string} url
 */
export function isLoopbackUrl(url) {
  let hostname;
  try { hostname = new URL(url).hostname; } catch { return false; }
  hostname = hostname.replace(/^\[|\]$/g, '').toLowerCase();
  return hostname === 'localhost' || hostname === '::1' || /^127(\.\d{1,3}){3}$/.test(hostname);
}

// La v2 du protocole apporte les éléments de type `light`.
export const PROTOCOL_VERSION = 2;

/**
 * @param {object} options
 * @param {string} options.url ws://<ip-du-compagnon>:8786/devices/ws
 * @param {string} options.token token de l'appareil, généré dans l'app Klixa Companion
 * @param {string} options.deviceId doit correspondre à l'identifiant choisi à la génération du token
 * @param {string} [options.name]
 * @param {() => object[]} options.getElements éléments à annoncer (relus à chaque connexion)
 * @param {(elementId: string, action: string, payload: object, data: object) => Promise<object|void>} options.onCommand
 */
export function createDeviceAgent({
  url,
  token,
  deviceId,
  name,
  getElements,
  onCommand,
  reconnectMinMs = 1000,
  reconnectMaxMs = 30000,
  // Commandes en cours au-delà desquelles une nouvelle est refusée tout de suite : le
  // compagnon n'impose aucune limite de débit, et une lampe injoignable ralentit chacune.
  maxPendingCommands = 16,
  heartbeatTimeoutMs = DEFAULT_HEARTBEAT_TIMEOUT_MS,
  WebSocketImpl = WebSocket
}) {
  let socket = null;
  let heartbeatTimer = null;
  let pendingCommands = 0;
  let stopping = false;
  let attempt = 0;
  let timer = null;

  function send(message) {
    if (socket && socket.readyState === WebSocketImpl.OPEN) socket.send(JSON.stringify(message));
  }

  async function handleCommand(message) {
    if (pendingCommands >= maxPendingCommands) {
      log.warn(`Commande ${message.elementId}.${message.action} refusée : ${pendingCommands} déjà en cours`);
      send({ type: 'ack', id: message.id, ok: false, error: `Appareil occupé (${pendingCommands} commandes en cours)` });
      return;
    }
    pendingCommands += 1;
    try {
      const result = await onCommand(message.elementId, message.action, message.payload || {}, message.data || {});
      send({ type: 'ack', id: message.id, ok: true, result: result || {} });
    } catch (error) {
      log.warn(`Erreur sur ${message.elementId}.${message.action}`, error?.message || String(error));
      send({ type: 'ack', id: message.id, ok: false, error: error?.message || String(error) });
    } finally {
      pendingCommands -= 1;
    }
  }

  // Relu à chaque connexion : une erreur ici (état illisible…) levait dans l'écouteur
  // `open` de ws, hors de tout try, et arrêtait le processus. On annonce alors une liste
  // vide : l'agent reste joignable et se réannoncera à la reconnexion suivante.
  function safeElements() {
    try {
      return getElements();
    } catch (error) {
      log.error('Impossible de lister les éléments à annoncer', error?.message || String(error));
      return [];
    }
  }

  function scheduleReconnect() {
    if (stopping) return;
    attempt += 1;
    const delay = Math.min(reconnectMaxMs, reconnectMinMs * (2 ** (attempt - 1)));
    log.info(`Reconnexion dans ${(delay / 1000).toFixed(1)}s (tentative ${attempt})`);
    timer = setTimeout(connect, delay);
    timer.unref?.();
  }

  // Réarmé à chaque signe de vie du compagnon (ouverture, ping, message) : à l'échéance,
  // `terminate()` déclenche `close` puis la reconnexion habituelle.
  function armHeartbeat(ws) {
    clearTimeout(heartbeatTimer);
    if (!(heartbeatTimeoutMs > 0)) return;
    heartbeatTimer = setTimeout(() => {
      if (socket !== ws) return;
      log.warn(`Aucun signe de vie du compagnon depuis ${Math.round(heartbeatTimeoutMs / 1000)} s : connexion abandonnée`);
      ws.terminate();
    }, heartbeatTimeoutMs);
    heartbeatTimer.unref?.();
  }

  function connect() {
    if (stopping) return;
    const ws = new WebSocketImpl(url, { headers: { Authorization: `Bearer ${token}` } });
    socket = ws;

    ws.on('ping', () => armHeartbeat(ws));

    ws.on('open', () => {
      armHeartbeat(ws);
      send({ type: 'hello', protocolVersion: PROTOCOL_VERSION, deviceId, name: name || deviceId, elements: safeElements() });
    });

    ws.on('message', (data) => {
      armHeartbeat(ws);
      let message;
      try { message = JSON.parse(data.toString()); } catch { return; }
      // `null` (JSON valide) ferait lever `message.type` hors de tout try et arrêterait le processus.
      if (!message || typeof message !== 'object') return;

      if (message.type === 'registered') {
        if (message.ok) {
          attempt = 0; // une connexion enregistrée réinitialise le délai
          log.info('Connecté et enregistré auprès du compagnon.');
        } else {
          log.error(`Enregistrement refusé : ${message.error || 'raison inconnue'}`);
        }
        return;
      }
      if (message.type === 'command') handleCommand(message);
    });

    ws.on('close', (code) => {
      if (socket === ws) {
        socket = null;
        clearTimeout(heartbeatTimer);
      }
      log.warn(`Connexion fermée (code ${code})`);
      scheduleReconnect();
    });
    ws.on('error', (error) => log.warn('Erreur de connexion', error?.message || String(error)));
  }

  return {
    start() {
      // Le token part en clair (ws://, aucune authentification du serveur) : toute machine qui
      // répond à cette adresse (IP réattribuée, usurpation ARP) le reçoit.
      if (!/^wss:/i.test(url) && !isLoopbackUrl(url)) {
        log.warn(`COMPANION_URL (${url}) n'est pas en boucle locale : le token circule en clair sur le réseau, `
          + 'utilisez une IP fixe (bail DHCP réservé) sur un réseau de confiance.');
      }
      connect();
    },
    stop() {
      stopping = true;
      clearTimeout(timer);
      clearTimeout(heartbeatTimer);
      try { socket?.close(1001, 'shutting-down'); } catch { /* déjà fermée */ }
    }
  };
}
