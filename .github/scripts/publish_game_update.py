import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import ZipFile

from official_quark import ReferenceUnavailable, latest_pc_version, official_reference


PART_SIZE = 32 * 1024 * 1024
VERSION = r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2,3}"
CANDIDATE = re.compile(rf"candidate-v({VERSION})-[0-9a-f]{{24}}\Z")
GAME_TAG = re.compile(rf"v({VERSION})\Z")
PART_NAME = re.compile(r"part-[0-9]{2}\.bin\Z")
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


def automatic_approval(draft, version):
    lines = (draft.get("body") or "").splitlines()
    if len(lines) != 3 or lines[0] != f"OmniMod upload {version}" or not re.fullmatch(r"[0-9]{1,10}", lines[1]):
        return None
    size = int(lines[1])
    if not 0 < size < 2 ** 31 or not re.fullmatch(r"[0-9a-f]{64}", lines[2]):
        return None
    assets = {asset["name"]: asset for asset in pages(f"releases/{draft['id']}/assets")}
    filename = f"pvz-hybrid-windows-{version}.zip"
    if not assets.get(filename) and not all(
        (part := assets.get(f"part-{index:02d}.bin")) is not None and part.get("state") == "uploaded" and
        part.get("size") == min(PART_SIZE, size - offset)
        for index, offset in enumerate(range(0, size, PART_SIZE))
    ):
        return None
    try:
        return official_reference(version, size)
    except ReferenceUnavailable as error:
        print(f"Could not verify Windows {version}: {error}")
        return None


def copy_asset(asset, output):
    with request("https://api.github.com", f"releases/assets/{asset['id']}", accept="application/octet-stream") as data:
        shutil.copyfileobj(data, output, length=1024 * 1024)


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

    for name, asset in assets.items():
        if PART_NAME.fullmatch(name):
            api(f"releases/assets/{asset['id']}", "DELETE")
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
        with archive.open("wb") as output:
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


def publish(release, version, trusted, candidate):
    release_id = release["id"]
    size, sha = trusted["size"], trusted["sha256"]
    if candidate and (release.get("body") or "").splitlines() != [f"OmniMod upload {version}", str(size), sha]:
        print(f"Discarding candidate for {version}: claim does not match the trusted checksum")
        api(f"releases/{release_id}", "DELETE")
        return False

    filename = f"pvz-hybrid-windows-{version}.zip"
    assets = {asset["name"]: asset for asset in pages(f"releases/{release_id}/assets")}
    assembled = assets.get(filename)
    if assembled and assembled["state"] == "starter":
        api(f"releases/assets/{assembled['id']}", "DELETE")
        assembled = None
    if assembled and (assembled["state"] != "uploaded" or assembled["size"] != size):
        raise ValueError(f"Unexpected existing ZIP asset size for {version}")

    sources = [assembled] if assembled else []
    if not assembled:
        for index, offset in enumerate(range(0, size, PART_SIZE)):
            part = assets.get(f"part-{index:02d}.bin")
            if not part or part["state"] != "uploaded" or part["size"] != min(PART_SIZE, size - offset):
                print(f"Waiting for all parts of {version}")
                return False
            sources.append(part)

    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory, filename)
        with archive.open("wb") as output:
            for asset in sources:
                copy_asset(asset, output)
        with archive.open("rb") as input_file:
            digest = hashlib.file_digest(input_file, "sha256").hexdigest()
        if archive.stat().st_size != size or digest != sha:
            if candidate:
                print(f"Discarding candidate for {version}: assembled ZIP failed SHA-256 verification")
                api(f"releases/{release_id}", "DELETE")
                return False
            raise ValueError(f"Official ZIP asset failed verification for {version}")
        if not assembled:
            upload_asset(release_id, archive, "application/zip", sha)
        complete_release(release_id, version, size, sha, assets, directory)
    return True


def main():
    releases = list(pages("releases"))
    published = {release["tag_name"] for release in releases if not release["draft"]}
    verify_only = os.getenv("VERIFY_OFFICIAL_DOWNLOAD", "").lower() == "true"
    if os.environ.get("GITHUB_EVENT_NAME") in {"schedule", "workflow_dispatch"}:
        result = mirror_official_latest(releases, published, verify_only)
        if verify_only:
            return
        if result:
            published.add(result)
    drafts = sorted((release for release in releases if release["draft"]), key=lambda release: release["tag_name"].startswith("candidate-"))
    for draft in drafts:
        tag = draft["tag_name"]
        candidate = CANDIDATE.fullmatch(tag)
        match = candidate or GAME_TAG.fullmatch(tag)
        if not match:
            continue
        version = match[1]
        if f"v{version}" in published:
            continue
        trusted = approval(version)
        if not trusted and candidate:
            trusted = automatic_approval(draft, version)
        if not trusted:
            print(f"Windows {version} is waiting for a checksum from the official package")
            continue
        if trusted["sha256"] is None:
            print(f"Discarding candidate for {version}: size does not match the official archive")
            api(f"releases/{draft['id']}", "DELETE")
            continue
        if publish(draft, version, trusted, candidate is not None):
            published.add(f"v{version}")


if __name__ == "__main__":
    try:
        main()
    except HTTPError as error:
        raise SystemExit(f"GitHub returned HTTP {error.code}: {error.reason}") from error
    except ReferenceUnavailable as error:
        raise SystemExit(f"Official download failed: {error}") from None
