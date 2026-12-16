import test from 'node:test';
import assert from 'node:assert/strict';
import {
  assertLightCommandResults,
  createLampController,
  baselineToPayload,
  FX_MODES,
  hueSatToHex,
  mergeBaseline
} from '../src/lamps.js';
import { hexToHueSat } from '../src/ble/color-convert.js';
import { addNode, createEmptyMeshState, ensureNetworkKeys, serializeMeshState } from '../src/ble/mesh-store.js';
import { buildLightElements, createCommandHandler } from '../src/elements.js';
import { loadConfig } from '../src/config.js';

test('hueSatToHex est l’inverse de hexToHueSat pour les couleurs vives', () => {
  for (const hex of ['#FF0000', '#00FF00', '#0000FF', '#FFFF00', '#00FFFF', '#FF00FF', '#FFFFFF']) {
    const { hue, sat } = hexToHueSat(hex);
    assert.equal(hueSatToHex(hue, sat), hex);
  }
});

test('mergeBaseline : status et alimentation évoluent indépendamment', () => {
  const first = mergeBaseline(undefined, { status: { type: 'hsi' }, poweredOn: true });
  assert.deepEqual(mergeBaseline(first, { poweredOn: false }), { status: { type: 'hsi' }, poweredOn: false });
  assert.deepEqual(mergeBaseline(first, { status: { type: 'cct' } }), { status: { type: 'cct' }, poweredOn: true });
});

test('baselineToPayload : état mémorisé → charge utile `set` rejouable par le compagnon', () => {
  assert.deepEqual(baselineToPayload(undefined), { on: true });
  assert.deepEqual(baselineToPayload({ status: null, poweredOn: false }), { on: false });
  assert.deepEqual(
    baselineToPayload({ status: { type: 'hsi', hue: 120, sat: 100, intensity: 70, hex: '#00FF00' }, poweredOn: true }),
    { on: true, color: '#00FF00', brightness: 70 }
  );
  assert.deepEqual(
    baselineToPayload({ status: { type: 'hsi', hue: 0, sat: 100, intensity: 50 }, poweredOn: true }),
    { on: true, color: '#FF0000', brightness: 50 }
  );
  assert.deepEqual(baselineToPayload({ status: { type: 'cct', kelvin: 4000, intensity: 60 }, poweredOn: true }), { on: true, kelvin: 4000, brightness: 60 });
  assert.deepEqual(baselineToPayload({ status: { type: 'rgbw', r: 255, g: 0, b: 0, w: 0 }, poweredOn: true }), { on: true, color: '#FF0000' });
  assert.deepEqual(baselineToPayload({ status: { type: 'fx', mode: 4 }, poweredOn: true }), { on: true, fx: '4' });
  assert.deepEqual(baselineToPayload({ status: { type: 'pickup' }, poweredOn: true }), { on: true });
});

test('assertLightCommandResults : échec ou absence de résultat lève une erreur codée', () => {
  assert.equal(assertLightCommandResults('Commande', 'u1', [{ ok: true, uuid: 'u1' }]).length, 1);
  assert.throws(() => assertLightCommandResults('Commande', 'u1', [[{ ok: false, uuid: 'u1', error: 'timeout' }]]), /timeout/);
  assert.throws(() => assertLightCommandResults('Commande', 'u1', [[]]), (error) => error.code === 'MESH_LIGHT_COMMAND_FAILED');
});

test('buildLightElements : une lampe = un élément light identifié par son uuid mesh', () => {
  const [element] = buildLightElements([{ uuid: 'abc123', name: 'Bureau' }]);
  assert.equal(element.id, 'abc123');
  assert.equal(element.type, 'light');
  assert.deepEqual(element.actions, ['set', 'getState']);
  assert.deepEqual(element.capabilities, ['onoff', 'dimming', 'color', 'color_temperature']);
  assert.equal(element.fxModes.length, FX_MODES.length);
  assert.ok(element.kelvin.min < element.kelvin.max);
  assert.equal(buildLightElements([{ uuid: 'x' }])[0].name, 'x');
});

test('createCommandHandler : set et getState sont aiguillés, le reste est refusé', async () => {
  const calls = [];
  const handler = createCommandHandler({
    setState: async (uuid, payload) => { calls.push(['set', uuid, payload]); return { applied: true }; },
    getState: async (uuid) => { calls.push(['get', uuid]); return { on: true }; }
  });
  assert.deepEqual(await handler('u1', 'set', { on: false }), { applied: true });
  assert.deepEqual(await handler('u1', 'getState'), { on: true });
  await assert.rejects(handler('u1', 'dance', {}), /Action inconnue/);
  assert.deepEqual(calls, [['set', 'u1', { on: false }], ['get', 'u1']]);
});

test('loadConfig : défauts et surcharges par l’environnement', () => {
  const defaults = loadConfig({});
  assert.equal(defaults.companionUrl, 'ws://127.0.0.1:8786/devices/ws');
  assert.equal(defaults.deviceId, 'mesh-light');
  assert.equal(defaults.deviceToken, '');
  assert.equal(defaults.maxLamps, 50);

  const custom = loadConfig({ COMPANION_URL: 'ws://192.168.1.30:8786/devices/ws', DEVICE_TOKEN: ' kxd_x ', MESH_LIGHT_MAX_LAMPS: '5' });
  assert.equal(custom.companionUrl, 'ws://192.168.1.30:8786/devices/ws');
  assert.equal(custom.deviceToken, 'kxd_x');
  assert.equal(custom.maxLamps, 5);
});

