#!/usr/bin/env python3
"""Synchronize released Kodi add-on zips into this repository.

The filesystem is the repository state: versioned zips live under zips/<addon-id>/, while
addons.xml and addons.xml.md5 are generated from the newest zip for each add-on. Release assets
are immutable once copied; publishing the same add-on version with different bytes is rejected.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol, final

from packaging.version import InvalidVersion, Version

FIXED_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
REGISTRY_VERSION = 1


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


def version_key(version: str) -> Version:
    # Kodi versions commonly use '~' before alpha/beta suffixes. Python's version parser treats the
    # equivalent dotted form as a pre-release, so normalizing preserves the intended ordering.
    try:
        return Version(version.replace('~', '.'))
    except InvalidVersion as exc:
        raise RepositorySyncError(f'add-on version is not comparable: {version}') from exc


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


def _release_zip_assets(release: Release) -> tuple[ReleaseAsset, ...]:
    return tuple(asset for asset in release.assets
                 if asset.name.lower().endswith('.zip') and not asset.name.lower().endswith('-debug.zip'))


def download_latest_addon(client: ReleaseClient, source: AddonSource, download_dir: Path) -> tuple[Path, AddonMetadata]:
    candidates = [release for release in client.releases(source.repo) if not release.draft]
    candidates.sort(key=_release_sort_key, reverse=True)
    saw_zip = False

    for release in candidates:
        assets = _release_zip_assets(release)
        if not assets:
            continue
        saw_zip = True
        if len(assets) != 1:
            names = ', '.join(asset.name for asset in assets)
            raise RepositorySyncError(f'{source.repo} release {release.tag} has ambiguous zip assets: {names}')
        asset = assets[0]
        destination = download_dir / f'{source.repo.replace("/", "_")}-{release.tag}-{asset.name}'
        client.download(asset.download_url, destination)
        metadata = inspect_addon_zip(destination)
        return destination, metadata

    if saw_zip:
        raise RepositorySyncError(f'{source.repo} has release zip assets, but none could be used')
    raise RepositorySyncError(f'{source.repo} has no published releases with zip assets')


def copy_immutable_package(source: Path, metadata: AddonMetadata, zips_root: Path) -> str:
    target_dir = zips_root / metadata.addon_id
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / metadata.canonical_filename
    source_bytes = source.read_bytes()
    if target.exists():
        if target.read_bytes() == source_bytes:
            return f'{metadata.addon_id} {metadata.version} is already present'
        raise RepositorySyncError(
            f'{target} already exists with different bytes; bump the add-on version instead of replacing it'
        )
    target.write_bytes(source_bytes)
    return f'added {metadata.addon_id} {metadata.version}'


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


def scan_packages(zips_root: Path) -> dict[str, AddonMetadata]:
    packages: dict[str, AddonMetadata] = {}
    if not zips_root.exists():
        return packages
    for addon_dir in sorted(path for path in zips_root.iterdir() if path.is_dir()):
        versions = []
        for zip_path in sorted(addon_dir.glob('*.zip')):
            metadata = inspect_addon_zip(zip_path)
            if metadata.addon_id != addon_dir.name:
                raise RepositorySyncError(f'{zip_path} is stored under the wrong add-on directory')
            if zip_path.name != metadata.canonical_filename:
                raise RepositorySyncError(
                    f'{zip_path.name} does not match canonical name {metadata.canonical_filename}'
                )
            versions.append(metadata)
        if not versions:
            raise RepositorySyncError(f'add-on zip directory is empty: {addon_dir}')
        latest = max(versions, key=lambda item: version_key(item.version))
        packages[latest.addon_id] = latest
    return packages


def strip_xml_declaration(addon_xml: str) -> str:
    lines = addon_xml.strip().splitlines()
    if lines and lines[0].lstrip().startswith('<?xml'):
        lines = lines[1:]
    return '\n'.join(line.rstrip() for line in lines).strip()


def generate_index(zips_root: Path, output_root: Path) -> tuple[bool, bool]:
    packages = scan_packages(zips_root)
    addons_xml = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<addons>\n'
    addons_xml += '\n\n'.join(strip_xml_declaration(packages[addon_id].addon_xml)
                              for addon_id in sorted(packages))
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
                package_path, metadata = download_latest_addon(client, source, download_dir)
                messages.append(copy_immutable_package(package_path, metadata, zips_root))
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
