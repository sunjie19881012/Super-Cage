// Signs the Windows package on the release Mac with the publisher key that the
// App pins (desktop/windows/PublisherKeys.cs). The key never reaches GitHub, so
// the unsigned installer that release-build.yml made is unpacked, its programs
// are signed and the same payload is packaged again from the release commit's
// Cage.nsi. Every unpacked file must match the manifest in the installer.
import { createHash, X509Certificate } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { chmodSync, copyFileSync, existsSync, lstatSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { checkVersion, maxInstallerBytes } from './release-tool.mjs';

const self = fileURLToPath(import.meta.url);
const manifestName = 'Cage.install-files.json';
const identity = 'io.github.lee-xeo.claude-cage';
// The programs of this project. Mihomo and QEMU are other projects' builds and
// stay byte-identical to their published sources' builds.
const programs = ['Cage.exe', 'resources/cage.exe', 'resources/cage-attach.exe'];

const run = (file, args, options = {}) => execFileSync(file, args, { encoding: 'utf8', maxBuffer: 64 << 20, stdio: ['ignore', 'pipe', 'pipe'], ...options });
const sha256 = path => createHash('sha256').update(readFileSync(path)).digest('hex');

export function pinnedKeys(source) {
  const list = /string\[\] Pinned = \[([^\]]*)\]/.exec(source)?.[1] ?? '';
  return [...list.matchAll(/"([0-9A-F]{64})"/g)].map(match => match[1]);
}

export function pinnedNsis(source) {
  return /^\$version = '([0-9.]+)'/m.exec(source)?.[1];
}

export function publicKeyHash(certificate) {
  return createHash('sha256').update(new X509Certificate(certificate).publicKey.export({ type: 'spki', format: 'der' })).digest('hex').toUpperCase();
}

export function filesUnder(directory, prefix = '') {
  return readdirSync(join(directory, prefix)).sort().flatMap(name => {
    const path = prefix ? `${prefix}/${name}` : name;
    const entry = lstatSync(join(directory, path));
    if (entry.isDirectory()) return filesUnder(directory, path);
    if (!entry.isFile()) throw new Error(`Not a regular file in the package: ${path}`);
    return [path];
  });
}

// What differs between the payload and the manifest it carries.
export function payloadProblems(directory) {
  const manifest = JSON.parse(readFileSync(join(directory, manifestName), 'utf8').replace(/^\uFEFF/, ''));
  if (manifest.version !== 1 || !Array.isArray(manifest.files) || !manifest.files.length) return ['the manifest is invalid'];
  const recorded = new Map(manifest.files.map(file => [file.path, file.sha256]));
  const present = filesUnder(directory).filter(path => path !== manifestName);
  return [
    ...present.filter(path => !recorded.has(path)).map(path => `not in the manifest: ${path}`),
    ...[...recorded.keys()].filter(path => !present.includes(path)).map(path => `missing: ${path}`),
    ...present.filter(path => recorded.has(path) && sha256(join(directory, path)) !== recorded.get(path)).map(path => `changed: ${path}`),
  ];
}

export function writeManifest(directory) {
  const files = filesUnder(directory).filter(path => path !== manifestName).map(path => ({ path, sha256: sha256(join(directory, path)) }));
  writeFileSync(join(directory, manifestName), `${JSON.stringify({ version: 1, files }, null, 2)}\n`);
}

// 7-Zip names the payload after the installer's destination variable.
export function payloadDirectory(unpacked) {
  const found = readdirSync(unpacked).filter(name => existsSync(join(unpacked, name, 'Cage.install-id')));
  if (found.length !== 1) throw new Error(`Expected one application in the installer, found ${found.length}`);
  return join(unpacked, found[0]);
}

function unpack(installer, directory, sevenZip) {
  mkdirSync(directory);
  run(sevenZip, ['x', '-y', '-bso0', '-bsp0', `-o${directory}`, installer]);
  return payloadDirectory(directory);
}

function setting(name) {
  const value = process.env[name];
  if (!value || !existsSync(value)) throw new Error(`Set ${name} (scripts/release/release.env.example)`);
  return value;
}

export function signFile(path, certificate) {
  const signed = `${path}.signed`;
  rmSync(signed, { force: true });
  try {
    run('osslsigncode', ['sign', '-pkcs12', setting('CAGE_WINDOWS_KEYSTORE'), '-readpass', setting('CAGE_WINDOWS_PASSWORD_FILE'),
      '-h', 'sha256', '-n', 'Super Cage', '-in', path, '-out', signed]);
    run('osslsigncode', ['verify', '-CAfile', certificate, '-in', signed]);
    renameSync(signed, path);
  } finally { rmSync(signed, { force: true }); }
}

function command(...names) {
  for (const name of names) {
    try { return run('/usr/bin/which', [name]).trim(); } catch { /* the next name */ }
  }
  throw new Error(`${names.join(' or ')} is not installed`);
}

