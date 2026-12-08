#!/usr/bin/env python3
"""Customise a pinned upstream LibreELEC/CoreELEC TV-box image for one device tree.

Upstream owns the kernel, drivers, Kodi and the image layout. This adapter only
selects the device tree, fills the writable STORAGE partition (owner files plus
Kodi add-ons from the distribution's own repositories) and packages the result
with an x86-64 LibreELEC twin carrying the same STORAGE content, so the Kodi
layer can be booted in a VM. The box image itself is never booted here.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parent
RELEASES = {'libreelec': '12.2.1', 'coreelec': '21.3'}
FLAVORS = {'libreelec': {'amlgx': 'aarch64'}, 'coreelec': {'amlogic-ng': 'arm', 'amlogic-ne': 'aarch64'}}
TRUSTED = ('https://releases.libreelec.tv/', 'https://github.com/CoreELEC/CoreELEC/releases/download/21.3-Omega/',
           'https://mirrors.kodi.tv/addons/omega/', 'https://addons.libreelec.tv/12.2.0/',
           'https://addons.coreelec.org/Amlogic-ng/21.3/', 'https://addons.coreelec.org/Amlogic-ne/21.3/')
ADDON_ID = re.compile(r'[a-z0-9][a-z0-9._-]{0,127}')
SECTOR = 512
MIN_STORAGE = 256 * 1024**2  # with 4 KiB blocks, room to grow online to large cards


def digest(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def run(*args, **kwargs):
    print('+', ' '.join(map(str, args)), flush=True)
    return subprocess.run([str(a) for a in args], check=True, **kwargs)


def read_config(path):
    config = json.loads(Path(path).read_text())
    distribution = config.get('distribution')
    sha = re.compile(r'[0-9a-f]{64}')
    sources = [config.get('image'), config.get('twin')]
    repos = config.get('addon_repositories') or {}
    if (RELEASES.get(distribution) != config.get('version')
            or FLAVORS.get(distribution, {}).get(config.get('flavor')) != config.get('architecture')
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}', config.get('device_tree', ''))
            or any(not isinstance(s, dict) or not sha.fullmatch(s.get('sha256', ''))
                   or not str(s.get('url', '')).startswith(TRUSTED) for s in sources)
            or set(repos) != {'box', 'twin'}
            or any(not isinstance(r, dict) or not all(str(r.get(k, '')).startswith(TRUSTED) for k in ('index', 'checksum', 'datadir'))
                   or not isinstance(r.get('zip_sha256'), bool) for side in repos.values() for r in side)
            or not isinstance(config.get('addons'), list)
            or not all(isinstance(a, str) and ADDON_ID.fullmatch(a) for a in config['addons'])):
        raise ValueError('Invalid pinned TV-box release, device tree or add-on selection')
    return config


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith('https://'):
            raise ValueError('Upstream redirect leaves HTTPS')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_HttpsOnly)


def download(url, path, *, sha256=None, max_bytes=2 * 1024**3):
    if not url.startswith(TRUSTED):
        raise ValueError('Only pinned upstream sources are supported')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if sha256 and path.is_file() and digest(path) == sha256:
        return path
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.download-')
    try:
        with os.fdopen(fd, 'wb') as out, _OPENER.open(url, timeout=60) as response:
            count = 0
            while block := response.read(1024**2):
                count += len(block)
                if count > max_bytes:
                    raise ValueError('Upstream download exceeds its size bound')
                out.write(block)
        if sha256 and digest(name) != sha256:
            raise ValueError('Pinned upstream input checksum mismatch: ' + url)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    return path


def partitions(image):
    table = json.loads(subprocess.check_output(['sfdisk', '--json', str(image)]))['partitiontable']
    parts = table['partitions']
    if len(parts) != 2:
        raise ValueError('Unexpected upstream partition layout')
    return table, parts[0], parts[1]


def fat(image, part):
    return f"{image}@@{part['start'] * SECTOR}"


def mread(image, part, name):
    return subprocess.check_output(['mtype', '-i', fat(image, part), '::/' + name])


def mwrite(image, part, name, data):
    with tempfile.NamedTemporaryFile() as tmp:
        tmp.write(data)
        tmp.flush()
        run('mcopy', '-o', '-i', fat(image, part), tmp.name, '::/' + name)


def mlist(image, part, directory):
    out = subprocess.run(['mdir', '-b', '-i', fat(image, part), '::/' + directory],
        capture_output=True, text=True)
    return {PurePosixPath(line.strip()).name for line in out.stdout.splitlines() if line.strip()} if out.returncode == 0 else set()


def unpacked(source, work, name):
    image = work / name
    with gzip.open(source) as src, image.open('wb') as out:
        shutil.copyfileobj(src, out, 16 * 1024**2)
    return image


def system_addons(image, part, work):
    """Add-on ids the read-only system image already provides."""
    squash = work / 'SYSTEM'
    run('mcopy', '-o', '-i', fat(image, part), '::/SYSTEM', squash)
    listing = subprocess.check_output(['unsquashfs', '-l', str(squash)], text=True)
    squash.unlink()
    found = re.findall(r'^squashfs-root/usr/(?:share|lib)/kodi/addons/([^/\n]+)/addon\.xml$', listing, re.M)
    if 'xbmc.python' not in found:
        raise ValueError('Upstream system image lists no Kodi add-ons')
    return set(found)


def version_key(text):
    return tuple(int(x) for x in re.findall(r'\d+', text.split('~')[0].split('+')[0]))


def load_repository(repo, cache):
    """Newest entry per add-on id from a checksummed Kodi repository index."""
    name = hashlib.sha256(repo['index'].encode()).hexdigest()[:16]
    expected = download(repo['checksum'], cache / (name + '.sha256'), max_bytes=4096).read_text().split()[0]
    index = download(repo['index'], cache / (name + '.xml.gz'), max_bytes=64 * 1024**2)
    if digest(index) != expected:
        index.unlink()
        raise ValueError('Add-on repository index failed its checksum: ' + repo['index'])
    entries = {}
    for addon in ET.fromstring(gzip.decompress(index.read_bytes())).findall('addon'):
        addon_id, version = addon.get('id', ''), addon.get('version', '')
        if not ADDON_ID.fullmatch(addon_id) or not re.fullmatch(r'[0-9][0-9A-Za-z.+~_-]*', version):
            continue
        if addon_id in entries and version_key(entries[addon_id]['version']) >= version_key(version):
            continue
        requires = addon.find('requires')
        meta = next((e for e in addon.findall('extension') if e.get('point') == 'xbmc.addon.metadata'), None)
        platform = (meta.findtext('platform') if meta is not None else '') or ''
        path = (meta.findtext('path') if meta is not None else '') or f'{addon_id}/{addon_id}-{version}.zip'
        if PurePosixPath(path).is_absolute() or '..' in PurePosixPath(path).parts:
            continue
        entries[addon_id] = {'id': addon_id, 'version': version, 'platform': platform.split(),
            'url': repo['datadir'].rstrip('/') + '/' + path, 'zip_sha256': repo['zip_sha256'],
            'requires': [(i.get('addon', ''), i.get('version') or '0', i.get('optional') == 'true')
                         for i in (requires if requires is not None else [])]}
    return entries


def resolve(requested, repositories, provided):
    """Requested add-ons plus required dependencies, dependencies first."""
    ordered, seen = [], set()

    def visit(addon_id, minimum, chain):
        if addon_id in provided or addon_id.startswith('kodi.binary.'):
            return
        if addon_id in seen:
            return
        entry = next((repo[addon_id] for repo in repositories if addon_id in repo), None)
        if entry is None:
            raise ValueError('Kodi add-on not found in the release repositories: ' + ' -> '.join(chain + [addon_id]))
        if version_key(entry['version']) < version_key(minimum):
            raise ValueError(f'{addon_id} {entry["version"]} is older than the required {minimum}')
        if entry['platform'] and not {'all', 'linux'} & set(entry['platform']):
            raise ValueError(f'{addon_id} does not support Linux ({" ".join(entry["platform"])})')
        seen.add(addon_id)
        for dependency, version, optional in entry['requires']:
            if not optional:
                visit(dependency, version, chain + [addon_id])
        ordered.append(entry)

    for addon_id in requested:
        visit(addon_id, '0', [])
    return ordered


def install_addons(entries, destination, cache):
    record = []
    for entry in entries:
        name = PurePosixPath(entry['url']).name
        expected = None
        if entry['zip_sha256']:
            expected = download(entry['url'] + '.sha256', cache / (name + '.sha256'), max_bytes=4096).read_text().split()[0]
        path = download(entry['url'], cache / name, sha256=expected, max_bytes=512 * 1024**2)
        with zipfile.ZipFile(path) as archive:
            for member in archive.infolist():
                parts = PurePosixPath(member.filename).parts
                mode = member.external_attr >> 16
                if (not parts or parts[0] != entry['id'] or '..' in parts or member.filename.startswith('/')
                        or '\\' in member.filename or stat.S_ISLNK(mode)):
                    raise ValueError('Unsafe add-on archive member in ' + name)
            archive.extractall(destination)
            for member in archive.infolist():
                if (member.external_attr >> 16) & 0o111 and not member.is_dir():
                    (destination / member.filename).chmod(0o755)
        record.append({'id': entry['id'], 'version': entry['version'], 'url': entry['url'],
            'sha256': digest(path), 'checksum_published': entry['zip_sha256']})
    return record


def validate_overlay(path):
    if path.exists():
        root = path.resolve()
        for entry in path.rglob('*'):
            if not entry.resolve().is_relative_to(root):
                raise ValueError('Overlay symlink escapes its workspace')
            if not (entry.is_file() or entry.is_dir()):
                raise ValueError('Overlay contains a special file')


def firstboot(tree, ids):
    """One-shot units run from STORAGE (a systemd unit path on LibreELEC and CoreELEC):
    grow STORAGE to the whole card, and enable the copied add-ons through Kodi's local
    JSON-RPC, since Kodi registers add-ons it finds on disk as disabled."""
    state = tree / '.config/openfactory'
    state.mkdir(parents=True, exist_ok=True)
    units = tree / '.config/system.d'
    (units / 'kodi.service.wants').mkdir(parents=True, exist_ok=True)
    jobs = {'openfactory-grow-storage.service': 'grow-storage.sh'}
    if ids:
        (state / 'kodi-addons.json').write_text(json.dumps(ids, indent=2) + '\n')
        jobs['openfactory-kodi-addons.service'] = 'enable-kodi-addons.py'
    for unit, script in jobs.items():
        shutil.copyfile(ROOT / 'firstboot' / script, state / script)
        shutil.copyfile(ROOT / 'firstboot' / unit, units / unit)
        (units / 'kodi.service.wants' / unit).symlink_to('/storage/.config/system.d/' + unit)


def storage_tree(work, addon_entries, cache, overlay):
    tree = work / 'storage'
    tree.mkdir()
    if overlay.is_dir():
        shutil.copytree(overlay, tree, dirs_exist_ok=True, symlinks=True)
    addons = tree / '.kodi/addons'
    for entry in addon_entries:
        if (addons / entry['id']).exists():
            raise ValueError('Owner files already define add-on ' + entry['id'])
    addons.mkdir(parents=True, exist_ok=True)
    record = install_addons(addon_entries, addons, cache)
    firstboot(tree, [e['id'] for e in addon_entries])
    return tree, record


def filesystem_options(partition):
    """Recreate STORAGE with upstream's own UUID (the boot arguments name it), label and features."""
    info = subprocess.check_output(['dumpe2fs', '-h', str(partition)], stderr=subprocess.DEVNULL, text=True)
    field = dict(line.split(':', 1) for line in info.splitlines() if ':' in line)
    return {'uuid': field['Filesystem UUID'].strip(), 'label': field['Filesystem volume name'].strip(),
        'features': ','.join(field['Filesystem features'].split()), 'inode': field['Inode size'].strip()}


