// Les unités systemd fournies tournent sous un compte normal, durcies : système en lecture seule, écriture limitée
// au dossier de l'appareil. Les README créent le .env (qui contient le token) en 0600.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8').replace(/\r\n/g, '\n');

const UNITS = {
  'devices/smoke-machine/klixa-smoke-relay.service': 'devices/smoke-machine/README.md',
  'devices/mesh-light-python/klixa-mesh-light.service': 'devices/mesh-light-python/README.md'
};

for (const [unit, readme] of Object.entries(UNITS)) {
  test(`${unit} est durcie et n'écrit que dans son dossier de travail`, () => {
    const source = read(unit);
    for (const directive of ['NoNewPrivileges=yes', 'PrivateTmp=yes', 'ProtectSystem=strict', 'ProtectHome=read-only',
      'RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX']) {
      assert.ok(source.split('\n').includes(directive), `${directive} manquant`);
    }
    const workingDirectory = source.match(/^WorkingDirectory=(.+)$/m)[1];
    assert.equal(source.match(/^ReadWritePaths=(.+)$/m)[1], workingDirectory);
    assert.ok(!/^User=root$/m.test(source));
  });

  test(`${readme} crée le .env en 0600`, () => {
    const source = read(readme);
    assert.match(source, /install -m 600 \.env\.example \.env/);
    assert.doesNotMatch(source, /^cp \.env\.example \.env/m);
  });
}
