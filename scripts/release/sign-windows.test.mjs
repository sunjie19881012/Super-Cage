import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { filesUnder, payloadDirectory, payloadProblems, pinnedKeys, pinnedNsis, publicKeyHash, writeManifest } from './sign-windows.mjs';

const root = new URL('../../', import.meta.url);
const read = path => readFileSync(new URL(path, root), 'utf8');

test('the App pins the key of the published certificate', () => {
  const pinned = pinnedKeys(read('desktop/windows/PublisherKeys.cs'));
  assert.ok(pinned.length >= 1);
  assert.ok(pinned.includes(publicKeyHash(read('packaging/windows/publisher.pem'))));
  assert.deepEqual(pinnedKeys('string[] Pinned = [];'), []);
  assert.match(pinnedNsis(read('scripts/install-nsis.ps1')) ?? '', /^[0-9]+(\.[0-9]+)+$/);
});

test('the payload must match its manifest file by file', () => {
  const unpacked = mkdtempSync(join(tmpdir(), 'sign-windows-'));
  try {
    mkdirSync(join(unpacked, '$PLUGINSDIR'));
    assert.throws(() => payloadDirectory(unpacked), /found 0/);
    const app = join(unpacked, '$_58_');
    mkdirSync(join(app, 'resources'), { recursive: true });
    writeFileSync(join(app, 'Cage.install-id'), 'id');
    writeFileSync(join(app, 'resources/cage.exe'), 'backend');
    writeManifest(app);
    assert.equal(payloadDirectory(unpacked), app);
    assert.deepEqual(filesUnder(app), ['Cage.install-files.json', 'Cage.install-id', 'resources/cage.exe']);
    assert.deepEqual(payloadProblems(app), []);
    const manifest = JSON.parse(readFileSync(join(app, 'Cage.install-files.json'), 'utf8'));
    assert.deepEqual(manifest.files.map(file => file.path), ['Cage.install-id', 'resources/cage.exe']);
    assert.equal(manifest.files[1].sha256, createHash('sha256').update('backend').digest('hex'));
    // Windows PowerShell wrote a byte order mark in some releases.
    writeFileSync(join(app, 'Cage.install-files.json'), `\uFEFF${JSON.stringify(manifest)}`);
    assert.deepEqual(payloadProblems(app), []);
    writeFileSync(join(app, 'resources/cage.exe'), 'other');
    writeFileSync(join(app, 'extra.dll'), 'x');
    rmSync(join(app, 'Cage.install-id'));
    assert.deepEqual(payloadProblems(app), ['not in the manifest: extra.dll', 'missing: Cage.install-id', 'changed: resources/cage.exe']);
    symlinkSync('extra.dll', join(app, 'link.dll'));
    assert.throws(() => payloadProblems(app), /Not a regular file/);
  } finally { rmSync(unpacked, { recursive: true, force: true }); }
});
