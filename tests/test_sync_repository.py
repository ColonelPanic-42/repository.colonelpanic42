import hashlib
import json
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import sync_repository as sync  # noqa: E402


def test_repository_addon_xml_uses_the_current_repository_dir_schema():
    root = ET.parse(ROOT / 'repository.colonelpanic42' / 'addon.xml').getroot()
    repository = root.find("extension[@point='xbmc.addon.repository']/dir")

    assert repository is not None
    assert repository.findtext('info', '').endswith('/master/addons.xml')
    assert repository.findtext('checksum', '').endswith('/master/addons.xml.md5')
    assert repository.findtext('datadir', '').endswith('/master/zips/')
    assert repository.find('info').get('compressed') == 'false'
    assert repository.find('datadir').get('zip') == 'true'


def addon_xml(addon_id='plugin.test', version='1.0.0', declaration=True):
    prefix = '<?xml version="1.0" encoding="UTF-8"?>\n' if declaration else ''
    return (prefix +
            f'<addon id="{addon_id}" version="{version}" name="Test">\n'
            '  <extension point="xbmc.addon.metadata"><summary>Test</summary></extension>\n'
            '</addon>\n')


def write_test_zip(path, addon_id='plugin.test', version='1.0.0', extra_entries=None, xml_text=None):
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr(f'{addon_id}/addon.xml', xml_text if xml_text is not None else addon_xml(addon_id, version))
        archive.writestr(f'{addon_id}/default.py', 'print("test")\n')
        for name, contents in (extra_entries or {}).items():
            archive.writestr(name, contents)
    return path


def test_inspect_addon_zip_reads_metadata_and_preserves_kodi_version(tmp_path):
    zip_path = write_test_zip(tmp_path / 'release.zip', version='8.0.0~beta15')

    metadata = sync.inspect_addon_zip(zip_path)

    assert metadata.addon_id == 'plugin.test'
    assert metadata.version == '8.0.0~beta15'
    assert metadata.canonical_filename == 'plugin.test-8.0.0~beta15.zip'


def test_inspect_addon_zip_rejects_a_non_zip(tmp_path):
    path = tmp_path / 'broken.zip'
    path.write_bytes(b'not a zip')

    with pytest.raises(sync.RepositorySyncError, match='not a valid zip'):
        sync.inspect_addon_zip(path)


@pytest.mark.parametrize('entries,match', [
    ({'other/addon.xml': '<addon/>'}, 'exactly one top-level'),
    ({'plugin.test/../evil.txt': 'bad'}, 'unsafe path'),
])
def test_inspect_addon_zip_rejects_unsafe_shapes(tmp_path, entries, match):
    zip_path = write_test_zip(tmp_path / 'release.zip', extra_entries=entries)

    with pytest.raises(sync.RepositorySyncError, match=match):
        sync.inspect_addon_zip(zip_path)


def test_inspect_addon_zip_rejects_symlinks(tmp_path):
    path = tmp_path / 'release.zip'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('plugin.test/addon.xml', addon_xml())
        info = zipfile.ZipInfo('plugin.test/link')
        info.external_attr = 0o120777 << 16
        archive.writestr(info, 'target')

    with pytest.raises(sync.RepositorySyncError, match='symlink'):
        sync.inspect_addon_zip(path)


@pytest.mark.parametrize('xml_text,match', [
    ('not xml', 'malformed'),
    ('<addon/>', 'missing an id or version'),
    ('<addon id="other" version="1.0.0"/>', 'does not match'),
    ('<addon id="plugin.test" version="not a version!"/>', 'not comparable'),
])
def test_inspect_addon_zip_rejects_invalid_addon_xml(tmp_path, xml_text, match):
    zip_path = write_test_zip(tmp_path / 'release.zip', xml_text=xml_text)

    with pytest.raises(sync.RepositorySyncError, match=match):
        sync.inspect_addon_zip(zip_path)


def test_inspect_addon_zip_rejects_missing_addon_xml_and_duplicates(tmp_path):
    missing = tmp_path / 'missing.zip'
    with zipfile.ZipFile(missing, 'w') as archive:
        archive.writestr('plugin.test/default.py', '')
    with pytest.raises(sync.RepositorySyncError, match='missing plugin.test/addon.xml'):
        sync.inspect_addon_zip(missing)

    duplicate = tmp_path / 'duplicate.zip'
    with zipfile.ZipFile(duplicate, 'w') as archive:
        archive.writestr('plugin.test/addon.xml', addon_xml())
        archive.writestr('plugin.test/addon.xml', addon_xml())
    with pytest.raises(sync.RepositorySyncError, match='duplicate entries'):
        sync.inspect_addon_zip(duplicate)


