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


def test_generated_index_paths_exist_and_platform_directories_match():
    root = ET.parse(ROOT / 'addons.xml').getroot()

    entries = root.findall('addon')
    assert entries
    for entry in entries:
        metadata = entry.find("extension[@point='xbmc.addon.metadata']")
        path_text = metadata.findtext('path')
        package_path = ROOT / 'zips' / path_text
        assert package_path.is_file()
        assert metadata.findtext('size') == str(package_path.stat().st_size)
        if '+' in package_path.parent.name:
            assert package_path.parent.name == f"{entry.get('id')}+{metadata.findtext('platform')}"

    sabr_entries = root.findall("addon[@id='inputstream.sabr']")
    sabr_platform_dirs = [path for path in (ROOT / 'zips').iterdir()
                          if path.is_dir() and path.name.startswith('inputstream.sabr+')]
    assert len(sabr_entries) == len(sabr_platform_dirs)
    assert len({entry.find("extension[@point='xbmc.addon.metadata']").findtext('platform')
                for entry in sabr_entries}) == len(sabr_entries)


def addon_xml(addon_id='plugin.test', version='1.0.0', declaration=True, platform=None):
    prefix = '<?xml version="1.0" encoding="UTF-8"?>\n' if declaration else ''
    platform_xml = f'<platform>{platform}</platform>' if platform else ''
    return (prefix +
            f'<addon id="{addon_id}" version="{version}" name="Test">\n'
            f'  <extension point="xbmc.addon.metadata"><summary>Test</summary>{platform_xml}</extension>\n'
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
    ('<addon id="plugin.test" version="1.0.0"/>', 'no metadata extension'),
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


def test_version_key_uses_kodi_tilde_ordering():
    beta = sync.version_key('8.0.0~beta15')
    stable = sync.version_key('8.0.0')

    assert beta < stable
    assert sync.version_key('8.0.0.beta15') > stable
    assert sync.version_key('21.1.1~armv8a32') < sync.version_key('21.1.1')
    assert sync.version_key('8.0.0~beta15') < sync.version_key('8.0.0~beta15+cp1')
    assert sync.version_key('8.0.0~beta15+cp1') < sync.version_key('8.0.0~beta16')
    assert sync.version_key('8.0.0~beta15+cp1') < stable
    assert sync.version_key('21.1.1') < sync.version_key('21.1.1+cp1')
    assert sync.version_key('21.1.1+cp1') < sync.version_key('21.1.2')
    assert sync.version_key('21.1.1+cp1~armv8a32') < sync.version_key('21.1.1+cp1')
    assert sync.version_key('1:21.1.1') > sync.version_key('21.1.1')
    assert sync.version_key('21.1.1-1') > sync.version_key('21.1.1')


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


def test_release_tag_version_decodes_controlled_prerelease_encoding():
    assert sync.release_tag_version('v21.1.1+cp1') == '21.1.1+cp1'
    assert sync.release_tag_version('v8.0.0-beta17+cp1') == '8.0.0~beta17+cp1'
    assert sync.release_tag_version('v8.0.0-rc2') == '8.0.0~rc2'
    assert sync.release_tag_version('new') is None


def test_download_release_packages_never_reuses_paths_across_colliding_tags_and_assets(tmp_path):
    first_payload = write_test_zip(tmp_path / 'first.zip', version='2.0').read_bytes()
    second_payload = write_test_zip(tmp_path / 'second.zip', version='1.0').read_bytes()
    first_release = release('v1', '2026-01-02T00:00:00Z', [('b-c.zip', 'https://example.test/first.zip')])
    second_release = release('v1-b', '2026-01-01T00:00:00Z', [('c.zip', 'https://example.test/second.zip')])
    client = FakeClient([], {'https://example.test/first.zip': first_payload,
                             'https://example.test/second.zip': second_payload})
    source = sync.AddonSource('owner/repo')

    first = sync.download_release_packages(client, source, first_release, tmp_path / 'downloads')
    second = sync.download_release_packages(client, source, second_release, tmp_path / 'downloads')

    assert first[0].path != second[0].path
    assert sync.inspect_addon_zip(first[0].path).version == '2.0'
    assert sync.inspect_addon_zip(second[0].path).version == '1.0'


def test_download_latest_addons_uses_highest_version_not_publication_order(tmp_path):
    high = write_test_zip(tmp_path / 'high.zip', version='1.2.0+cp1')
    low = write_test_zip(tmp_path / 'low.zip', version='1.2.0')
    client = FakeClient([
        release('v1.2.0', '2026-01-03T00:00:00Z', [('low.zip', 'https://example.test/low.zip')]),
        release('v1.2.0+cp1', '2026-01-02T00:00:00Z', [('high.zip', 'https://example.test/high.zip')]),
    ], {'https://example.test/high.zip': high.read_bytes(),
        'https://example.test/low.zip': low.read_bytes()})

    packages = sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')

    assert len(packages) == 1
    assert packages[0].metadata.version == '1.2.0+cp1'
    assert client.downloaded == ['https://example.test/high.zip']


def test_download_latest_addons_accepts_zero_abbreviated_legacy_numeric_tags(tmp_path):
    payload = write_test_zip(tmp_path / 'release.zip', version='2.0.0').read_bytes()
    client = FakeClient([
        release('v2', '2026-01-02T00:00:00Z', [('release.zip', 'https://example.test/release.zip')])
    ], {'https://example.test/release.zip': payload})

    packages = sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')

    assert len(packages) == 1
    assert packages[0].metadata.version == '2.0.0'


def test_download_latest_addons_rescans_when_a_controlled_tag_version_mismatches(tmp_path):
    beta = write_test_zip(tmp_path / 'beta.zip', version='8.0.0~beta17')
    stable = write_test_zip(tmp_path / 'stable.zip', version='8.0.1')
    client = FakeClient([
        release('v8.0.0', '2026-01-03T00:00:00Z', [('stable.zip', 'https://example.test/stable.zip')]),
        release('v8.0.0-beta17', '2026-01-02T00:00:00Z', [('beta.zip', 'https://example.test/beta.zip')]),
    ], {'https://example.test/beta.zip': beta.read_bytes(),
        'https://example.test/stable.zip': stable.read_bytes()})

    packages = sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')

    assert len(packages) == 1
    assert packages[0].metadata.version == '8.0.1'
    assert client.downloaded == ['https://example.test/stable.zip', 'https://example.test/beta.zip']


def test_download_latest_addons_scans_past_a_zero_abbreviated_high_tag(tmp_path):
    beta = write_test_zip(tmp_path / 'beta.zip', version='8.0.0~beta17')
    abbreviated = write_test_zip(tmp_path / 'abbreviated.zip', version='8.0')
    client = FakeClient([
        release('v8.0.0', '2026-01-03T00:00:00Z', [('abbreviated.zip', 'https://example.test/abbreviated.zip')]),
        release('v8.0.0-beta17', '2026-01-02T00:00:00Z', [('beta.zip', 'https://example.test/beta.zip')]),
    ], {'https://example.test/beta.zip': beta.read_bytes(),
        'https://example.test/abbreviated.zip': abbreviated.read_bytes()})

    packages = sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')

    assert len(packages) == 1
    assert packages[0].metadata.version == '8.0.0~beta17'


def corrupt_addon_xml_entry(path):
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo('plugin.test/addon.xml')
        start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    contents = bytearray(path.read_bytes())
    contents[start + info.compress_size - 1] ^= 0xff
    path.write_bytes(contents)


def test_download_latest_addons_skips_a_corrupt_historical_zip(tmp_path):
    valid = write_test_zip(tmp_path / 'valid.zip', version='2.0')
    corrupt = write_test_zip(tmp_path / 'corrupt.zip', version='1.0')
    corrupt_addon_xml_entry(corrupt)
    client = FakeClient([
        release('new', '2026-01-02T00:00:00Z', [('new.zip', 'https://example.test/new.zip')]),
        release('old', '2026-01-01T00:00:00Z', [('old.zip', 'https://example.test/old.zip')]),
    ], {'https://example.test/new.zip': valid.read_bytes(),
        'https://example.test/old.zip': corrupt.read_bytes()})

    packages = sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')

    assert len(packages) == 1
    assert packages[0].metadata.version == '2.0'
    assert client.downloaded == ['https://example.test/new.zip', 'https://example.test/old.zip']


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

    packages = sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')

    assert len(packages) == 1
    assert packages[0].metadata.version == '1.2.0'
    assert packages[0].platform is None
    assert packages[0].path.read_bytes() == payloads['https://example.test/new.zip']
    assert client.downloaded == ['https://example.test/new.zip']


def test_download_latest_addons_rejects_ambiguous_zip_assets(tmp_path):
    first = write_test_zip(tmp_path / 'first.zip')
    second = write_test_zip(tmp_path / 'second.zip')
    client = FakeClient([
        release('new', '2026-01-02T00:00:00Z', [
            ('one.zip', 'https://example.test/one.zip'),
            ('two.zip', 'https://example.test/two.zip'),
        ])
    ], {'https://example.test/one.zip': first.read_bytes(),
        'https://example.test/two.zip': second.read_bytes()})

    with pytest.raises(sync.RepositorySyncError, match='ambiguous zip assets'):
        sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')


def test_download_latest_addon_reposes_releases_without_zip_assets(tmp_path):
    client = FakeClient([release('new', '2026-01-02T00:00:00Z')], {})

    with pytest.raises(sync.RepositorySyncError, match='no published releases with zip assets'):
        sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path)


