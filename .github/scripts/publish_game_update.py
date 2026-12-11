import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import ZipFile

from official_quark import ReferenceUnavailable, latest_android_version, latest_pc_version, official_reference


VERSION = r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2,3}"
GAME_TAG = re.compile(rf"v({VERSION})\Z")
OFFICIAL_DRAFT = "Created from the official PC download by GitHub Actions."


def request(base, path, method="GET", data=None, accept="application/vnd.github+json", headers=None):
    repo = os.environ["GITHUB_REPOSITORY"]
    req = Request(f"{base}/repos/{repo}/{path}", data=data, method=method, headers={
        "Accept": accept,
        "User-Agent": "PVZHE-OmniMod-Mirror",
        "X-GitHub-Api-Version": "2022-11-28",
        **(headers or {}),
    })
    # Asset downloads can redirect from the API to a signed storage URL.
    req.add_unredirected_header("Authorization", "Bearer " + os.environ["GH_TOKEN"])
    return urlopen(req, timeout=90)


def api(path, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    with request("https://api.github.com", path, method, data, headers={"Content-Type": "application/json"}) as response:
        return None if response.status == 204 else json.load(response)


def pages(path):
    for number in range(1, 101):
        batch = api(f"{path}?per_page=100&page={number}")
        yield from batch
        if len(batch) < 100:
            return


def approval(version):
    file = Path("trusted", f"{version}.json")
    if not file.is_file():
        return None
    data = json.loads(file.read_text(encoding="utf-8"))
    if (data.get("version") != version or type(data.get("size")) is not int or
            not 0 < data["size"] < 2 ** 31 or not re.fullmatch(r"[0-9a-f]{64}", data.get("sha256", ""))):
        raise ValueError(f"Invalid trusted checksum for {version}")
    return data


def upload_asset(release, file, content_type, sha256=None):
    url = f"releases/{release}/assets?" + urlencode({"name": file.name})
    headers = {"Content-Type": content_type, "Content-Length": str(file.stat().st_size)}
    with file.open("rb") as data:
        with request("https://uploads.github.com", url, "POST", data, headers=headers) as response:
            asset = json.load(response)
    if asset.get("state") != "uploaded" or asset.get("size") != file.stat().st_size:
        raise RuntimeError(f"GitHub did not store {file.name}")
    if sha256 and asset.get("digest") not in (None, "sha256:" + sha256):
        raise RuntimeError(f"GitHub stored an unexpected SHA-256 for {file.name}")


def complete_release(release_id, version, size, sha, assets, directory):
    repo = os.environ["GITHUB_REPOSITORY"]
    filename = f"pvz-hybrid-windows-{version}.zip"
    manifest = Path(directory, "game-update.json")
    manifest.write_text(json.dumps({
        "version": version,
        "platform": "windows-x64",
        "size": size,
        "sha256": sha,
        "url": f"https://github.com/{repo}/releases/download/v{version}/{filename}",
    }, indent=2) + "\n", encoding="utf-8")
    old = assets.get(manifest.name)
    if old:
        api(f"releases/assets/{old['id']}", "DELETE")
    upload_asset(release_id, manifest, "application/json")

    api(f"releases/{release_id}", "PATCH", {
        "tag_name": f"v{version}",
        "name": f"植物大战僵尸杂交版 Windows {version}",
        "body": "供全能 Mod 下载的原版 Windows 更新包。SHA-256 已与从官方渠道独立取得的校验值核对。",
        "draft": False,
    })
    print(f"Published {version}: {size} bytes, SHA-256 {sha}")


def mirror_official_latest(releases, published, verify_only=False):
    if not os.environ.get("QUARK_VERIFY_COOKIE", "").strip():
        if verify_only:
            raise ValueError("QUARK_VERIFY_COOKIE is required to test the official download")
        return None
    version = latest_pc_version()
    tag = f"v{version}"
    if not GAME_TAG.fullmatch(tag):
        raise ValueError("Invalid official version")
    if tag in published and not verify_only:
        print(f"The latest official Windows version {version} already has a mirror")
        return None
    filename = f"pvz-hybrid-windows-{version}.zip"
    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory, filename)
        with archive.open("w+b") as output:
            trusted = official_reference(version, output=output)
        size, sha = trusted["size"], trusted["sha256"]
        pinned = approval(version)
        if archive.stat().st_size != size or (pinned and (pinned["size"], pinned["sha256"]) != (size, sha)):
            raise ValueError(f"The official ZIP for {version} disagrees with the existing checksum")
        with ZipFile(archive) as bundle:
            names = {entry.filename.replace("\\", "/").lower() for entry in bundle.infolist() if entry.file_size > 0}
        if not any(name.endswith(".exe") and name[:-4] + ".pck" in names for name in names):
            raise ValueError("The official ZIP does not contain a matching Windows executable and game data")
        print(f"Verified official Windows {version}: {size} bytes, SHA-256 {sha}")
        if verify_only:
            return None

        draft = next((release for release in releases if release["draft"] and release["tag_name"] == tag), None)
        if draft is None:
            draft = api("releases", "POST", {"tag_name": tag, "draft": True, "body": OFFICIAL_DRAFT})
        release_id = draft["id"]
        assets = {asset["name"]: asset for asset in pages(f"releases/{release_id}/assets")}
        existing = assets.get(filename)
        if existing and (existing.get("state"), existing.get("size"), existing.get("digest")) != ("uploaded", size, "sha256:" + sha):
            if draft.get("body") != OFFICIAL_DRAFT:
                raise ValueError(f"The existing draft for {version} already has a different ZIP")
            api(f"releases/assets/{existing['id']}", "DELETE")
            existing = None
        if existing is None:
            upload_asset(release_id, archive, "application/zip", sha)
        complete_release(release_id, version, size, sha, assets, directory)
    return tag


