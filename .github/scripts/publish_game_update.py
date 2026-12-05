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


PART_SIZE = 32 * 1024 * 1024
VERSION = r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2,3}"
CANDIDATE = re.compile(rf"candidate-v({VERSION})-[0-9a-f]{{24}}\Z")
GAME_TAG = re.compile(rf"v({VERSION})\Z")
PART_NAME = re.compile(r"part-[0-9]{2}\.bin\Z")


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


def copy_asset(asset, output):
    with request("https://api.github.com", f"releases/assets/{asset['id']}", accept="application/octet-stream") as data:
        shutil.copyfileobj(data, output, length=1024 * 1024)


def upload_asset(release, file, content_type):
    url = f"releases/{release}/assets?" + urlencode({"name": file.name})
    headers = {"Content-Type": content_type, "Content-Length": str(file.stat().st_size)}
    with file.open("rb") as data:
        with request("https://uploads.github.com", url, "POST", data, headers=headers) as response:
            asset = json.load(response)
    if asset.get("state") != "uploaded" or asset.get("size") != file.stat().st_size:
        raise RuntimeError(f"GitHub did not store {file.name}")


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
            upload_asset(release_id, archive, "application/zip")

        repo = os.environ["GITHUB_REPOSITORY"]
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
    # Update and publish together after the complete ZIP and its manifest are available.
    api(f"releases/{release_id}", "PATCH", {
        "tag_name": f"v{version}",
        "name": f"植物大战僵尸杂交版 Windows {version}",
        "body": "供全能 Mod 下载的原版 Windows 更新包。SHA-256 已与从官方渠道独立取得的校验值核对。",
        "draft": False,
    })
    print(f"Published {version}: {size} bytes, SHA-256 {sha}")
    return True


def main():
    releases = list(pages("releases"))
    published = {release["tag_name"] for release in releases if not release["draft"]}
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
        if not trusted:
            print(f"Windows {version} is waiting for a checksum from the official package")
            continue
        if publish(draft, version, trusted, candidate is not None):
            published.add(f"v{version}")


if __name__ == "__main__":
    try:
        main()
    except HTTPError as error:
        raise SystemExit(f"GitHub returned HTTP {error.code}: {error.reason}") from error
