#!/usr/bin/env python3
"""Synchronize released Kodi add-on zips into this repository.

The filesystem is the repository state: versioned zips live under zips/<addon-id>/ or, for
platform-specific binary add-ons, zips/<addon-id>+<platform>/. addons.xml and addons.xml.md5 are
generated from the newest zip for each add-on platform. Release assets are immutable once copied;
publishing the same add-on version with different bytes is rejected.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from functools import total_ordering
from pathlib import Path, PurePosixPath
from typing import Protocol, final

FIXED_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
REGISTRY_VERSION = 1

# Tags accepted by Kodi 20/21's platform filter, plus release filename spellings used by common
# multi-platform builders. Directory names follow the official repository's <addon>+<platform> form.
KODI_PLATFORM_TAGS = frozenset({
    'all',
    'android', 'android-armv7', 'android-aarch64', 'android-i686', 'android-x86_64',
    'freebsd',
    'linux', 'linux-armv7', 'linux-armv8', 'linux-aarch64', 'linux-i686', 'linux-x86_64',
    'windx', 'windows', 'windows-i686', 'windows-x86_64', 'windows-arm64', 'windowsstore',
    'darwin_embedded', 'ios', 'ios-aarch64', 'tvos', 'tvos-aarch64',
    'wasm',
    'osx', 'osx64', 'osx-x86_64', 'osxarm64', 'osx-arm64',
})
ARMV8A32_FALLBACK_SUFFIX = '~armv8a32'
VALID_ADDON_VERSION_CHARACTERS = frozenset(
    'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.+_@~'
)

ASSET_PLATFORM_ALIASES = {
    'android-arm64-v8a': 'android-aarch64',
    'android-armeabi-v7a': 'android-armv7',
    'android-x86': 'android-i686',
    'linux-armhf': 'linux-armv7',
    'macos': 'osx',
    'windows-x86': 'windows-i686',
    'windows-x64': 'windows-x86_64',
}


class RepositorySyncError(RuntimeError):
    """An expected synchronization failure that is safe to show in CI logs."""


@final
@dataclass(frozen=True, slots=True)
class AddonMetadata:
    addon_id: str
    version: str
    addon_xml: str

    @property
    def canonical_filename(self) -> str:
        return f'{self.addon_id}-{self.version}.zip'


@final
@dataclass(frozen=True, slots=True)
class ReleaseAsset:
    name: str
    download_url: str


@final
@dataclass(frozen=True, slots=True)
class Release:
    tag: str
    published_at: str
    draft: bool
    assets: tuple[ReleaseAsset, ...]


@final
@dataclass(frozen=True, slots=True)
class AddonSource:
    repo: str


@final
@dataclass(frozen=True, slots=True)
class DownloadedPackage:
    path: Path
    metadata: AddonMetadata
    platform: str | None


@final
@dataclass(frozen=True, slots=True)
class RepositoryPackage:
    metadata: AddonMetadata
    platform: str | None
    path: str
    size: int


class ReleaseClient(Protocol):
    def releases(self, repo: str) -> Sequence[Release]:
        """Return published release metadata for a repository."""

    def download(self, url: str, destination: Path) -> None:
        """Download a release asset to a local path."""


@final
class GitHubReleaseClient:
    def __init__(self, token: str | None = None) -> None:
        self._token = token

    def _read_url(self, url: str, authenticate: bool = True) -> bytes:
        headers = {
            'Accept': 'application/vnd.github+json',
            'User-Agent': 'repository-colonelpanic42-sync',
            'X-GitHub-Api-Version': '2022-11-28',
        }
        if authenticate and self._token:
            headers['Authorization'] = f'Bearer {self._token}'
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise RepositorySyncError(f'GitHub request failed with HTTP {exc.code}: {url}') from exc
        except urllib.error.URLError as exc:
            raise RepositorySyncError(f'GitHub request failed: {exc.reason}') from exc

    def releases(self, repo: str) -> tuple[Release, ...]:
        payload = self._read_url(f'https://api.github.com/repos/{repo}/releases?per_page=100')
        try:
            items = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise RepositorySyncError(f'GitHub returned invalid release JSON for {repo}') from exc
        if not isinstance(items, list):
            raise RepositorySyncError(f'GitHub returned an unexpected release response for {repo}')

        releases = []
        for item in items:
            if not isinstance(item, dict):
                raise RepositorySyncError(f'GitHub returned a malformed release entry for {repo}')
            assets = []
            for asset in item.get('assets') or []:
                if not isinstance(asset, dict):
                    raise RepositorySyncError(f'GitHub returned a malformed asset entry for {repo}')
                name = asset.get('name')
                url = asset.get('browser_download_url')
                if not isinstance(name, str) or not isinstance(url, str):
                    raise RepositorySyncError(f'GitHub returned an incomplete asset entry for {repo}')
                assets.append(ReleaseAsset(name=name, download_url=url))
            tag = item.get('tag_name')
            published_at = item.get('published_at') or ''
            if not isinstance(tag, str) or not isinstance(published_at, str):
                raise RepositorySyncError(f'GitHub returned an incomplete release entry for {repo}')
            releases.append(Release(tag=tag,
                                    published_at=published_at,
                                    draft=bool(item.get('draft')),
                                    assets=tuple(assets)))
        return tuple(releases)

    def download(self, url: str, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(destination.suffix + '.partial')
        try:
            temporary.write_bytes(self._read_url(url, authenticate=False))
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)


def _is_version_digit(character: str) -> bool:
    return character.isascii() and character.isdigit()


def _compare_version_component(left: str, right: str) -> int:
    # Kodi uses Debian-style version ordering, where '~' sorts before every other character.
    left_index = 0
    right_index = 0
    while left_index < len(left) and right_index < len(right):
        while (left_index < len(left) and right_index < len(right)
               and not _is_version_digit(left[left_index])
               and not _is_version_digit(right[right_index])):
            left_char = left[left_index]
            right_char = right[right_index]
            if left_char != right_char:
                if left_char == '~':
                    return -1
                if right_char == '~':
                    return 1
                return -1 if left_char < right_char else 1
            left_index += 1
            right_index += 1

        if (left_index < len(left) and right_index < len(right)
                and (not _is_version_digit(left[left_index])
                     or not _is_version_digit(right[right_index]))):
            if left[left_index] == '~':
                return -1
            if right[right_index] == '~':
                return 1
            return -1 if _is_version_digit(left[left_index]) else 1

        left_start = left_index
        right_start = right_index
        while left_index < len(left) and _is_version_digit(left[left_index]):
            left_index += 1
        while right_index < len(right) and _is_version_digit(right[right_index]):
            right_index += 1
        left_number = int(left[left_start:left_index] or '0')
        right_number = int(right[right_start:right_index] or '0')
        if left_number != right_number:
            return -1 if left_number < right_number else 1

    left_remaining = left[left_index:]
    right_remaining = right[right_index:]
    if not left_remaining and not right_remaining:
        return 0
    if left_remaining:
        return -1 if left_remaining.startswith('~') else 1
    return 1 if right_remaining.startswith('~') else -1


@total_ordering
@final
@dataclass(frozen=True, slots=True, eq=False)
class KodiVersion:
    epoch: int
    upstream: str
    revision: str

    def _compare(self, other: KodiVersion) -> int:
        if self.epoch != other.epoch:
            return -1 if self.epoch < other.epoch else 1
        result = _compare_version_component(self.upstream, other.upstream)
        if result:
            return result
        return _compare_version_component(self.revision, other.revision)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, KodiVersion):
            return NotImplemented
        return self._compare(other) == 0

    def __lt__(self, other: KodiVersion) -> bool:
        if not isinstance(other, KodiVersion):
            return NotImplemented
        return self._compare(other) < 0


def version_key(version: str) -> KodiVersion:
    lowered = version.lower()
    epoch = 0
    upstream = lowered
    if ':' in upstream:
        epoch_text, upstream = upstream.split(':', 1)
        if not epoch_text.isdigit():
            raise RepositorySyncError(f'add-on version is not comparable: {version}')
        epoch = int(epoch_text)

    revision = ''
    if '-' in upstream:
        upstream, revision = upstream.split('-', 1)
    if (not upstream
            or any(character not in VALID_ADDON_VERSION_CHARACTERS for character in upstream)
            or any(character not in VALID_ADDON_VERSION_CHARACTERS for character in revision)):
        raise RepositorySyncError(f'add-on version is not comparable: {version}')
    return KodiVersion(epoch=epoch, upstream=upstream, revision=revision)


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    return (info.external_attr >> 16) & 0o170000 == 0o120000


def inspect_addon_zip(zip_path: Path) -> AddonMetadata:
    if not zipfile.is_zipfile(zip_path):
        raise RepositorySyncError(f'not a valid zip file: {zip_path}')

    with zipfile.ZipFile(zip_path) as archive:
        entries = archive.infolist()
        files = [info for info in entries if not info.is_dir()]
        if not files:
            raise RepositorySyncError(f'zip contains no files: {zip_path}')

        names = [info.filename for info in entries]
        if len(names) != len(set(names)):
            raise RepositorySyncError(f'zip contains duplicate entries: {zip_path}')

        roots = set()
        for info in entries:
            path = PurePosixPath(info.filename)
            if path.is_absolute() or '..' in path.parts or not path.parts:
                raise RepositorySyncError(f'zip contains an unsafe path {info.filename!r}: {zip_path}')
            if _is_zip_symlink(info):
                raise RepositorySyncError(f'zip contains a symlink {info.filename!r}: {zip_path}')
            roots.add(path.parts[0])

        if len(roots) != 1:
            raise RepositorySyncError(f'zip must contain exactly one top-level add-on directory: {zip_path}')
        root_name = next(iter(roots))
        addon_xml_name = f'{root_name}/addon.xml'
        try:
            raw_xml = archive.read(addon_xml_name)
        except KeyError as exc:
            raise RepositorySyncError(f'zip is missing {addon_xml_name}: {zip_path}') from exc
        except zipfile.BadZipFile as exc:
            raise RepositorySyncError(f'addon.xml is corrupt in {zip_path}: {exc}') from exc

    try:
        addon_xml = raw_xml.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise RepositorySyncError(f'addon.xml is not UTF-8 in {zip_path}') from exc
    try:
        root = ET.fromstring(addon_xml)
    except ET.ParseError as exc:
        raise RepositorySyncError(f'addon.xml is malformed in {zip_path}: {exc}') from exc

    addon_id = root.get('id') or ''
    version = root.get('version') or ''
    if not addon_id or not version:
        raise RepositorySyncError(f'addon.xml is missing an id or version in {zip_path}')
    if addon_id != root_name:
        raise RepositorySyncError(
            f'zip top-level directory {root_name!r} does not match add-on id {addon_id!r}: {zip_path}'
        )
    version_key(version)
    metadata_extension(root)
    return AddonMetadata(addon_id=addon_id, version=version, addon_xml=addon_xml)


def load_registry(config_path: Path) -> tuple[AddonSource, ...]:
    try:
        payload = json.loads(config_path.read_text(encoding='utf-8'))
    except FileNotFoundError as exc:
        raise RepositorySyncError(f'registry does not exist: {config_path}') from exc
    except json.JSONDecodeError as exc:
        raise RepositorySyncError(f'registry is not valid JSON: {config_path}: {exc}') from exc

    if payload.get('version') != REGISTRY_VERSION:
        raise RepositorySyncError(f'registry version must be {REGISTRY_VERSION}')
    entries = payload.get('addons')
    if not isinstance(entries, list):
        raise RepositorySyncError('registry must contain an addons list')

    sources = []
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {'repo'}:
            raise RepositorySyncError('registry add-on entries must contain only a repo field')
        repo = entry['repo']
        parts = repo.split('/') if isinstance(repo, str) else []
        if len(parts) != 2 or not all(parts):
            raise RepositorySyncError(f'registry repo must use owner/name form: {repo!r}')
        if repo in seen:
            raise RepositorySyncError(f'registry contains a duplicate repo: {repo}')
        seen.add(repo)
        sources.append(AddonSource(repo=repo))
    return tuple(sources)


def _release_sort_key(release: Release) -> str:
    return release.published_at


def _release_zip_assets(release: Release, announce_skips: bool = False) -> tuple[ReleaseAsset, ...]:
    usable = []
    unsupported_webos = []
    for asset in release.assets:
        name = asset.name.lower()
        if not name.endswith('.zip') or name.endswith('-debug.zip'):
            continue
        # webOS uses Kodi's TARGET_LINUX platform tags, so repository clients cannot distinguish it
        # from ordinary linux-armv7. Publishing these artifacts as linux-armv7 would send
        # webOS-specific binaries to ordinary Linux clients.
        if re.search(r'-webos(?:-[^/]+)?\.zip$', name):
            unsupported_webos.append(asset.name)
            continue
        usable.append(asset)
    if unsupported_webos and announce_skips:
        print(f'{release.tag}: skipping webOS assets that Kodi cannot select distinctly: '
              f"{', '.join(sorted(unsupported_webos))}")
    return tuple(usable)


def metadata_platforms(metadata: AddonMetadata) -> tuple[str, ...]:
    root = ET.fromstring(metadata.addon_xml)
    platform_element = metadata_extension(root).find('platform')
    if platform_element is None or not platform_element.text:
        return ()
    return tuple(part for part in platform_element.text.split() if part)


def platform_family(platform: str) -> str:
    for family in ('android', 'linux', 'windows', 'osx'):
        if platform == family or platform.startswith(f'{family}-'):
            return family
    if platform in {'osx64', 'osxarm64'}:
        return 'osx'
    return platform


def select_asset_platform(asset_name: str, inferred: str, metadata: AddonMetadata) -> str:
    declared_platforms = metadata_platforms(metadata)
    if not declared_platforms or inferred in declared_platforms:
        return inferred
    if len(declared_platforms) != 1:
        declared = ', '.join(declared_platforms)
        raise RepositorySyncError(
            f'release asset {asset_name} platform {inferred} is absent from addon.xml platforms {declared}'
        )

    declared = declared_platforms[0]
    inferred_family = platform_family(inferred)
    declared_family = platform_family(declared)
    if declared_family != inferred_family:
        raise RepositorySyncError(
            f'release asset {asset_name} platform {inferred} conflicts with addon.xml platform {declared}'
        )
    if declared == declared_family:
        # Kodi's Linux build templates often use the broad family tag in the zip even though the
        # artifact filename identifies the architecture. The repository entry can safely narrow it.
        return inferred
    if inferred == inferred_family:
        # Some aggregate names such as "macos" identify only the family. Prefer the more precise
        # platform already validated by the add-on build rather than claiming every architecture.
        return declared
    raise RepositorySyncError(
        f'release asset {asset_name} platform {inferred} conflicts with addon.xml platform {declared}'
    )


def _linux_armv8_fallback_metadata(metadata: AddonMetadata) -> AddonMetadata:
    root = ET.fromstring(metadata.addon_xml)
    version = f'{metadata.version}{ARMV8A32_FALLBACK_SUFFIX}'
    root.set('version', version)
    addon_xml = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding='unicode') + '\n'
    return AddonMetadata(addon_id=metadata.addon_id, version=version, addon_xml=addon_xml)


def create_linux_armv8_fallback(package: DownloadedPackage) -> DownloadedPackage | None:
    # A 32-bit ARMv8 Linux userland is backward-compatible with ARMv7 binaries, but Kodi 20/21
    # does not assign it an architecture-specific platform tag. It therefore only matches "linux".
    # The derived lower version makes exact architecture entries win wherever Kodi supports them.
    if package.platform != 'linux-armv7' or 'linux' not in metadata_platforms(package.metadata):
        return None

    metadata = _linux_armv8_fallback_metadata(package.metadata)
    target = package.path.with_name(f'{package.path.stem}-armv8a32{package.path.suffix}')
    addon_xml_name = f'{metadata.addon_id}/addon.xml'
    with zipfile.ZipFile(package.path) as source_archive, zipfile.ZipFile(target, 'w') as target_archive:
        for source_info in source_archive.infolist():
            contents = source_archive.read(source_info)
            if source_info.filename == addon_xml_name:
                contents = metadata.addon_xml.encode('utf-8')
            target_info = copy.copy(source_info)
            target_archive.writestr(target_info, contents)

    return DownloadedPackage(path=target, metadata=inspect_addon_zip(target), platform='linux')


def add_linux_armv8_fallbacks(packages: tuple[DownloadedPackage, ...]) -> tuple[DownloadedPackage, ...]:
    result = []
    for package in packages:
        result.append(package)
        fallback = create_linux_armv8_fallback(package)
        if fallback is not None:
            result.append(fallback)
    return tuple(result)


def _asset_platform(asset_name: str, metadata: AddonMetadata) -> str | None:
    canonical = metadata.canonical_filename
    if asset_name == canonical:
        return None

    canonical_stem = canonical[:-len('.zip')]
    prefix = f'{canonical_stem}-'
    if not asset_name.startswith(prefix):
        # Some release workflows normalize characters such as '~' in the published filename. The
        # canonical repository filename is derived from addon.xml, so an unrecognized single-asset
        # name is still valid; multi-asset releases are rejected later unless platforms are distinct.
        return None
    asset_suffix = asset_name[len(prefix):-len('.zip')]
    platform = ASSET_PLATFORM_ALIASES.get(asset_suffix, asset_suffix)
    if platform not in KODI_PLATFORM_TAGS:
        raise RepositorySyncError(
            f'release asset {asset_name} has unknown Kodi platform suffix {asset_suffix!r}'
        )
    return select_asset_platform(asset_name, platform, metadata)


def release_tag_version(tag: str) -> str | None:
    """Decode the add-on version from a release tag using the controlled fork convention.

    Git refs cannot contain '~', so the add-on repositories encode prerelease separators such as
    '~beta17' as '-beta17' in tags. The archive's addon.xml remains authoritative; this tag value is
    only a selection hint and is verified after download.
    """
    if not tag.startswith('v') or len(tag) == 1:
        return None
    version = re.sub(r'-(alpha|beta|rc)(?=\d)', r'~\1', tag[1:])
    try:
        version_key(version)
    except RepositorySyncError:
        return None
    return version


def decoded_release_candidates(releases: Sequence[Release]) -> list[tuple[Release, str | None]]:
    """Non-draft releases with zip assets, paired with their controlled tag version when decodable."""
    with_zips = [release for release in releases
                 if not release.draft and _release_zip_assets(release)]
    if not with_zips:
        if any(not release.draft and release.assets for release in releases):
            raise RepositorySyncError('release zip assets exist, but none could be used')
        raise RepositorySyncError('no published releases with zip assets')
    return [(release, release_tag_version(release.tag)) for release in with_zips]


def download_release_packages(client: ReleaseClient,
                              source: AddonSource,
                              release: Release,
                              download_dir: Path) -> tuple[DownloadedPackage, ...]:
    downloaded = []
    download_dir.mkdir(parents=True, exist_ok=True)
    release_dir = Path(tempfile.mkdtemp(prefix='release-', dir=download_dir))
    for index, asset in enumerate(_release_zip_assets(release, announce_skips=True)):
        destination = release_dir / f'asset-{index}.zip'
        client.download(asset.download_url, destination)
        metadata = inspect_addon_zip(destination)
        downloaded.append(DownloadedPackage(path=destination,
                                            metadata=metadata,
                                            platform=_asset_platform(asset.name, metadata)))

    first = downloaded[0].metadata
    mismatched = [package.metadata.canonical_filename for package in downloaded
                  if (package.metadata.addon_id, package.metadata.version) !=
                  (first.addon_id, first.version)]
    if mismatched:
        names = ', '.join(sorted(mismatched))
        raise RepositorySyncError(
            f'{source.repo} release {release.tag} platform zips have mismatched metadata: {names}'
        )

    platforms = [package.platform for package in downloaded]
    if len(downloaded) > 1 and None in platforms:
        raise RepositorySyncError(
            f'{source.repo} release {release.tag} has ambiguous zip assets without platform suffixes'
        )
    if len(platforms) != len(set(platforms)):
        raise RepositorySyncError(f'{source.repo} release {release.tag} has duplicate platform zips')
    return tuple(sorted(downloaded, key=lambda package: (package.platform or '', package.path.name)))


DownloadedRelease = tuple[Release, tuple[DownloadedPackage, ...]]


def newer_downloaded_release(current: DownloadedRelease, candidate: DownloadedRelease) -> DownloadedRelease:
    current_release, current_packages = current
    candidate_release, candidate_packages = candidate
    current_key = (version_key(current_packages[0].metadata.version), current_release.published_at)
    candidate_key = (version_key(candidate_packages[0].metadata.version), candidate_release.published_at)
    return candidate if candidate_key > current_key else current


def scan_release_versions(client: ReleaseClient,
                          source: AddonSource,
                          decoded: Sequence[tuple[Release, str | None]],
                          download_dir: Path,
                          already_downloaded: DownloadedRelease) -> tuple[DownloadedPackage, ...]:
    """Scan release archives when tag hints cannot be trusted as exact versions."""
    best = already_downloaded
    for release, _ in sorted(decoded, key=lambda item: item[0].published_at, reverse=True):
        if release.tag == already_downloaded[0].tag:
            continue
        try:
            candidate = (release, download_release_packages(client, source, release, download_dir))
        except RepositorySyncError as exc:
            print(f'skipping {source.repo} release {release.tag}: {exc}')
            continue
        best = newer_downloaded_release(best, candidate)
    return best[1]


def download_latest_addons(client: ReleaseClient,
                           source: AddonSource,
                           download_dir: Path) -> tuple[DownloadedPackage, ...]:
    try:
        decoded = decoded_release_candidates(list(client.releases(source.repo)))
    except RepositorySyncError as exc:
        raise RepositorySyncError(f'{source.repo} has {exc}') from exc

    if all(version is not None for _, version in decoded):
        release, expected_version = max(
            decoded, key=lambda item: (version_key(item[1] or ''), item[0].published_at))
        packages = download_release_packages(client, source, release, download_dir)
        actual_version = packages[0].metadata.version
        if actual_version == expected_version:
            return packages
        print(f'{source.repo} release {release.tag} contains version {actual_version} instead of tag version '
              f'{expected_version}; scanning release archives')
        return scan_release_versions(client, source, decoded, download_dir, (release, packages))

    ordered = sorted(decoded, key=lambda item: item[0].published_at, reverse=True)
    best = None
    first_error = None
    for release, _ in ordered:
        try:
            candidate = (release, download_release_packages(client, source, release, download_dir))
        except RepositorySyncError as exc:
            if first_error is None:
                first_error = exc
            print(f'skipping {source.repo} release {release.tag}: {exc}')
            continue
        best = candidate if best is None else newer_downloaded_release(best, candidate)
    if best is not None:
        return best[1]
    if first_error is not None:
        raise first_error
    raise RepositorySyncError(f'{source.repo} has no usable release zip assets')

def package_dir_name(addon_id: str, platform: str | None) -> str:
    return addon_id if platform is None else f'{addon_id}+{platform}'


def copy_immutable_package(source: Path,
                           metadata: AddonMetadata,
                           zips_root: Path,
                           platform: str | None = None) -> str:
    target_dir = zips_root / package_dir_name(metadata.addon_id, platform)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / metadata.canonical_filename
    label = f'{metadata.addon_id} {metadata.version}'
    if platform is not None:
        label += f' ({platform})'
    source_bytes = source.read_bytes()
    if target.exists():
        if target.read_bytes() == source_bytes:
            return f'{label} is already present'
        raise RepositorySyncError(
            f'{target} already exists with different bytes; bump the add-on version instead of replacing it'
        )
    target.write_bytes(source_bytes)
    return f'added {label}'


def _package_files(source_dir: Path) -> Sequence[Path]:
    files = []
    for path in source_dir.rglob('*'):
        if not path.is_file():
            continue
        relative = path.relative_to(source_dir)
        if any(part.startswith('.') or part in {'__pycache__'} for part in relative.parts):
            continue
        files.append(path)
    return tuple(sorted(files, key=lambda item: item.relative_to(source_dir).as_posix()))


def write_addon_zip(source_dir: Path, target: Path) -> AddonMetadata:
    addon_xml_path = source_dir / 'addon.xml'
    try:
        addon_xml = addon_xml_path.read_text(encoding='utf-8-sig')
    except FileNotFoundError as exc:
        raise RepositorySyncError(f'repository add-on is missing addon.xml: {source_dir}') from exc
    try:
        root = ET.fromstring(addon_xml)
    except ET.ParseError as exc:
        raise RepositorySyncError(f'repository addon.xml is malformed: {exc}') from exc
    addon_id = root.get('id') or ''
    version = root.get('version') or ''
    if not addon_id or not version:
        raise RepositorySyncError('repository addon.xml is missing an id or version')
    metadata_extension(root)
    metadata = AddonMetadata(addon_id=addon_id, version=version, addon_xml=addon_xml)
    version_key(version)

    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + '.partial')
    try:
        with zipfile.ZipFile(temporary, 'w') as archive:
            for path in _package_files(source_dir):
                relative = path.relative_to(source_dir).as_posix()
                info = zipfile.ZipInfo(f'{addon_id}/{relative}', FIXED_ZIP_TIMESTAMP)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                archive.writestr(info, path.read_bytes())
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return metadata


def build_repository_package(source_dir: Path, zips_root: Path) -> str:
    probe = source_dir / 'addon.xml'
    if not probe.exists():
        raise RepositorySyncError(f'repository add-on is missing addon.xml: {source_dir}')
    root = ET.fromstring(probe.read_text(encoding='utf-8-sig'))
    addon_id = root.get('id') or ''
    version = root.get('version') or ''
    if not addon_id or not version:
        raise RepositorySyncError('repository addon.xml is missing an id or version')
    target = zips_root / addon_id / f'{addon_id}-{version}.zip'
    if target.exists():
        before = target.read_bytes()
        temporary_dir = Path(tempfile.mkdtemp(dir=target.parent))
        try:
            rebuilt = temporary_dir / target.name
            write_addon_zip(source_dir, rebuilt)
            if rebuilt.read_bytes() == before:
                return f'{addon_id} {version} is already present'
        finally:
            shutil.rmtree(temporary_dir, ignore_errors=True)
        raise RepositorySyncError(
            f'{target} would change without a version bump; bump the repository add-on version'
        )
    metadata = write_addon_zip(source_dir, target)
    return f'built {metadata.addon_id} {metadata.version}'


def split_package_dir(addon_dir: Path) -> tuple[str, str | None]:
    parts = addon_dir.name.rsplit('+', 1)
    if len(parts) == 1:
        return addon_dir.name, None
    addon_id, platform = parts
    if platform not in KODI_PLATFORM_TAGS:
        raise RepositorySyncError(f'{addon_dir} uses unknown Kodi platform tag {platform!r}')
    return addon_id, platform


def scan_packages(zips_root: Path) -> tuple[RepositoryPackage, ...]:
    packages = []
    if zips_root.exists():
        for addon_dir in sorted(path for path in zips_root.iterdir() if path.is_dir()):
            addon_id, platform = split_package_dir(addon_dir)
            versions = []
            for zip_path in sorted(addon_dir.glob('*.zip')):
                metadata = inspect_addon_zip(zip_path)
                if metadata.addon_id != addon_id:
                    raise RepositorySyncError(f'{zip_path} is stored under the wrong add-on directory')
                if zip_path.name != metadata.canonical_filename:
                    raise RepositorySyncError(
                        f'{zip_path.name} does not match canonical name {metadata.canonical_filename}'
                    )
                versions.append((metadata, zip_path))
            if not versions:
                raise RepositorySyncError(f'add-on zip directory is empty: {addon_dir}')
            latest, zip_path = max(versions, key=lambda item: version_key(item[0].version))
            packages.append(RepositoryPackage(metadata=latest,
                                              platform=platform,
                                              path=zip_path.relative_to(zips_root).as_posix(),
                                              size=zip_path.stat().st_size))

    by_addon: dict[str, list[RepositoryPackage]] = {}
    for package in packages:
        by_addon.setdefault(package.metadata.addon_id, []).append(package)
    for addon_id, entries in by_addon.items():
        if len(entries) > 1 and any(package.platform is None for package in entries):
            raise RepositorySyncError(f'{addon_id} mixes platform-specific and unplatformed zips')
    return tuple(sorted(packages,
                        key=lambda package: (package.metadata.addon_id, package.platform or '')))


def metadata_extension(root: ET.Element) -> ET.Element:
    for point in ('kodi.addon.metadata', 'xbmc.addon.metadata'):
        element = root.find(f"extension[@point='{point}']")
        if element is not None:
            return element
    raise RepositorySyncError(f"add-on {root.get('id', '<unknown>')} has no metadata extension")


def index_entry_xml(package: RepositoryPackage) -> str:
    root = ET.fromstring(package.metadata.addon_xml)
    metadata_element = metadata_extension(root)
    for element in list(metadata_element):
        if element.tag in {'size', 'path'}:
            metadata_element.remove(element)

    if package.platform is not None:
        platform_element = metadata_element.find('platform')
        if platform_element is None:
            platform_element = ET.Element('platform')
            metadata_element.insert(0, platform_element)
        platform_element.text = package.platform

    size_element = ET.SubElement(metadata_element, 'size')
    size_element.text = str(package.size)
    path_element = ET.SubElement(metadata_element, 'path')
    path_element.text = package.path
    return ET.tostring(root, encoding='unicode')


def generate_index(zips_root: Path, output_root: Path) -> tuple[bool, bool]:
    packages = scan_packages(zips_root)
    addons_xml = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<addons>\n'
    addons_xml += '\n\n'.join(index_entry_xml(package) for package in packages)
    addons_xml += '\n</addons>\n'
    xml_bytes = addons_xml.encode('utf-8')
    digest = hashlib.md5(xml_bytes).hexdigest()  # noqa: S324 - Kodi requires this legacy checksum format.

    xml_path = output_root / 'addons.xml'
    md5_path = output_root / 'addons.xml.md5'
    xml_changed = not xml_path.exists() or xml_path.read_bytes() != xml_bytes
    md5_changed = not md5_path.exists() or md5_path.read_text(encoding='utf-8') != digest
    if xml_changed:
        xml_path.write_bytes(xml_bytes)
    if md5_changed:
        md5_path.write_text(digest, encoding='utf-8')
    return xml_changed, md5_changed


def sync_repository(config_path: Path,
                    output_root: Path,
                    repository_addon_dir: Path,
                    zips_root: Path,
                    client: ReleaseClient,
                    local_only: bool = False) -> list[str]:
    messages = [build_repository_package(repository_addon_dir, zips_root)]
    if not local_only:
        with tempfile.TemporaryDirectory() as temporary:
            download_dir = Path(temporary)
            for source in load_registry(config_path):
                for package in add_linux_armv8_fallbacks(
                        download_latest_addons(client, source, download_dir)):
                    messages.append(copy_immutable_package(package.path,
                                                           package.metadata,
                                                           zips_root,
                                                           platform=package.platform))
    xml_changed, md5_changed = generate_index(zips_root, output_root)
    if xml_changed:
        messages.append('updated addons.xml')
    else:
        messages.append('addons.xml is unchanged')
    if md5_changed:
        messages.append('updated addons.xml.md5')
    else:
        messages.append('addons.xml.md5 is unchanged')
    return messages


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    root = Path(__file__).resolve().parent.parent
    parser.add_argument('--config', type=Path, default=root / 'addons.json')
    parser.add_argument('--output-root', type=Path, default=root)
    parser.add_argument('--repository-addon', type=Path, default=root / 'repository.colonelpanic42')
    parser.add_argument('--zips-root', type=Path, default=root / 'zips')
    parser.add_argument('--local-only', action='store_true',
                        help='validate and regenerate the index without downloading release assets')
    args = parser.parse_args(argv)

    client = GitHubReleaseClient(token=os.environ.get('GITHUB_TOKEN') or None)
    try:
        messages = sync_repository(config_path=args.config,
                                   output_root=args.output_root,
                                   repository_addon_dir=args.repository_addon,
                                   zips_root=args.zips_root,
                                   client=client,
                                   local_only=args.local_only)
    except RepositorySyncError as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 1
    for message in messages:
        print(message)
    return 0


if __name__ == '__main__':
    sys.exit(main())