test('createLampController : un échec de persistance ne bloque que l’opération en cours, la suivante retente', async () => {
  const state = createEmptyMeshState();
  ensureNetworkKeys(state);
  for (const [uuid, address] of [['a'.repeat(32), 2], ['b'.repeat(32), 4]]) {
    addNode(state, { uuid, unicastAddress: address, elementCount: 2, deviceKey: Buffer.alloc(16, 1), configurationStatus: 'configured' });
  }
  state.nextUnicastAddress = 6;
  const writes = [];
  let failNext = true;
  const lamps = createLampController({
    meshStateJson: serializeMeshState(state),
    onStateChange: async (json) => {
      if (failNext) {
        failNext = false;
        throw Object.assign(new Error('EPERM: operation not permitted, rename'), { code: 'EPERM' });
      }
      writes.push(JSON.parse(json));
    }
  });

  await assert.rejects(lamps.forget('b'.repeat(32), { forceLocal: true }), { code: 'MESH_LIGHT_STATE_PERSIST_FAILED' });
  // État en mémoire inchangé (la lampe n'est pas oubliée), et toujours lisible.
  assert.equal(lamps.list().length, 2);
  await lamps.forget('b'.repeat(32), { forceLocal: true });
  assert.ok(writes.length >= 1, 'la persistance doit être retentée');
  assert.deepEqual(writes.at(-1).nodes.map((node) => node.uuid), ['a'.repeat(32)]);
  assert.deepEqual(lamps.list().map((lamp) => lamp.uuid), ['a'.repeat(32)]);
  await lamps.stop();
});

// Faux mesh-client : enregistre les commandes, lectures d'état programmables.
function createFakeClient({ readStatus, readCapacity } = {}) {
  const calls = [];
  const ok = (uuids) => uuids.map((uuid) => ({ ok: true, uuid }));
  const client = {
    calls,
    listNodes: () => [{ uuid: 'u1', name: 'Bureau' }],
    setPower: async (uuids, options) => { calls.push(['power', options]); return ok(uuids); },
    setHsi: async (uuids, options) => { calls.push(['hsi', options]); return ok(uuids); },
    setCct: async (uuids, options) => { calls.push(['cct', options]); return ok(uuids); },
    setFx: async (uuids, options) => { calls.push(['fx', options]); return ok(uuids); },
    readStatus: readStatus || (async () => { throw new Error('Délai dépassé'); }),
    readCapacity: readCapacity || (async () => { throw new Error('Délai dépassé'); }),
    stop: async () => {}
  };
  return { client, createClient: () => client };
}

test('createLampController : sélection effet / couleur / température / allumage et baseline restituée', async () => {
  const { client, createClient } = createFakeClient();
  const lamps = createLampController({ createClient });

  await lamps.setState('u1', { on: true, color: '#00ff00', brightness: 40 });
  assert.deepEqual(client.calls.at(-1), ['hsi', { hue: 120, sat: 100, intensity: 40 }]);
  assert.deepEqual(await lamps.getState('u1'), { on: true, color: '#00FF00', brightness: 40 });

  await lamps.setState('u1', { on: true, fx: '4', color: '#FF0000' });
  assert.deepEqual(client.calls.at(-1), ['fx', { mode: 4, param1: 0, param2: 0 }]);
  assert.deepEqual(await lamps.getState('u1'), { on: true, fx: '4' });

  await lamps.setState('u1', { on: true, kelvin: 99999 });
  assert.deepEqual(client.calls.at(-1), ['cct', { kelvin: 10000, intensity: 85, gm: 0 }]);

  await lamps.setState('u1', { on: false });
  assert.deepEqual(client.calls.at(-1), ['power', { on: false }]);
  assert.deepEqual(await lamps.getState('u1'), { on: false });

  await assert.rejects(lamps.setState('u1', { on: true, fx: '13' }), /Effet inconnu/);
  await assert.rejects(lamps.setState('inconnue', { on: true }), /Lampe inconnue/);
});

test('createLampController : #000000 éteint la lampe au lieu de l’allumer en blanc', async () => {
  const { client, createClient } = createFakeClient();
  const lamps = createLampController({ createClient });

  await lamps.setState('u1', { on: true, color: '#000000', brightness: 70 });
  assert.deepEqual(client.calls, [['power', { on: false }]]);
  assert.deepEqual(await lamps.getState('u1'), { on: false });

  // Un effet matériel garde la priorité sur la couleur.
  await lamps.setState('u1', { on: true, color: '#000000', fx: '2' });
  assert.deepEqual(client.calls.at(-1), ['fx', { mode: 2, param1: 0, param2: 0 }]);
});

test('createLampController : deux lectures ratées ne fabriquent pas d’état d’avant et ne sont pas mises en cache', async () => {
  let failing = true;
  const { createClient } = createFakeClient({
    readStatus: async () => {
      if (failing) throw new Error('Délai dépassé');
      return { type: 'hsi', hue: 200, sat: 80, intensity: 55 };
    },
    readCapacity: async () => {
      if (failing) throw new Error('Délai dépassé');
      return { poweredOn: true };
    }
  });
  const lamps = createLampController({ createClient });

  assert.deepEqual(await lamps.getState('u1'), {});
  failing = false;
  assert.deepEqual(await lamps.getState('u1'), { on: true, color: hueSatToHex(200, 80), brightness: 55 });
});
