# repository.colonelpanic42

Kodi add-on repository for ColonelPanic-42 add-ons.

## Install in Kodi

Download [`repository.colonelpanic42-1.0.0.zip`](https://raw.githubusercontent.com/ColonelPanic-42/repository.colonelpanic42/master/zips/repository.colonelpanic42/repository.colonelpanic42-1.0.0.zip), then in Kodi choose **Settings → Add-ons → Install from zip file** and select the downloaded file. After the repository is installed, choose **Install from repository → ColonelPanic42 Add-on Repository**.

Kodi checks `addons.xml` and `addons.xml.md5` from this repository and offers add-on updates when a newer version appears.

## Automated updates

The hourly **Sync Add-on Repository** workflow reads the add-on registry in `addons.json`, downloads the newest non-draft release zip from each registered GitHub repository, validates that the zip contains one top-level directory exactly matching its add-on ID, stores it using the canonical `<addon-id>-<version>.zip` name, regenerates the repository index, and commits any changes.

To add another add-on, add its `owner/repository` to `addons.json`. Its GitHub releases must contain a Kodi-compatible zip asset. Versions are immutable here: reusing a version with different zip bytes is rejected, so upstream fixes must publish a new version.

## Validation

```bash
pip install -r requirements-dev.txt
ruff check scripts tests
pytest -q
kodi-addon-checker --branch nexus repository.colonelpanic42
python scripts/sync_repository.py --local-only
```