def platform_zip(path, addon_id='inputstream.test', version='21.1.1', platform='linux'):
    return write_test_zip(path,
                          addon_id=addon_id,
                          version=version,
                          xml_text=addon_xml(addon_id, version, platform=platform))


def test_download_latest_addons_accepts_platform_specific_assets_and_aliases(tmp_path):
    linux = platform_zip(tmp_path / 'linux.zip', platform='linux')
    macos = platform_zip(tmp_path / 'macos.zip', platform='osx-x86_64')
    assets = [
        ('inputstream.test-21.1.1-linux-armhf.zip', 'https://example.test/linux.zip'),
        ('inputstream.test-21.1.1-macos.zip', 'https://example.test/macos.zip'),
    ]
    client = FakeClient([release('v21.1.1', '2026-01-02T00:00:00Z', assets)], {
        'https://example.test/linux.zip': linux.read_bytes(),
        'https://example.test/macos.zip': macos.read_bytes(),
    })

    packages = sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')

    assert [package.platform for package in packages] == ['linux-armv7', 'osx-x86_64']
    assert all(package.metadata.version == '21.1.1' for package in packages)
    assert len(client.downloaded) == 2


def test_download_latest_addons_skips_webos_assets_before_platform_selection(tmp_path):
    linux = platform_zip(tmp_path / 'linux.zip', platform='linux')
    webos = platform_zip(tmp_path / 'webos.zip', platform='linux')
    assets = [
        ('inputstream.test-21.1.1-linux-armhf.zip', 'https://example.test/linux.zip'),
        ('inputstream.test-21.1.1-webos-armv7.zip', 'https://example.test/webos.zip'),
    ]
    client = FakeClient([release('v21.1.1', '2026-01-02T00:00:00Z', assets)], {
        'https://example.test/linux.zip': linux.read_bytes(),
        'https://example.test/webos.zip': webos.read_bytes(),
    })

    packages = sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')

    assert [package.platform for package in packages] == ['linux-armv7']
    assert client.downloaded == ['https://example.test/linux.zip']


