import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

spec = importlib.util.spec_from_file_location('builder', Path(__file__).resolve().parents[1] / 'build.py')
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)

REPO = {'index': 'https://mirrors.kodi.tv/addons/omega/addons.xml.gz',
        'checksum': 'https://mirrors.kodi.tv/addons/omega/addons.xml.gz?sha256',
        'datadir': 'https://mirrors.kodi.tv/addons/omega/', 'zip_sha256': True}
GOOD = {'distribution': 'libreelec', 'version': '12.2.1', 'flavor': 'amlgx', 'architecture': 'aarch64',
        'device_tree': 'meson-sm1-x96-air-gbit',
        'image': {'url': 'https://releases.libreelec.tv/box.img.gz', 'sha256': 'a' * 64},
        'twin': {'url': 'https://releases.libreelec.tv/twin.img.gz', 'sha256': 'b' * 64},
        'addon_repositories': {'box': [REPO], 'twin': [REPO]}, 'addons': ['plugin.video.youtube']}


def entry(addon_id, version='1.0.0', requires=(), platform=()):
    return {'id': addon_id, 'version': version, 'platform': list(platform), 'zip_sha256': True,
            'url': f'https://mirrors.kodi.tv/addons/omega/{addon_id}/{addon_id}-{version}.zip',
            'requires': list(requires)}


class ConfigTests(unittest.TestCase):
    def test_accepts_only_pinned_releases_trusted_sources_and_plain_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'tvbox.json'
            path.write_text(json.dumps(GOOD))
            self.assertEqual(builder.read_config(path), GOOD)
            for changes in [{'version': '12.0.2'}, {'flavor': 'amlogic-ng'}, {'architecture': 'arm'},
                    {'distribution': 'osmc'}, {'device_tree': '../x96'}, {'addons': ['a b']},
                    {'addons': ['$(id)']}, {'image': {'url': 'https://elsewhere.invalid/x.img.gz', 'sha256': 'a' * 64}},
                    {'twin': {'url': 'https://releases.libreelec.tv/t.img.gz', 'sha256': 'short'}},
                    {'addon_repositories': {'box': [{**REPO, 'datadir': 'https://elsewhere.invalid/'}], 'twin': [REPO]}},
                    {'addon_repositories': {'box': [REPO]}}]:
                path.write_text(json.dumps({**GOOD, **changes}))
                with self.assertRaises(ValueError, msg=changes):
                    builder.read_config(path)

    def test_untrusted_download_rejected_before_network(self):
        for url in ['http://releases.libreelec.tv/x', 'https://elsewhere.invalid/',
                    'https://addons.libreelec.tv/11.0/ARMv8/aarch64/addons.xml.gz']:
            with self.assertRaises(ValueError):
                builder.download(url, Path('/not-written'))


class ResolverTests(unittest.TestCase):
    def test_dependencies_first_and_optional_provided_and_core_apis_skipped(self):
        repo = {'plugin.video.youtube': entry('plugin.video.youtube', '7.4.4', [
                    ('xbmc.python', '3.0.0', False), ('script.module.requests', '2.27.1', False),
                    ('inputstream.adaptive', '19.0.0', False), ('script.module.pysocks', '0', True)]),
                'script.module.requests': entry('script.module.requests', '2.31.0', [('script.module.idna', '0', False)]),
                'script.module.idna': entry('script.module.idna', '3.4'),
                'inputstream.adaptive': entry('inputstream.adaptive', '21.5.26.1', [('kodi.binary.global.main', '2.0.2', False)])}
        order = [e['id'] for e in builder.resolve(['plugin.video.youtube'], [repo], {'xbmc.python'})]
        self.assertEqual(order, ['script.module.idna', 'script.module.requests', 'inputstream.adaptive', 'plugin.video.youtube'])

    def test_first_repository_wins(self):
        distro, official = {'a': entry('a', '2.0')}, {'a': entry('a', '9.0')}
        self.assertEqual(builder.resolve(['a'], [distro, official], set())[0]['version'], '2.0')

    def test_missing_old_or_foreign_platform_addons_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'plugin.x -> missing'):
            builder.resolve(['plugin.x'], [{'plugin.x': entry('plugin.x', requires=[('missing', '0', False)])}], set())
        with self.assertRaisesRegex(ValueError, 'older'):
            builder.resolve(['a'], [{'a': entry('a', requires=[('b', '2.0', False)]), 'b': entry('b', '1.9.9')}], set())
        with self.assertRaisesRegex(ValueError, 'Linux'):
            builder.resolve(['a'], [{'a': entry('a', platform=['windx'])}], set())

    def test_version_ordering(self):
        self.assertGreater(builder.version_key('21.5.26.1'), builder.version_key('21.5.15.3'))
        self.assertGreater(builder.version_key('1.0.10'), builder.version_key('1.0.9+matrix.1'))