def test_version_key_orders_prerelease_before_release_and_tilde_like_dotted():
    beta = sync.version_key('8.0.0~beta15')
    stable = sync.version_key('8.0.0')

    assert beta < stable
    assert beta == sync.version_key('8.0.0.beta15')


def valid_registry(tmp_path, repos=('owner/repo',)):
    path = tmp_path / 'addons.json'
    path.write_text(json.dumps({'version': 1, 'addons': [{'repo': repo} for repo in repos]}), encoding='utf-8')
    return path


def test_load_registry_reads_unique_sources(tmp_path):
    sources = sync.load_registry(valid_registry(tmp_path, ('one/two', 'three/four')))

    assert sources == (sync.AddonSource('one/two'), sync.AddonSource('three/four'))


@pytest.mark.parametrize('payload,match', [
    ({'version': 2, 'addons': []}, 'version must be'),
    ({'version': 1}, 'addons list'),
    ({'version': 1, 'addons': [{'repo': 'missing-owner'}]}, 'owner/name'),
    ({'version': 1, 'addons': [{'repo': 'owner/repo', 'extra': True}]}, 'only a repo field'),
    ({'version': 1, 'addons': [{'repo': 'owner/repo'}, {'repo': 'owner/repo'}]}, 'duplicate'),
])
def test_load_registry_rejects_invalid_entries(tmp_path, payload, match):
    path = tmp_path / 'addons.json'
    path.write_text(json.dumps(payload), encoding='utf-8')

    with pytest.raises(sync.RepositorySyncError, match=match):
        sync.load_registry(path)


class FakeClient:
    def __init__(self, releases, payloads):
        self._releases = releases
        self._payloads = payloads
        self.downloaded = []

    def releases(self, repo):
        return self._releases

    def download(self, url, destination):
        self.downloaded.append(url)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self._payloads[url])


def release(tag, published_at, assets=(), draft=False):
    return sync.Release(tag=tag,
                        published_at=published_at,
                        draft=draft,
                        assets=tuple(sync.ReleaseAsset(name=name, download_url=url) for name, url in assets))


