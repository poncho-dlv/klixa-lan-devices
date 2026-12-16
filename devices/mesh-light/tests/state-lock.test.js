import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn, spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { acquireStateLock } from '../src/state-lock.js';

const LOCK_MODULE = fileURLToPath(new URL('../src/state-lock.js', import.meta.url));

function tempStateFile() {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'mesh-light-lock-'));
  return path.join(directory, 'mesh-light-state.json');
}

function deadPid() {
  return spawnSync(process.execPath, ['-e', '']).pid;
}

test('un second preneur est refusé tant que le premier tient le verrou, puis passe après release', () => {
  const stateFile = tempStateFile();
  const first = acquireStateLock(stateFile, { command: 'run' });
  const holder = JSON.parse(fs.readFileSync(first.lockFile, 'utf8'));
  assert.equal(holder.pid, process.pid);
  assert.equal(holder.runtime, 'node');
  assert.equal(holder.command, 'run');
  if (process.platform !== 'win32') assert.equal(fs.statSync(first.lockFile).mode & 0o777, 0o600);

  assert.throws(
    () => acquireStateLock(stateFile, { command: 'pair', pid: process.pid + 1 }),
    (error) => error.code === 'MESH_LIGHT_STATE_LOCKED' && /node run \(pid \d+/.test(error.message)
  );

  first.release();
  assert.equal(fs.existsSync(first.lockFile), false);
  const second = acquireStateLock(stateFile, { command: 'pair' });
  second.release();
});

test('le verrou d’un processus mort sur cette machine est repris', () => {
  const stateFile = tempStateFile();
  fs.writeFileSync(`${stateFile}.lock`, JSON.stringify({ pid: deadPid(), host: os.hostname(), runtime: 'python', command: 'run' }));
  const lock = acquireStateLock(stateFile, { command: 'forget' });
  assert.equal(JSON.parse(fs.readFileSync(lock.lockFile, 'utf8')).pid, process.pid);
  lock.release();
});

test('le verrou d’une autre machine, ou d’un processus vivant, n’est jamais repris', () => {
  const stateFile = tempStateFile();
  fs.writeFileSync(`${stateFile}.lock`, JSON.stringify({ pid: deadPid(), host: 'autre-machine', runtime: 'python', command: 'run' }));
  assert.throws(() => acquireStateLock(stateFile), { code: 'MESH_LIGHT_STATE_LOCKED' });
  fs.writeFileSync(`${stateFile}.lock`, JSON.stringify({ pid: process.ppid, host: os.hostname(), runtime: 'python', command: 'run' }));
  assert.throws(() => acquireStateLock(stateFile), /python run \(pid/);
});

test('un verrou illisible n’est repris qu’après le délai de grâce', () => {
  const stateFile = tempStateFile();
  fs.writeFileSync(`${stateFile}.lock`, '');
  assert.throws(() => acquireStateLock(stateFile), { code: 'MESH_LIGHT_STATE_LOCKED' });
  const lock = acquireStateLock(stateFile, { now: () => Date.now() + 10_000 });
  lock.release();
});

test('release ne retire pas un verrou repris par un autre processus', () => {
  const stateFile = tempStateFile();
  const lock = acquireStateLock(stateFile);
  fs.writeFileSync(lock.lockFile, JSON.stringify({ pid: process.ppid, host: os.hostname() }));
  lock.release();
  assert.equal(fs.existsSync(lock.lockFile), true);
});

test('deux vrais processus : le second est refusé, puis passe une fois le premier tué (kill -9)', async () => {
  const stateFile = tempStateFile();
  const child = spawn(process.execPath, [
    '--input-type=module', '-e',
    `import { acquireStateLock } from ${JSON.stringify(LOCK_MODULE)};
     acquireStateLock(${JSON.stringify(stateFile)}, { command: 'run' });
     console.log('locked');
     setInterval(() => {}, 1000);`
  ], { stdio: ['ignore', 'pipe', 'inherit'] });
  try {
    await new Promise((resolve, reject) => {
      child.stdout.on('data', (chunk) => { if (String(chunk).includes('locked')) resolve(); });
      child.once('exit', () => reject(new Error('le processus enfant est sorti')));
    });
    assert.throws(() => acquireStateLock(stateFile, { command: 'pair' }), new RegExp(`pid ${child.pid}`));
  } finally {
    child.kill('SIGKILL');
    await new Promise((resolve) => (child.exitCode !== null || child.signalCode ? resolve() : child.once('exit', resolve)));
  }
  const lock = acquireStateLock(stateFile, { command: 'pair' });
  lock.release();
});

const PYTHON = ['python3', 'python'].find((candidate) => spawnSync(candidate, ['--version']).status === 0);
const PYTHON_AGENT_DIR = fileURLToPath(new URL('../../mesh-light-python/', import.meta.url));

test('l’agent Python et l’agent Node s’excluent sur le même état', { skip: !PYTHON || !fs.existsSync(PYTHON_AGENT_DIR) }, async () => {
  const stateFile = tempStateFile();
  const child = spawn(PYTHON, ['-c', [
    'import sys, time',
    'from klixa_mesh_light.state_lock import acquire_state_lock',
    `acquire_state_lock(${JSON.stringify(stateFile)}, command="run")`,
    'print("locked", flush=True)',
    'time.sleep(60)'
  ].join('\n')], { cwd: PYTHON_AGENT_DIR, stdio: ['ignore', 'pipe', 'inherit'], env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' } });
  try {
    await new Promise((resolve, reject) => {
      child.stdout.on('data', (chunk) => { if (String(chunk).includes('locked')) resolve(); });
      child.once('exit', () => reject(new Error('le processus Python est sorti')));
    });
    assert.throws(() => acquireStateLock(stateFile, { command: 'pair' }), new RegExp(`python run \\(pid ${child.pid}`));
  } finally {
    child.kill('SIGKILL');
    await new Promise((resolve) => (child.exitCode !== null || child.signalCode ? resolve() : child.once('exit', resolve)));
  }
  acquireStateLock(stateFile, { command: 'pair' }).release();
});