class StorageTests(unittest.TestCase):
    def test_addon_archive_cannot_write_outside_its_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bad = root / 'a-1.0.0.zip'
            with zipfile.ZipFile(bad, 'w') as archive:
                archive.writestr('a/addon.xml', '<addon/>')
                archive.writestr('other/evil.py', 'x')
            with patch.object(builder, 'download', return_value=bad):
                with self.assertRaisesRegex(ValueError, 'Unsafe'):
                    builder.install_addons([{**entry('a'), 'zip_sha256': False}], root / 'addons', root)
            self.assertFalse((root / 'addons/other').exists())

    def test_overlay_cannot_reference_host_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'outside').symlink_to('/etc/passwd')
            with self.assertRaises(ValueError):
                builder.validate_overlay(root)

    def test_first_boot_units_grow_storage_and_enable_only_installed_addons(self):
        with tempfile.TemporaryDirectory() as directory:
            tree = Path(directory)
            builder.firstboot(tree, [])
            wants = tree / '.config/system.d/kodi.service.wants'
            self.assertEqual(sorted(p.name for p in wants.iterdir()), ['openfactory-grow-storage.service'])
            self.assertFalse((tree / '.config/openfactory/kodi-addons.json').exists())
            shutil.rmtree(tree / '.config')
            builder.firstboot(tree, ['script.module.idna', 'plugin.video.youtube'])
            self.assertEqual(sorted(p.name for p in wants.iterdir()),
                ['openfactory-grow-storage.service', 'openfactory-kodi-addons.service'])
            self.assertEqual(str((wants / 'openfactory-kodi-addons.service').readlink()),
                '/storage/.config/system.d/openfactory-kodi-addons.service')
            self.assertEqual(json.loads((tree / '.config/openfactory/kodi-addons.json').read_text()),
                ['script.module.idna', 'plugin.video.youtube'])
            self.assertFalse((tree / '.please_resize_me').exists())

    def test_owner_files_cannot_shadow_an_installed_addon(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            overlay = root / 'overlay'
            (overlay / '.kodi/addons/a').mkdir(parents=True)
            (root / 'work').mkdir()
            with self.assertRaisesRegex(ValueError, 'already define'):
                builder.storage_tree(root / 'work', [entry('a')], root / 'cache', overlay)


@unittest.skipUnless(all(shutil.which(t) for t in ('sfdisk', 'mke2fs', 'e2fsck', 'dumpe2fs', 'debugfs')),
                     'needs util-linux and e2fsprogs')
class RebuildTests(unittest.TestCase):
    def make_image(self, root, label):
        image = root / 'disk.img'
        image.write_bytes(b'')
        subprocess.run(['truncate', '-s', '48M', image], check=True)
        layout = 'label: ' + label + '\n2048,16384,' + ('c' if label == 'dos' else 'EBD0A0A2-B9E5-4433-87C0-68B6B72699C7') + '\n18432,,\n'
        subprocess.run(['sfdisk', '--quiet', image], input=layout, text=True, check=True)
        _, _, storage = builder.partitions(image)
        fs = root / 'orig.ext4'
        subprocess.run(['mke2fs', '-q', '-F', '-t', 'ext4', '-L', 'STORAGE', '-U', '11111111-2222-3333-4444-555555555555',
                        fs, str(storage['size'] // 2) + 'k'], check=True)
        with image.open('r+b') as out:
            out.seek(storage['start'] * 512)
            out.write(fs.read_bytes())
        return image

    def test_storage_is_replaced_with_the_tree_keeping_uuid_label_and_layout(self):
        for label in ('dos', 'gpt'):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                image = self.make_image(root, label)
                table, system, storage = builder.partitions(image)
                tree = root / 'tree'
                (tree / '.kodi/userdata').mkdir(parents=True)
                (tree / '.kodi/userdata/advancedsettings.xml').write_text('<advancedsettings/>')
                work = root / 'work'
                work.mkdir()
                with patch.object(builder, 'MIN_STORAGE', 32 * 1024**2):
                    builder.rebuild(image, table, storage, tree, work, gpt=label == 'gpt')
                _, system_after, storage_after = builder.partitions(image)
                self.assertEqual(system_after, system)
                self.assertEqual(storage_after['start'], storage['start'])
                if label == 'gpt':
                    subprocess.run(['sfdisk', '-V', image], check=True, capture_output=True)
                fs = root / 'after.ext4'
                with image.open('rb') as src:
                    src.seek(storage_after['start'] * 512)
                    fs.write_bytes(src.read(storage_after['size'] * 512))
                info = subprocess.check_output(['dumpe2fs', '-h', fs], stderr=subprocess.DEVNULL, text=True)
                self.assertIn('11111111-2222-3333-4444-555555555555', info)
                self.assertIn('STORAGE', info)
                listing = subprocess.check_output(['debugfs', '-R', 'cat /.kodi/userdata/advancedsettings.xml', fs],
                    stderr=subprocess.DEVNULL, text=True)
                self.assertEqual(listing, '<advancedsettings/>')


if __name__ == '__main__':
    unittest.main()
