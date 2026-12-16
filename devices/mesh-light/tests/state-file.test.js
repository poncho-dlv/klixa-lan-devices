import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { atomicWrite, configureHeadlessMeshLightState } from '../src/state-file.js';

test('mode headless recharge puis remplace atomiquement l’état Mesh', async (t) => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'klixa-mesh-light-state-'));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const file = path.join(directory, 'mesh.json');
  fs.writeFileSync(file, '{"seq":100}\n', 'utf8');
  const config = { enabled: true, meshStateFile: file, meshStateJson: '' };

  configureHeadlessMeshLightState(config);
  assert.equal(config.meshStateJson, '{"seq":100}');
  await config.onStateChange('{"seq":200}');
  assert.equal(fs.readFileSync(file, 'utf8'), '{"seq":200}\n');
  assert.equal(fs.readdirSync(directory).filter((name) => name.endsWith('.tmp')).length, 0);
});

test('mode headless échoue fermé sans fichier de persistance', async () => {
  const config = { enabled: true, meshStateFile: '' };
  configureHeadlessMeshLightState(config);

  await assert.rejects(
    config.onStateChange('{}'),
    (error) => error.code === 'MESH_LIGHT_STATE_FILE_REQUIRED'
  );
});

test('mode headless refuse un fichier d’état vide', (t) => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'klixa-mesh-light-state-'));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const file = path.join(directory, 'mesh.json');
  fs.writeFileSync(file, '  \n', 'utf8');

  assert.throws(
    () => configureHeadlessMeshLightState({ enabled: true, meshStateFile: file, meshStateJson: '' }),
    /fichier existe mais il est vide/
  );
});

test('mode headless resserre les permissions du fichier de clés', {
  skip: process.platform === 'win32'
}, (t) => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'klixa-mesh-light-state-'));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const file = path.join(directory, 'mesh.json');
  fs.writeFileSync(file, '{}\n', { encoding: 'utf8', mode: 0o644 });
  fs.chmodSync(file, 0o644);

  configureHeadlessMeshLightState({ enabled: true, meshStateFile: file, meshStateJson: '' });
  assert.equal(fs.statSync(file).mode & 0o777, 0o600);
});

test('mode headless ne configure rien lorsque les lampes sont désactivées', () => {
  const config = { enabled: false };
  configureHeadlessMeshLightState(config);
  assert.equal(config.onStateChange, undefined);
});

test('atomicWrite retente un rename refusé un instant (antivirus, OneDrive sous Windows)', async (t) => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'klixa-mesh-light-state-'));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const file = path.join(directory, 'mesh.json');
  let refusals = 2;
  const rename = (from, to) => {
    if (refusals > 0) {
      refusals -= 1;
      throw Object.assign(new Error('EPERM: operation not permitted, rename'), { code: 'EPERM' });
    }
    fs.renameSync(from, to);
  };
  await atomicWrite(file, '{"seq":1}\n', { rename, sleep: async () => {} });
  assert.equal(fs.readFileSync(file, 'utf8'), '{"seq":1}\n');
  assert.equal(fs.readdirSync(directory).filter((name) => name.endsWith('.tmp')).length, 0);
});

test('atomicWrite abandonne après ses essais, ou tout de suite sur une erreur non passagère, sans laisser de temporaire', async (t) => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'klixa-mesh-light-state-'));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const file = path.join(directory, 'mesh.json');
  let calls = 0;
  const busy = () => { calls += 1; throw Object.assign(new Error('EBUSY'), { code: 'EBUSY' }); };
  await assert.rejects(atomicWrite(file, '{}', { rename: busy, sleep: async () => {}, delays: [1, 1, 1] }), { code: 'EBUSY' });
  assert.equal(calls, 4);
  calls = 0;
  const full = () => { calls += 1; throw Object.assign(new Error('ENOSPC'), { code: 'ENOSPC' }); };
  await assert.rejects(atomicWrite(file, '{}', { rename: full, sleep: async () => {} }), { code: 'ENOSPC' });
  assert.equal(calls, 1);
  assert.equal(fs.readdirSync(directory).length, 0);
});

test('createStateWriter : deux écritures lancées ensemble finissent sur disque dans l’ordre des appels', async () => {
  const { createStateWriter } = await import('../src/state-file.js');
  const finished = [];
  // La première écriture est la plus LENTE (fsync lent sur carte SD) : sans sérialisation,
  // elle se terminerait en dernier et laisserait l'état le plus ancien.
  const writeFile = async (_file, content) => {
    await new Promise((resolve) => setTimeout(resolve, content.includes('H1') ? 60 : 5));
    finished.push(content.trim());
  };
  const write = createStateWriter('etat.json', writeFile);
  await Promise.all([write('H1'), write('H2')]);
  assert.deepEqual(finished, ['H1', 'H2']);
});

test('createStateWriter : un échec d’écriture n’empêche pas la suivante', async () => {
  const { createStateWriter } = await import('../src/state-file.js');
  let calls = 0;
  const write = createStateWriter('etat.json', async () => {
    calls += 1;
    if (calls === 1) throw new Error('disque plein');
  });
  await assert.rejects(write('H1'), /disque plein/);
  await write('H2');
  assert.equal(calls, 2);
});
