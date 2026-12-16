import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { WebSocketServer } from 'ws';
import { createDeviceAgent, isLoopbackUrl, PROTOCOL_VERSION } from '../src/device-agent.js';

async function startCompanion() {
  const server = http.createServer();
  const wss = new WebSocketServer({ server });
  const connections = [];
  wss.on('connection', (ws, req) => {
    const connection = { ws, headers: req.headers, messages: [] };
    ws.on('message', (data) => connection.messages.push(JSON.parse(data.toString())));
    connections.push(connection);
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  return { url: `ws://127.0.0.1:${port}/devices/ws`, connections, stop: () => new Promise((resolve) => { wss.close(); server.close(resolve); }) };
}

const waitFor = async (predicate, timeoutMs = 3000) => {
  const started = Date.now();
  while (!predicate()) {
    if (Date.now() - started > timeoutMs) throw new Error('timeout');
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
};

test('l’agent s’authentifie, annonce ses éléments en protocole 2 et acquitte les commandes', async () => {
  const companion = await startCompanion();
  const agent = createDeviceAgent({
    url: companion.url,
    token: 'kxd_test',
    deviceId: 'mesh-light',
    name: 'Lampes Bluetooth Mesh',
    getElements: () => [{ id: 'u1', type: 'light', actions: ['set'] }],
    onCommand: async (elementId, action, payload) => {
      if (payload.fail) throw new Error('boum');
      return { elementId, action };
    }
  });

  try {
    agent.start();
    await waitFor(() => companion.connections.length === 1 && companion.connections[0].messages.length === 1);
    const [connection] = companion.connections;
    assert.equal(connection.headers.authorization, 'Bearer kxd_test');
    assert.deepEqual(connection.messages[0], {
      type: 'hello', protocolVersion: PROTOCOL_VERSION, deviceId: 'mesh-light', name: 'Lampes Bluetooth Mesh',
      elements: [{ id: 'u1', type: 'light', actions: ['set'] }]
    });
    assert.equal(PROTOCOL_VERSION, 2);

    connection.ws.send(JSON.stringify({ type: 'registered', ok: true }));
    connection.ws.send(JSON.stringify({ type: 'command', id: 'c1', elementId: 'u1', action: 'set', payload: {}, data: {} }));
    connection.ws.send(JSON.stringify({ type: 'command', id: 'c2', elementId: 'u1', action: 'set', payload: { fail: true }, data: {} }));
    await waitFor(() => connection.messages.length === 3);

    assert.deepEqual(connection.messages[1], { type: 'ack', id: 'c1', ok: true, result: { elementId: 'u1', action: 'set' } });
    assert.deepEqual(connection.messages[2], { type: 'ack', id: 'c2', ok: false, error: 'boum' });
  } finally {
    agent.stop();
    await companion.stop();
  }
});

test('l’agent se reconnecte après une coupure', async () => {
  const companion = await startCompanion();
  const agent = createDeviceAgent({
    url: companion.url, token: 't', deviceId: 'd', getElements: () => [], onCommand: async () => ({}),
    reconnectMinMs: 20, reconnectMaxMs: 40
  });

  try {
    agent.start();
    await waitFor(() => companion.connections.length === 1);
    companion.connections[0].ws.close(4409, 're-registered');
    await waitFor(() => companion.connections.length === 2);
  } finally {
    agent.stop();
    await companion.stop();
  }
});

test('l’agent survit à un getElements qui lève : il annonce une liste vide', async () => {
  const companion = await startCompanion();
  const agent = createDeviceAgent({
    url: companion.url,
    token: 'kxd_test',
    deviceId: 'mesh-light',
    getElements: () => { throw new Error('état illisible'); },
    onCommand: async () => ({})
  });
  try {
    agent.start();
    await waitFor(() => companion.connections.length === 1 && companion.connections[0].messages.length === 1);
    assert.deepEqual(companion.connections[0].messages[0].elements, []);
  } finally {
    agent.stop();
    await companion.stop();
  }
});

test('l’agent refuse tout de suite une commande au-delà de son plafond de commandes en cours', async () => {
  const companion = await startCompanion();
  let release;
  const blocked = new Promise((resolve) => { release = resolve; });
  const agent = createDeviceAgent({
    url: companion.url,
    token: 'kxd_test',
    deviceId: 'mesh-light',
    getElements: () => [],
    onCommand: async () => { await blocked; return {}; },
    maxPendingCommands: 2
  });
  try {
    agent.start();
    await waitFor(() => companion.connections.length === 1 && companion.connections[0].messages.length === 1);
    const [connection] = companion.connections;
    for (const id of ['c1', 'c2', 'c3']) {
      connection.ws.send(JSON.stringify({ type: 'command', id, elementId: 'u1', action: 'set', payload: {}, data: {} }));
    }
    await waitFor(() => connection.messages.length === 2);
    assert.equal(connection.messages[1].id, 'c3');
    assert.equal(connection.messages[1].ok, false);
    assert.match(connection.messages[1].error, /occupé/);
    release();
    await waitFor(() => connection.messages.length === 4);
    assert.deepEqual(connection.messages.slice(2).map((message) => [message.id, message.ok]), [['c1', true], ['c2', true]]);
  } finally {
    agent.stop();
    await companion.stop();
  }
});

test('l’agent ignore les messages JSON non objets (null, nombre, chaîne, tableau) sans s’arrêter', async () => {
  const companion = await startCompanion();
  const agent = createDeviceAgent({
    url: companion.url, token: 't', deviceId: 'd', getElements: () => [], onCommand: async () => ({ done: true })
  });
  try {
    agent.start();
    await waitFor(() => companion.connections.length === 1 && companion.connections[0].messages.length === 1);
    const [connection] = companion.connections;
    for (const raw of ['null', '42', '"x"', '[]', '{nope']) connection.ws.send(raw);
    connection.ws.send(JSON.stringify({ type: 'command', id: 'c1', elementId: 'u1', action: 'set', payload: {}, data: {} }));
    await waitFor(() => connection.messages.length === 2);
    assert.deepEqual(connection.messages[1], { type: 'ack', id: 'c1', ok: true, result: { done: true } });
    assert.equal(companion.connections.length, 1);
  } finally {
    agent.stop();
    await companion.stop();
  }
});

test('l’agent abandonne une connexion sans ping du compagnon et se reconnecte', async () => {
  const companion = await startCompanion();
  const agent = createDeviceAgent({
    url: companion.url, token: 't', deviceId: 'd', getElements: () => [], onCommand: async () => ({}),
    heartbeatTimeoutMs: 150, reconnectMinMs: 20, reconnectMaxMs: 40
  });
  try {
    agent.start();
    // Le faux compagnon n'envoie aucun ping : connexion « à demi ouverte » vue de l'agent.
    await waitFor(() => companion.connections.length === 2);
  } finally {
    agent.stop();
    await companion.stop();
  }
});

test('l’agent garde une connexion dont le compagnon envoie des pings', async () => {
  const companion = await startCompanion();
  const agent = createDeviceAgent({
    url: companion.url, token: 't', deviceId: 'd', getElements: () => [], onCommand: async () => ({}),
    heartbeatTimeoutMs: 150, reconnectMinMs: 20, reconnectMaxMs: 40
  });
  let pinger;
  try {
    agent.start();
    await waitFor(() => companion.connections.length === 1);
    pinger = setInterval(() => companion.connections[0].ws.ping(), 40);
    await new Promise((resolve) => setTimeout(resolve, 500));
    assert.equal(companion.connections.length, 1);
  } finally {
    clearInterval(pinger);
    agent.stop();
    await companion.stop();
  }
});

test('isLoopbackUrl : seule la boucle locale est considérée sûre pour un token en clair', () => {
  for (const url of ['ws://127.0.0.1:8786/devices/ws', 'ws://localhost:8786/devices/ws', 'ws://[::1]:8786/devices/ws', 'ws://127.1.2.3/x']) {
    assert.equal(isLoopbackUrl(url), true, url);
  }
  for (const url of ['ws://192.168.1.30:8786/devices/ws', 'ws://127.0.0.1.evil.example/x', 'pas une url', '']) {
    assert.equal(isLoopbackUrl(url), false, url);
  }
});
