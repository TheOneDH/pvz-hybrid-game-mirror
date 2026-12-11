"""Resolve and download the current PC ZIP from the official Quark share."""

import hashlib
import json
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from http.cookiejar import Cookie, CookieJar
from http.cookies import CookieError, SimpleCookie
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener


OFFICIAL_VERSION = "https://api.pvzhe.com/new_version"
OFFICIAL_DOWNLOADS = "https://www.pvzhe.com/downloads"
QUARK = "https://drive-pc.quark.cn/1/clouddrive/"
AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/112.0.0.0 Safari/537.36"
SHARE = re.compile(r"https://pan\.quark\.cn/s/([A-Za-z0-9]{8,32})\b")
PC_FILE = re.compile(r"(?:杂交版|杂交重制版).*[vV]?([0-9]+\.[0-9]+)(?:\.[0-9]+){0,2}", re.IGNORECASE)
MAX_ARCHIVE_SIZE = 2 ** 31 - 1


class ReferenceUnavailable(Exception):
    pass


def version_parts(value):
    parts = tuple(map(int, value))
    if len(parts) not in (2, 3, 4):
        raise ValueError("Invalid PC version")
    return (parts + (0,) * 4)[:4]


def latest_pc_version():
    try:
        with build_opener(HTTPSOnlyRedirect()).open(OFFICIAL_VERSION, timeout=20) as response:
            parts = version_parts(json.load(response)["pc"]["version"])
        return ".".join(map(str, parts if parts[3] else parts[:3]))
    except (OSError, ValueError, KeyError, TypeError):
        raise ReferenceUnavailable("Could not read the latest PC version from the official API") from None


def latest_android_info():
    try:
        with build_opener(HTTPSOnlyRedirect()).open(OFFICIAL_VERSION, timeout=20) as response:
            payload = json.load(response)
            node = payload.get("android") or payload.get("mobile") or payload.get("pc")
            parts = version_parts(node["version"])
            ver = ".".join(map(str, parts if parts[3] else parts[:3]))
            return ver, str(node.get("url") or "")
    except (OSError, ValueError, KeyError, TypeError):
        raise ReferenceUnavailable("Could not read the latest Android version from the official API") from None


def latest_android_version():
    return latest_android_info()[0]


def choose_file(items, version, platform="windows"):
    expected = version_parts(version.split("."))
    matches = []
    for item in items:
        name = item.get("file_name", "")
        if item.get("dir"):
            continue
        if platform == "android":
            if not name.lower().endswith(".apk"):
                continue
            if re.search(r"ios|鸿蒙|mac|linux|winlator|模拟器|启动器|编辑器|存档|修改器|补丁|增量|patch", name, re.I):
                continue
        else:
            if not name.lower().endswith(".zip") or not PC_FILE.search(name):
                continue
            if re.search(r"安卓版|安卓|手机|android|ios|鸿蒙|mac|linux|启动器|编辑器|存档|补丁|增量|patch", name, re.I):
                continue
        versions = re.findall(r"(?<![\d.])\d+\.\d+(?:\.\d+){0,2}(?!\d|\.\d)", name)
        size = item.get("size")
        if (any(version_parts(v.split(".")) == expected for v in versions) and type(size) is int and
                0 < size <= MAX_ARCHIVE_SIZE and item.get("fid") and item.get("share_fid_token")):
            matches.append(item)
    if len(matches) > 1:
        raise ReferenceUnavailable(f"The official share lists multiple matching {platform} archives")
    return matches[0] if matches else None


class HTTPSOnlyRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlparse(newurl).scheme != "https":
            raise ReferenceUnavailable("The official download redirected to a non-HTTPS URL")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Quark:
    def __init__(self, cookie):
        jar = CookieJar()
        cookies = SimpleCookie(cookie)
        if not cookies:
            raise ReferenceUnavailable("The verification account needs a valid Quark session")
        for name, morsel in cookies.items():
            jar.set_cookie(Cookie(0, name, morsel.value, None, False, ".quark.cn", True, True,
                                  "/", True, True, None, True, None, None, {}, False))
        self.opener = build_opener(HTTPCookieProcessor(jar), HTTPSOnlyRedirect())

    def api(self, path, options=None, **query):
        query.update(pr="ucpro", fr="pc", uc_param_str="", __dt=485, __t=int(time.time() * 1000))
        headers = {"User-Agent": AGENT, "Referer": "https://pan.quark.cn/", "Content-Type": "application/json"}
        request = Request(QUARK + path + "?" + urlencode(query),
                          data=None if options is None else json.dumps(options).encode(), headers=headers)
        with self.opener.open(request, timeout=35) as response:
            payload = json.load(response)
        if payload.get("code") not in (None, 0) or payload.get("status") not in (None, 200):
            code = payload.get("code", payload.get("status"))
            raise ReferenceUnavailable(f"Quark {path} returned code {code if type(code) is int else 'unknown'}")
        return payload.get("data")

    def official_file(self, shares, version, platform="windows"):
        for share in shares:
            try:
                data = self.api("share/sharepage/token", {"pwd_id": share, "passcode": ""})
            except ReferenceUnavailable:
                continue
            stoken = data.get("stoken") if isinstance(data, dict) else None
            if not stoken:
                continue
            listing = self.api("share/sharepage/detail", pwd_id=share, stoken=stoken, pdir_fid="0", _page=1, _size=50)
            item = choose_file(listing.get("list", []), version, platform=platform)
            if item:
                return share, stoken, item
        raise ReferenceUnavailable(f"No matching {platform} package on the official download page")

    def save(self, share, stoken, item, folder):
        task = self.api("share/sharepage/save", {
            "fid_list": [item["fid"]], "fid_token_list": [item["share_fid_token"]],
            "to_pdir_fid": folder, "pwd_id": share, "stoken": stoken, "pdir_fid": "0", "scene": "link",
        }, app="clouddrive")["task_id"]
        for attempt in range(60):
            result = self.api("task", task_id=task, retry_index=attempt)
            if result.get("status") == 2:
                fids = result.get("save_as", {}).get("save_as_top_fids", [])
                if len(fids) == 1:
                    return fids[0]
                break
            if result.get("status") in (3, 4):
                break
            time.sleep(1)
        raise ReferenceUnavailable("Quark could not copy the official file to the verification account")

    def download_saved(self, fid, size, output):
        ticket = self.api("file/download", {"fids": [fid]})[0]
        url = ticket.get("download_url", "")
        if urlparse(url).scheme != "https" or ticket.get("size") not in (None, size):
            raise ReferenceUnavailable("Unexpected ticket for the official file")
        output.truncate(size)
        write_lock = Lock()
        span = max(4 * 1024 * 1024, (size + 31) // 32)

        def download_range(start):
            end = min(start + span, size) - 1
            pos = start
            for attempt in range(3):
                headers = {"User-Agent": AGENT, "Referer": "https://pan.quark.cn/",
                           "Accept-Encoding": "identity", "Range": f"bytes={pos}-{end}"}
                try:
                    with self.opener.open(Request(url, headers=headers), timeout=30) as response:
                        if response.status != 206 or response.headers.get("Content-Range") != f"bytes {pos}-{end}/{size}":
                            raise ReferenceUnavailable("Quark returned an unexpected byte range")
                        while pos <= end:
                            data = response.read(min(512 * 1024, end - pos + 1))
                            if not data:
                                raise OSError("The official download ended before the requested byte range")
                            with write_lock:
                                output.seek(pos)
                                output.write(data)
                            pos += len(data)
                    return
                except (OSError, HTTPException):
                    if attempt == 2:
                        raise

        with ThreadPoolExecutor(max_workers=8) as threads:
            for _ in threads.map(download_range, range(0, size, span)):
                pass
        output.flush()
        output.seek(0)
        return hashlib.file_digest(output, "sha256").hexdigest()


def official_reference(version, output, platform="windows"):
    cookie = os.getenv("QUARK_VERIFY_COOKIE", "").strip()
    if not cookie:
        return None
    try:
        direct_shares = []
        if platform == "android":
            latest, android_url = latest_android_info()
            direct_shares = SHARE.findall(android_url)
        else:
            latest = latest_pc_version()
        if latest != version:
            raise ReferenceUnavailable(f"The contributed version is no longer the latest official {platform} version")
        with build_opener(HTTPSOnlyRedirect()).open(OFFICIAL_DOWNLOADS, timeout=20) as response:
            page_shares = SHARE.findall(response.read(2 * 1024 * 1024).decode("utf-8"))
        shares = list(dict.fromkeys(direct_shares + page_shares))
        quark = Quark(cookie)
        share, stoken, item = quark.official_file(shares[:12], version, platform=platform)
        folder = quark.api("file", {"pdir_fid": "0", "file_name": "_pvz_verify_" + uuid.uuid4().hex,
                                    "dir_path": "", "dir_init_lock": False})["fid"]
        try:
            file_id = quark.save(share, stoken, item, folder)
            return {"size": item["size"], "sha256": quark.download_saved(file_id, item["size"], output)}
        finally:
            try:
                quark.api("file/delete", {"action_type": 2, "filelist": [folder], "exclude_fids": []})
            except (ReferenceUnavailable, OSError, ValueError, TypeError):
                print("The verification account's temporary Quark folder could not be removed")
    except ReferenceUnavailable:
        raise
    except HTTPError as error:
        raise ReferenceUnavailable(f"Official source returned HTTP {error.code}") from None
    except (URLError, TimeoutError, OSError, HTTPException, ValueError, TypeError, KeyError, IndexError, CookieError, AttributeError):
        raise ReferenceUnavailable("The official reference could not be fetched") from None