def mirror_official_android(releases, verify_only=False):
    if not os.environ.get("QUARK_VERIFY_COOKIE", "").strip():
        return None
    version = latest_android_version()
    tag = f"v{version}"
    if not GAME_TAG.fullmatch(tag):
        raise ValueError("Invalid official Android version")
    filename = f"pvz-hybrid-android-{version}.apk"
    manifest_name = "game-update-android.json"
    existing_release = next((r for r in releases if r["tag_name"] == tag and not r["draft"]), None)
    if existing_release and not verify_only:
        existing_assets = {a["name"]: a for a in pages(f"releases/{existing_release['id']}/assets")}
        if filename in existing_assets and manifest_name in existing_assets:
            print(f"The latest official Android version {version} already has a mirror")
            return None
    with tempfile.TemporaryDirectory() as directory:
        apk_path = Path(directory, filename)
        with apk_path.open("w+b") as output:
            trusted = official_reference(version, output=output, platform="android")
        size, sha = trusted["size"], trusted["sha256"]
        if apk_path.stat().st_size != size:
            raise ValueError(f"The official APK for {version} disagrees with the expected size")
        with ZipFile(apk_path) as bundle:
            names = {entry.filename.replace("\\", "/").lower() for entry in bundle.infolist() if entry.file_size > 0}
        if "androidmanifest.xml" not in names:
            raise ValueError("The official APK does not contain AndroidManifest.xml")
        print(f"Verified official Android {version}: {size} bytes, SHA-256 {sha}")
        if verify_only:
            return None

        target = existing_release or next((r for r in releases if r["draft"] and r["tag_name"] == tag), None)
        if target is None:
            target = api("releases", "POST", {"tag_name": tag, "draft": False,
                                              "name": f"植物大战僵尸杂交版 {version}",
                                              "body": "供全能 Mod 下载的原版更新包（Windows / Android）。SHA-256 已与官方渠道核对。"})
        release_id = target["id"]
        assets = {asset["name"]: asset for asset in pages(f"releases/{release_id}/assets")}
        existing = assets.get(filename)
        if existing and (existing.get("state"), existing.get("size"), existing.get("digest")) != ("uploaded", size, "sha256:" + sha):
            api(f"releases/assets/{existing['id']}", "DELETE")
            existing = None
        if existing is None:
            upload_asset(release_id, apk_path, "application/vnd.android.package-archive", sha)

        repo = os.environ["GITHUB_REPOSITORY"]
        manifest = Path(directory, manifest_name)
        manifest.write_text(json.dumps({
            "version": version,
            "platform": "android-arm64",
            "size": size,
            "sha256": sha,
            "url": f"https://github.com/{repo}/releases/download/v{version}/{filename}",
        }, indent=2) + "\n", encoding="utf-8")
        old_m = assets.get(manifest_name)
        if old_m:
            api(f"releases/assets/{old_m['id']}", "DELETE")
        upload_asset(release_id, manifest, "application/json")
        print(f"Published Android {version}: {size} bytes, SHA-256 {sha}")
    return tag


def main():
    releases = list(pages("releases"))
    published = {release["tag_name"] for release in releases if not release["draft"]}
    verify_only = os.getenv("VERIFY_OFFICIAL_DOWNLOAD", "").lower() == "true"
    mirror_official_latest(releases, published, verify_only)
    try:
        releases = list(pages("releases"))
        mirror_official_android(releases, verify_only)
    except ReferenceUnavailable as error:
        print(f"Android mirror skipped: {error}")


if __name__ == "__main__":
    try:
        main()
    except HTTPError as error:
        raise SystemExit(f"GitHub returned HTTP {error.code}: {error.reason}") from error
    except ReferenceUnavailable as error:
        raise SystemExit(f"Official download failed: {error}") from None