def rebuild(image, table, storage_part, tree, work, *, gpt):
    """Replace STORAGE with a filesystem holding the tree; first boot grows it online."""
    original = work / 'storage.orig'
    with image.open('rb') as src, original.open('wb') as out:
        src.seek(storage_part['start'] * SECTOR)
        out.write(src.read(storage_part['size'] * SECTOR))
    opts = filesystem_options(original)
    used = sum(p.stat().st_size + 4096 for p in tree.rglob('*') if p.is_file() and not p.is_symlink())
    size = max(MIN_STORAGE, (used * 5 // 4 + 64 * 1024**2) // 1024**2 * 1024**2)
    fs = work / 'storage.ext4'
    run('mke2fs', '-q', '-F', '-t', 'ext4', '-O', 'none,' + opts['features'], '-b', '4096',
        '-I', opts['inode'], '-L', opts['label'], '-U', opts['uuid'], '-E', 'root_owner=0:0',
        '-d', tree, fs, str(size // 1024) + 'k')
    run('e2fsck', '-fn', fs, stdout=subprocess.DEVNULL)
    start = storage_part['start'] * SECTOR
    tail = 33 * SECTOR if gpt else 0
    with image.open('r+b') as out, fs.open('rb') as src:
        out.truncate(start)
        out.seek(start)
        shutil.copyfileobj(src, out, 16 * 1024**2)
        out.truncate(start + size + tail)
    if gpt:
        run('sfdisk', '--quiet', '--relocate', 'gpt-bak-std', image)
    subprocess.run(['sfdisk', '--quiet', '--no-reread', '--no-tell-kernel', '-N', '2', str(image)],
        input=f'{storage_part["start"]},{size // SECTOR}\n', text=True, check=True)
    _, _, after = partitions(image)
    if after['start'] != storage_part['start'] or after['size'] != size // SECTOR:
        raise ValueError('STORAGE partition was not resized as requested')
    original.unlink()
    fs.unlink()
    return opts


def select_device_tree(image, system, config):
    tree = config['device_tree'] + '.dtb'
    if config['distribution'] == 'libreelec':
        if tree not in mlist(image, system, 'amlogic'):
            raise ValueError('Device tree is not in the upstream image: ' + tree)
        env = mread(image, system, 'uEnv.ini').decode()
        if env.count('@@DTB_NAME@@') != 1:
            raise ValueError('Upstream uEnv.ini changed')
        mwrite(image, system, 'uEnv.ini', env.replace('@@DTB_NAME@@', tree).encode())
    else:
        if tree not in mlist(image, system, 'device_trees'):
            raise ValueError('Device tree is not in the upstream image: ' + tree)
        mwrite(image, system, 'dtb.img', mread(image, system, 'device_trees/' + tree))


def twin_boots_storage(image, system):
    """Boot the x86 twin straight into 'run' (system + STORAGE on this disk), not the installer."""
    for name, old, new in (('syslinux.cfg', 'DEFAULT installer', 'DEFAULT run'),
                           ('EFI/BOOT/grub.cfg', 'set default="Installer"', 'set default="Run"')):
        text = mread(image, system, name).decode()
        if text.count(old) != 1:
            raise ValueError('Upstream twin boot menu changed: ' + name)
        mwrite(image, system, name, text.replace(old, new).encode())


def package(config, box, twin, addons, opts):
    output = ROOT / 'output'
    output.mkdir(exist_ok=True)
    stem = f"{config['distribution']}-{config['version']}-{config['flavor']}-{config['device_tree']}"
    files = {'images/' + stem + '.img.gz': box, 'twin/libreelec-12.2.1-x86_64-twin.qcow2': twin}
    notes = output / 'INSTALL.txt'
    notes.write_text(
        f"{'LibreELEC' if config['distribution'] == 'libreelec' else 'CoreELEC'} {config['version']} "
        f"({config['flavor']}) for device tree {config['device_tree']}\n\n"
        'Write images/*.img.gz to an SD card or USB stick (for example with balenaEtcher or\n'
        '`gunzip -c IMAGE | dd of=/dev/sdX bs=4M`), insert it and start the box with its\n'
        'reset/toothpick button held so the Amlogic bootloader boots external media.\n'
        'Nothing is written to the box internal storage (eMMC) and Android stays installed.\n\n'
        'This image was not booted on a TV box by OpenFactory. Its Kodi configuration was\n'
        'checked by booting twin/ (LibreELEC for x86-64 with the same STORAGE files) in a VM.\n'
        'Whether this device tree drives your box (video output, Wi-Fi, remote) depends on\n'
        'the exact board revision; see the LibreELEC or CoreELEC hardware wiki.\n')
    files['INSTALL.txt'] = notes
    files['LICENSE'] = ROOT / 'LICENSE'
    overlay = ROOT / 'config/storage'
    if overlay.is_dir():
        for path in sorted(overlay.rglob('*')):
            if path.is_file() and not path.is_symlink():
                files['sources/' + str(path.relative_to(ROOT))] = path
    addon_record = output / 'addons.json'
    addon_record.write_text(json.dumps(addons, indent=2, sort_keys=True) + '\n')
    files['metadata/addons.json'] = addon_record
    manifest = {'schema_version': 1, 'distribution': config['distribution'], 'version': config['version'],
        'flavor': config['flavor'], 'device_tree': config['device_tree'],
        'board': config['flavor'] + ':' + config['device_tree'], 'architecture': config['architecture'],
        'hardware_tested': False, 'runtime_tested': False,
        'images': [{'filename': 'images/' + stem + '.img.gz', 'type': 'sd-card', 'sha256': digest(box)}],
        'twin': {'filename': 'twin/libreelec-12.2.1-x86_64-twin.qcow2', 'architecture': 'x86_64',
                 'boot_profile': 'pc-uefi-disk', 'sha256': digest(twin), 'source_sha256': config['twin']['sha256']},
        'image_url': config['image']['url'], 'image_sha256': config['image']['sha256'],
        'storage_uuid': opts['uuid'], 'addons': [a['id'] for a in addons['box']],
        'builder_revision': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT).decode().strip(),
        'files': {name: digest(path) for name, path in sorted(files.items())}}
    temporary = output / 'kodi-tvbox-firmware.zip.tmp'
    with zipfile.ZipFile(temporary, 'w') as archive:
        for name, path in sorted(files.items()):
            compress = zipfile.ZIP_STORED if name.startswith(('images/', 'twin/')) else zipfile.ZIP_DEFLATED
            archive.write(path, name, compress_type=compress)
        archive.writestr('manifest.json', json.dumps(manifest, indent=2, sort_keys=True) + '\n',
            compress_type=zipfile.ZIP_DEFLATED)
    temporary.replace(output / 'kodi-tvbox-firmware.zip')
    return manifest


def build_side(config, side, source, name, work, cache, overlay):
    image = unpacked(source, work, name)
    table, system, storage = partitions(image)
    provided = system_addons(image, system, work)
    repositories = [load_repository(repo, cache / 'repos') for repo in config['addon_repositories'][side]]
    entries = resolve(config['addons'], repositories, provided)
    side_work = work / side
    side_work.mkdir()
    tree, record = storage_tree(side_work, entries, cache / 'addons', overlay)
    if side == 'box':
        select_device_tree(image, system, config)
    else:
        twin_boots_storage(image, system)
    opts = rebuild(image, table, storage, tree, side_work, gpt=table['label'] == 'gpt')
    return image, record, opts


def main():
    config = read_config(ROOT / 'config/tvbox.json')
    cache = Path(os.environ.get('KODI_TVBOX_CACHE_DIR', ROOT / '.cache')).resolve()
    overlay = ROOT / 'config/storage'
    validate_overlay(overlay)
    sources = {side: download(config[side]['url'], cache / 'images' / PurePosixPath(config[side]['url']).name,
                              sha256=config[side]['sha256']) for side in ('image', 'twin')}
    with tempfile.TemporaryDirectory(prefix='.tvbox-', dir=ROOT) as work:
        work = Path(work)
        box, box_addons, opts = build_side(config, 'box', sources['image'], 'box.img', work, cache, overlay)
        twin_raw, twin_addons, _ = build_side(config, 'twin', sources['twin'], 'twin.img', work, cache, overlay)
        run('gzip', '-n', '-6', box)
        boxed = work / 'box.img.gz'
        twin = work / 'twin.qcow2'
        run('qemu-img', 'convert', '-q', '-c', '-f', 'raw', '-O', 'qcow2', twin_raw, twin)
        manifest = package(config, boxed, twin, {'box': box_addons, 'twin': twin_addons}, opts)
    print(json.dumps({'artifact': 'output/kodi-tvbox-firmware.zip', 'board': manifest['board'],
        'addons': manifest['addons'], 'hardware_tested': False}), flush=True)


if __name__ == '__main__':
    main()