export function signInstaller({ installer, version, sha, git, output }) {
  checkVersion(version);
  for (const name of ['CAGE_WINDOWS_KEYSTORE', 'CAGE_WINDOWS_PASSWORD_FILE']) setting(name);
  const sevenZip = command('7zz', '7z');
  const makensis = command('makensis');
  command('osslsigncode');
  const atCommit = path => execFileSync('git', ['-C', git, 'show', `${sha}:${path}`], { maxBuffer: 64 << 20 });
  const expected = pinnedNsis(atCommit('scripts/install-nsis.ps1').toString());
  const nsis = run(makensis, ['-VERSION']).trim().replace(/^v/, '');
  if (nsis !== expected) throw new Error(`makensis ${nsis}; this release packages with ${expected}`);
  const certificateText = atCommit('packaging/windows/publisher.pem');
  const key = publicKeyHash(certificateText);
  if (!pinnedKeys(atCommit('desktop/windows/PublisherKeys.cs').toString()).includes(key)) throw new Error(`${sha} does not pin the key ${key}; installed versions would refuse this package`);
  const stage = mkdtempSync(join(tmpdir(), 'cage-windows-sign-'));
  try {
    const certificate = join(stage, 'publisher.pem');
    writeFileSync(certificate, certificateText);
    const app = unpack(installer, join(stage, 'unpacked'), sevenZip);
    const problems = payloadProblems(app);
    if (problems.length) throw new Error(`The installer's files do not match its manifest: ${problems.slice(0, 5).join('; ')}`);
    if (readFileSync(join(app, 'Cage.install-id'), 'utf8') !== identity) throw new Error('This installer does not hold the application');
    if (readFileSync(join(app, 'version.txt'), 'utf8').trim() !== version) throw new Error(`The installer does not hold version ${version}`);
    rmSync(join(app, 'DEVELOPMENT-BUILD.txt'), { force: true });
    for (const program of programs) signFile(join(app, program), certificate);
    writeManifest(app);
    const source = join(stage, 'source');
    mkdirSync(source);
    execFileSync('tar', ['-xf', '-', '-C', source], { input: execFileSync('git', ['-C', git, 'archive', sha, 'packaging/windows'], { maxBuffer: 64 << 20 }) });
    const uninstaller = join(stage, 'sign-uninstaller');
    writeFileSync(uninstaller, `#!/bin/sh\nexec "${process.execPath}" "${self}" file "$1" "${certificate}"\n`);
    chmodSync(uninstaller, 0o700);
    const name = `Super-Cage-${version}-windows-amd64-setup-signed.exe`;
    const built = join(stage, name);
    run(makensis, ['-V2', '-INPUTCHARSET', 'UTF8', `-DAPP_DIR=${app}`, `-DVERSION=${version}`, `-DVERSION_NUMERIC=${version.split('-')[0]}.0`,
      `-DOUTPUT_FILE=${built}`, `-DFILE_MANIFEST=${join(app, manifestName)}`, `-DSIGN_COMMAND=${uninstaller}`, join(source, 'packaging/windows/Cage.nsi')]);
    run(process.execPath, [join(resolve(self, '..'), '../verify-windows-installer-icon.mjs'), built, join(source, 'packaging/windows/Cage.ico'), sevenZip]);
    signFile(built, certificate);
    const size = lstatSync(built).size;
    if (size >= maxInstallerBytes) throw new Error(`The signed installer is ${size} bytes; the updater limit is ${maxInstallerBytes}`);
    // The package as a user unpacks it, not the directory it was made from.
    const shipped = unpack(built, join(stage, 'shipped'), sevenZip);
    const differing = payloadProblems(shipped);
    if (differing.length) throw new Error(`The signed installer does not hold its payload: ${differing.slice(0, 5).join('; ')}`);
    for (const program of programs) run('osslsigncode', ['verify', '-CAfile', certificate, '-in', join(shipped, program)]);
    mkdirSync(output, { recursive: true });
    copyFileSync(built, join(output, name));
    return { name, size, key };
  } finally { rmSync(stage, { recursive: true, force: true }); }
}

function main([operation, ...args]) {
  if (operation === 'file' && args.length === 2) { signFile(...args); return 0; }
  if (operation === 'installer') {
    const value = name => args[args.indexOf(`--${name}`) + 1];
    if (['version', 'sha', 'git', 'output'].every(name => args.includes(`--${name}`)) && !args[0].startsWith('--')) {
      const result = signInstaller({ installer: resolve(args[0]), version: value('version'), sha: value('sha'), git: resolve(value('git')), output: resolve(value('output')) });
      console.log(`signed ${result.name} (${(result.size / 1048576).toFixed(0)} MiB) with the pinned key ${result.key}`);
      return 0;
    }
  }
  console.error('Usage: sign-windows.mjs installer <unsigned setup> --version V --sha SHA --git <repo> --output <directory>\n       sign-windows.mjs file <program> <certificate>');
  return 2;
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  try { process.exitCode = main(process.argv.slice(2)); }
  catch (error) { console.error(error.stderr ? `${error.message}\n${error.stderr}` : error.message); process.exitCode = 1; }
}
