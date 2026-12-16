# repository.colonelpanic42

Kodi add-on repository for ColonelPanic-42 add-ons.

## Install in Kodi

Download [`repository.colonelpanic42-1.0.0.zip`](https://raw.githubusercontent.com/ColonelPanic-42/repository.colonelpanic42/master/zips/repository.colonelpanic42/repository.colonelpanic42-1.0.0.zip), then in Kodi choose **Settings → Add-ons → Install from zip file** and select the downloaded file. After the repository is installed, choose **Install from repository → ColonelPanic42 Add-on Repository**.

Kodi checks `addons.xml` and `addons.xml.md5` from this repository and offers add-on updates when a newer version appears.

## Automated updates

The hourly **Sync Add-on Repository** workflow reads the add-on registry in `addons.json`, selects the highest-version non-draft release from each registered GitHub repository, downloads its zips, validates that each zip contains one top-level directory exactly matching its add-on ID, stores packages using the canonical `<addon-id>-<version>.zip` name, regenerates the repository index, and commits any changes.

Multi-platform binary releases use one zip per platform. The sync infers Kodi's platform tag from each asset filename, stores it in an official-style `<addon-id>+<platform>` directory, and writes separate platform-filtered entries with explicit `<path>` metadata in `addons.xml`. This currently supports `inputstream.sabr`'s Android, Linux, macOS, and Windows assets.

Kodi 20/21 does not assign an architecture-specific platform tag to a 32-bit ARMv8 Linux userland (used by some LibreELEC devices), so those systems only match plain `linux`. For ARMv7-compatible Linux builds whose zip metadata declares plain `linux`, the sync also publishes a derived `~armv8a32` lower-version compatibility package. Exact x86_64, aarch64, and armv7 entries have the higher upstream version and therefore win on systems where Kodi supports those tags.

To add another add-on, add its `owner/repository` to `addons.json`. Its GitHub releases must contain Kodi-compatible zip assets. Versions are immutable here: reusing a version with different zip bytes is rejected, so upstream fixes must publish a new version. Releases whose tags follow the controlled `v<version>` convention (with `-betaN` encoding `~betaN`, because git refs cannot contain `~`) are ordered by Kodi version rather than publication time, so patch versions such as `+cp1` cannot be downgraded by an older release published later; repositories with other tag schemes fall back to publication order.

## Validation

```bash
pip install -r requirements-dev.txt
ruff check scripts tests
pytest -q
kodi-addon-checker --branch nexus repository.colonelpanic42
python scripts/sync_repository.py --local-only
```