def test_download_latest_addons_rejects_webos_only_releases_as_unusable(tmp_path):
    webos = platform_zip(tmp_path / 'webos.zip', platform='linux')
    client = FakeClient([
        release('v21.1.1', '2026-01-02T00:00:00Z', [
            ('inputstream.test-21.1.1-webos-armv7.zip', 'https://example.test/webos.zip')
        ])
    ], {'https://example.test/webos.zip': webos.read_bytes()})

    with pytest.raises(sync.RepositorySyncError, match='none could be used'):
        sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')
    assert client.downloaded == []


def test_download_latest_addons_rejects_duplicate_aliased_platforms(tmp_path):
    payload = platform_zip(tmp_path / 'windows.zip', platform='windows').read_bytes()
    assets = [
        ('inputstream.test-21.1.1-windows-x86.zip', 'https://example.test/alias.zip'),
        ('inputstream.test-21.1.1-windows-i686.zip', 'https://example.test/direct.zip'),
    ]
    client = FakeClient([release('v21.1.1', '2026-01-02T00:00:00Z', assets)], {
        'https://example.test/alias.zip': payload,
        'https://example.test/direct.zip': payload,
    })

    with pytest.raises(sync.RepositorySyncError, match='duplicate platform'):
        sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')


def test_download_latest_addons_rejects_unknown_platform_suffix(tmp_path):
    payload = platform_zip(tmp_path / 'linux.zip').read_bytes()
    client = FakeClient([
        release('v21.1.1', '2026-01-02T00:00:00Z', [
            ('inputstream.test-21.1.1-notaplatform.zip', 'https://example.test/linux.zip')
        ])
    ], {'https://example.test/linux.zip': payload})

    with pytest.raises(sync.RepositorySyncError, match='unknown Kodi platform suffix'):
        sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')