def test_download_latest_addon_uses_newest_non_draft_release(tmp_path):
    valid = tmp_path / 'valid.zip'
    write_test_zip(valid, version='1.2.0')
    payloads = {'https://example.test/new.zip': valid.read_bytes(),
                'https://example.test/draft.zip': b'draft'}
    client = FakeClient([
        release('draft', '2026-01-03T00:00:00Z', [('draft.zip', 'https://example.test/draft.zip')], draft=True),
        release('new', '2026-01-02T00:00:00Z', [('release.zip', 'https://example.test/new.zip')]),
        release('old', '2026-01-01T00:00:00Z'),
    ], payloads)

    path, metadata = sync.download_latest_addon(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')

    assert metadata.version == '1.2.0'
    assert path.read_bytes() == payloads['https://example.test/new.zip']
    assert client.downloaded == ['https://example.test/new.zip']


def test_download_latest_addon_rejects_ambiguous_zip_assets(tmp_path):
    client = FakeClient([
        release('new', '2026-01-02T00:00:00Z', [
            ('one.zip', 'https://example.test/one.zip'),
            ('two.zip', 'https://example.test/two.zip'),
        ])
    ], {})

    with pytest.raises(sync.RepositorySyncError, match='ambiguous zip assets'):
        sync.download_latest_addon(client, sync.AddonSource('owner/repo'), tmp_path)


def test_download_latest_addon_reposes_releases_without_zip_assets(tmp_path):
    client = FakeClient([release('new', '2026-01-02T00:00:00Z')], {})

    with pytest.raises(sync.RepositorySyncError, match='no published releases with zip assets'):
        sync.download_latest_addon(client, sync.AddonSource('owner/repo'), tmp_path)


def test_copy_immutable_package_uses_canonical_tilde_filename(tmp_path):
    source = write_test_zip(tmp_path / 'plugin.test-1.0.0.zip', version='1.0~beta1')
    metadata = sync.inspect_addon_zip(source)

    message = sync.copy_immutable_package(source, metadata, tmp_path / 'zips')

    target = tmp_path / 'zips' / 'plugin.test' / 'plugin.test-1.0~beta1.zip'
    assert message == 'added plugin.test 1.0~beta1'
    assert target.read_bytes() == source.read_bytes()
    assert (sync.copy_immutable_package(source, metadata, tmp_path / 'zips') ==
            'plugin.test 1.0~beta1 is already present')


def test_copy_immutable_package_rejects_replacing_a_version(tmp_path):
    source = write_test_zip(tmp_path / 'one.zip')
    metadata = sync.inspect_addon_zip(source)
    zips = tmp_path / 'zips'
    sync.copy_immutable_package(source, metadata, zips)

    replacement = write_test_zip(tmp_path / 'two.zip')
    replacement.write_bytes(replacement.read_bytes() + b'changed')

    with pytest.raises(sync.RepositorySyncError, match='different bytes'):
        sync.copy_immutable_package(replacement, metadata, zips)


def test_write_addon_zip_is_deterministic_and_has_addon_root(tmp_path):
    source = tmp_path / 'repository.test'
    source.mkdir()
    (source / 'addon.xml').write_text(addon_xml('repository.test', '1.0.0'), encoding='utf-8')
    (source / 'file.txt').write_text('contents', encoding='utf-8')

    first = tmp_path / 'first.zip'
    second = tmp_path / 'second.zip'
    metadata = sync.write_addon_zip(source, first)
    sync.write_addon_zip(source, second)

    assert metadata.addon_id == 'repository.test'
    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as archive:
        assert sorted(archive.namelist()) == ['repository.test/addon.xml', 'repository.test/file.txt']


def test_scan_packages_selects_highest_comparable_version(tmp_path):
    beta = tmp_path / 'zips' / 'plugin.test' / 'plugin.test-8.0.0~beta15.zip'
    stable = tmp_path / 'zips' / 'plugin.test' / 'plugin.test-8.0.0.zip'
    beta.parent.mkdir(parents=True)
    write_test_zip(beta, version='8.0.0~beta15')
    write_test_zip(stable, version='8.0.0')

    packages = sync.scan_packages(tmp_path / 'zips')

    assert packages['plugin.test'].version == '8.0.0'


def test_scan_packages_rejects_wrong_directory_and_filename(tmp_path):
    wrong_dir = tmp_path / 'zips' / 'wrong' / 'plugin.test-1.0.0.zip'
    wrong_dir.parent.mkdir(parents=True)
    write_test_zip(wrong_dir)
    with pytest.raises(sync.RepositorySyncError, match='wrong add-on directory'):
        sync.scan_packages(tmp_path / 'zips')

    wrong_name = tmp_path / 'zips' / 'plugin.test' / 'release.zip'
    wrong_name.parent.mkdir(parents=True)
    write_test_zip(wrong_name)
    with pytest.raises(sync.RepositorySyncError, match='canonical name'):
        sync.scan_packages(tmp_path / 'zips')


def test_strip_xml_declaration_removes_only_declaration():
    stripped = sync.strip_xml_declaration('<?xml version="1.0"?>\n<addon>\n  <x/>\n</addon>\n')

    assert stripped == '<addon>\n  <x/>\n</addon>'


def test_generate_index_writes_latest_xml_and_matching_md5(tmp_path):
    zip_path = tmp_path / 'zips' / 'plugin.test' / 'plugin.test-1.0.0.zip'
    zip_path.parent.mkdir(parents=True)
    write_test_zip(zip_path)

    xml_changed, md5_changed = sync.generate_index(tmp_path / 'zips', tmp_path)

    contents = (tmp_path / 'addons.xml').read_bytes()
    assert xml_changed is True
    assert md5_changed is True
    assert b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' in contents
    assert contents.count(b'<addon id="plugin.test"') == 1
    assert (tmp_path / 'addons.xml.md5').read_text(encoding='utf-8') == hashlib.md5(contents).hexdigest()
    assert sync.generate_index(tmp_path / 'zips', tmp_path) == (False, False)


def test_sync_repository_builds_repository_package_and_downloads_external_addon(tmp_path):
    repo_source = tmp_path / 'repository.test'
    repo_source.mkdir()
    (repo_source / 'addon.xml').write_text(addon_xml('repository.test', '1.0.0'), encoding='utf-8')
    external = write_test_zip(tmp_path / 'external.zip', addon_id='plugin.external', version='2.0.0')
    config = valid_registry(tmp_path)
    client = FakeClient([
        release('v2', '2026-01-02T00:00:00Z', [('external.zip', 'https://example.test/external.zip')])
    ], {'https://example.test/external.zip': external.read_bytes()})

    messages = sync.sync_repository(config_path=config,
                                    output_root=tmp_path,
                                    repository_addon_dir=repo_source,
                                    zips_root=tmp_path / 'zips',
                                    client=client)

    assert 'built repository.test 1.0.0' in messages
    assert 'added plugin.external 2.0.0' in messages
    assert (tmp_path / 'zips' / 'repository.test' / 'repository.test-1.0.0.zip').exists()
    assert (tmp_path / 'zips' / 'plugin.external' / 'plugin.external-2.0.0.zip').exists()
    assert b'plugin.external' in (tmp_path / 'addons.xml').read_bytes()