def test_select_asset_platform_rejects_specific_platform_conflicts(tmp_path):
    payload = platform_zip(tmp_path / 'linux.zip', platform='linux-aarch64').read_bytes()
    client = FakeClient([
        release('v21.1.1', '2026-01-02T00:00:00Z', [
            ('inputstream.test-21.1.1-linux-x86_64.zip', 'https://example.test/linux.zip')
        ])
    ], {'https://example.test/linux.zip': payload})

    with pytest.raises(sync.RepositorySyncError, match='conflicts with addon.xml platform'):
        sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')


def test_download_latest_addons_rejects_mismatched_platform_metadata(tmp_path):
    first = platform_zip(tmp_path / 'first.zip', version='21.1.1')
    second = platform_zip(tmp_path / 'second.zip', version='21.1.2', platform='windows')
    assets = [
        ('inputstream.test-21.1.1-linux-x86_64.zip', 'https://example.test/first.zip'),
        ('inputstream.test-21.1.2-windows-x86_64.zip', 'https://example.test/second.zip'),
    ]
    client = FakeClient([release('v21.1.2', '2026-01-02T00:00:00Z', assets)], {
        'https://example.test/first.zip': first.read_bytes(),
        'https://example.test/second.zip': second.read_bytes(),
    })

    with pytest.raises(sync.RepositorySyncError, match='mismatched metadata'):
        sync.download_latest_addons(client, sync.AddonSource('owner/repo'), tmp_path / 'downloads')


def test_create_linux_armv8_fallback_rewrites_version_and_preserves_contents(tmp_path):
    xml_text = addon_xml('inputstream.test', '21.1.1', platform='linux')
    source = write_test_zip(
        tmp_path / 'inputstream.test-21.1.1-linux-armhf.zip',
        addon_id='inputstream.test',
        xml_text=xml_text,
        extra_entries={'inputstream.test/inputstream.test.so.21.1.1': b'elf-binary'},
    )
    package = sync.DownloadedPackage(path=source,
                                     metadata=sync.inspect_addon_zip(source),
                                     platform='linux-armv7')

    fallback = sync.create_linux_armv8_fallback(package)

    assert fallback is not None
    assert fallback.platform == 'linux'
    assert fallback.metadata.version == '21.1.1~armv8a32'
    assert fallback.metadata.canonical_filename == 'inputstream.test-21.1.1~armv8a32.zip'
    with zipfile.ZipFile(fallback.path) as archive:
        assert archive.read('inputstream.test/inputstream.test.so.21.1.1') == b'elf-binary'
        assert b'version="21.1.1~armv8a32"' in archive.read('inputstream.test/addon.xml')
    assert sync.version_key(fallback.metadata.version) < sync.version_key(package.metadata.version)


def test_create_linux_armv8_fallback_is_limited_to_generic_linux_armv7_packages(tmp_path):
    exact = platform_zip(tmp_path / 'exact.zip', platform='linux-armv7')
    exact_package = sync.DownloadedPackage(path=exact,
                                           metadata=sync.inspect_addon_zip(exact),
                                           platform='linux-armv7')
    aarch64 = platform_zip(tmp_path / 'aarch64.zip', platform='linux')
    aarch64_package = sync.DownloadedPackage(path=aarch64,
                                             metadata=sync.inspect_addon_zip(aarch64),
                                             platform='linux-aarch64')

    assert sync.create_linux_armv8_fallback(exact_package) is None
    assert sync.create_linux_armv8_fallback(aarch64_package) is None


def test_copy_immutable_package_uses_canonical_tilde_filename(tmp_path):
    source = write_test_zip(tmp_path / 'plugin.test-1.0.0.zip', version='1.0~beta1')
    metadata = sync.inspect_addon_zip(source)

    message = sync.copy_immutable_package(source, metadata, tmp_path / 'zips')

    target = tmp_path / 'zips' / 'plugin.test' / 'plugin.test-1.0~beta1.zip'
    assert message == 'added plugin.test 1.0~beta1'
    assert target.read_bytes() == source.read_bytes()
    assert (sync.copy_immutable_package(source, metadata, tmp_path / 'zips') ==
            'plugin.test 1.0~beta1 is already present')


def test_copy_immutable_package_uses_platform_directory(tmp_path):
    source = platform_zip(tmp_path / 'inputstream.test-21.1.1.zip')
    metadata = sync.inspect_addon_zip(source)

    message = sync.copy_immutable_package(source, metadata, tmp_path / 'zips', platform='linux-x86_64')

    target = tmp_path / 'zips' / 'inputstream.test+linux-x86_64' / 'inputstream.test-21.1.1.zip'
    assert message == 'added inputstream.test 21.1.1 (linux-x86_64)'
    assert target.read_bytes() == source.read_bytes()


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

    assert len(packages) == 1
    assert packages[0].metadata.version == '8.0.0'
    assert packages[0].platform is None
    assert packages[0].path == 'plugin.test/plugin.test-8.0.0.zip'
    assert packages[0].size == stable.stat().st_size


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


def test_scan_packages_rejects_unknown_platform_and_mixed_layouts(tmp_path):
    unknown = tmp_path / 'unknown' / 'zips' / 'plugin.test+notaplatform' / 'plugin.test-1.0.0.zip'
    unknown.parent.mkdir(parents=True)
    write_test_zip(unknown)
    with pytest.raises(sync.RepositorySyncError, match='unknown Kodi platform tag'):
        sync.scan_packages(tmp_path / 'unknown' / 'zips')

    mixed_zips = tmp_path / 'mixed' / 'zips'
    plain = mixed_zips / 'plugin.test' / 'plugin.test-1.0.0.zip'
    platformed = mixed_zips / 'plugin.test+linux-x86_64' / 'plugin.test-1.0.0.zip'
    plain.parent.mkdir(parents=True)
    platformed.parent.mkdir(parents=True)
    write_test_zip(plain)
    write_test_zip(platformed)
    with pytest.raises(sync.RepositorySyncError, match='mixes platform-specific and unplatformed'):
        sync.scan_packages(mixed_zips)


def test_scan_and_generate_index_supports_platform_specific_entries(tmp_path):
    zips = tmp_path / 'zips'
    for platform_dir, original_platform in [
        ('inputstream.test+linux-x86_64', 'linux'),
        ('inputstream.test+windows-i686', 'windows'),
    ]:
        zip_path = zips / platform_dir / 'inputstream.test-21.1.1.zip'
        zip_path.parent.mkdir(parents=True)
        platform_zip(zip_path, platform=original_platform)

    packages = sync.scan_packages(zips)

    assert [package.platform for package in packages] == ['linux-x86_64', 'windows-i686']
    assert [package.path for package in packages] == [
        'inputstream.test+linux-x86_64/inputstream.test-21.1.1.zip',
        'inputstream.test+windows-i686/inputstream.test-21.1.1.zip',
    ]

    sync.generate_index(zips, tmp_path)
    root = ET.parse(tmp_path / 'addons.xml').getroot()
    entries = root.findall("addon[@id='inputstream.test']")
    assert len(entries) == 2
    indexed = {}
    for entry in entries:
        metadata = entry.find("extension[@point='xbmc.addon.metadata']")
        indexed[metadata.findtext('platform')] = (metadata.findtext('path'), metadata.findtext('size'))
    assert indexed == {
        'linux-x86_64': (
            'inputstream.test+linux-x86_64/inputstream.test-21.1.1.zip',
            str((zips / 'inputstream.test+linux-x86_64' / 'inputstream.test-21.1.1.zip').stat().st_size),
        ),
        'windows-i686': (
            'inputstream.test+windows-i686/inputstream.test-21.1.1.zip',
            str((zips / 'inputstream.test+windows-i686' / 'inputstream.test-21.1.1.zip').stat().st_size),
        ),
    }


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
        release('v2.0.0', '2026-01-02T00:00:00Z', [('external.zip', 'https://example.test/external.zip')])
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
