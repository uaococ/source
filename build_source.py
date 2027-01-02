#!/usr/bin/env python3
"""Daily updater for the uaococ IPA SideStore source.

Each app is tracked directly from its own GitHub repository's latest
release (derived from the app's current downloadURL). Only the current
version entry (versions[0] and its top-level mirrors) is rewritten in
place; app order and icons are preserved, and any news section is
removed. All long description text
(subtitle / description / versionDescription / caption, and
localizedDescription inside versions[]) is stripped on every run and
never re-added. Each app's top-level localizedDescription is a
required (non-optional) field for AltStore/SideStore decoding, so it
is restored from SHORT_DESCRIPTIONS below as one very short line;
apps missing from that map get an empty string so decoding never
fails.

IPA picking, in order:
  1. exact same asset filename as the current download
  2. SideStore variant of the same naming pattern
  3. same naming pattern (version numbers / store tokens normalised)
  4. the only IPA in the release
  5. the most similar filename, if it clearly wins
Otherwise the app is skipped and left unchanged.

Version comes from the release tag (leading "v" stripped). For moving
tags ("latest", "nightly") the version is parsed from the asset
filename (an optional "v" before the version is tolerated, e.g.
"WQManager-v0.7.1-...-unsigned.ipa"); if the filename carries no
version (e.g. "LiveContainer.ipa") it is parsed from the release name
(e.g. "SideStore 0.7.0-20261218.6+da3afa4"); if that also fails (e.g.
"Nightly Release @ 20261231") the version is read from the IPA's own
Info.plist (CFBundleShortVersionString) using HTTP Range requests for
just the zip central directory and that one entry, never the whole
package. Only if that read fails is the current version string kept
and only the file (URL/size/date) refreshed.
"""
import difflib
import json
import os
import plistlib
import re
import struct
import sys
import urllib.request
import urllib.error
import zlib
from urllib.parse import unquote

SOURCE_NAME = "uaococ"
SOURCE_IDENTIFIER = "com.uaococ.app.source"
SOURCE_ICON = "https://raw.githubusercontent.com/uaococ/source/main/icon.jpg"
SOURCE_WEBSITE = "https://github.com/uaococ/source"

GH_PROXY_RE = re.compile(r"https://gh-proxy\.(?:com|org)/")


def strip_gh_proxy(obj):
    """Remove gh-proxy prefixes everywhere (Tina's rule: direct links only)."""
    if isinstance(obj, str):
        return GH_PROXY_RE.sub("", obj)
    if isinstance(obj, list):
        return [strip_gh_proxy(v) for v in obj]
    if isinstance(obj, dict):
        return {k: strip_gh_proxy(v) for k, v in obj.items()}
    return obj


DESCRIPTION_KEYS = frozenset((
    "subtitle", "description", "localizedDescription",
    "versionDescription", "caption"))


def strip_descriptions(obj):
    """Remove every description-text field, at any depth."""
    if isinstance(obj, list):
        return [strip_descriptions(v) for v in obj]
    if isinstance(obj, dict):
        return {k: strip_descriptions(v) for k, v in obj.items()
                if k not in DESCRIPTION_KEYS}
    return obj


# One very short line per app, keyed by bundleIdentifier. The top-level
# localizedDescription field is required by AltStore/SideStore, so it
# must never be missing; keep these short, no paragraphs.
SHORT_DESCRIPTIONS = {
    "com.imxieyi.andarium": "在iPhone上运行安卓",
    "com.huami.battlab": "电池底层数据查看",
    "com.kianuni.Camlo": "动态锁屏壁纸制作",
    "com.rayc.cilicili": "哔哩哔哩第三方客户端",
    "com.wq.hotd0g": "钱包卡面与系统美化",
    "com.mgsp.facet": "基于 hotd0g 进行系统设置修改",
    "com.huami.facet": "基于 Terminus 进行系统设置修改",
    "com.wq.gestalt": "基于 worse_query 进行系统设置修改",
    "com.ireloc.ios": "虚拟定位工具",
    "com.34306.jinsb": "免越狱注入插件",
    "com.kdt.livecontainer": "容器运行其他应用",
    "com.example.calk1.lara": "系统定制工具箱",
    "com.roooot.lara": "系统定制工具箱",
    "com.mystyle.purelive.liu": "直播聚合观看",
    "com.example.RubyReel": "短剧观看",
    "com.frizzlem.sideinstaller": "本机安装SideStore",
    "com.zhosix.sidekite": "iOS签名工具",
    "com.xycz.simple-live": "简洁直播聚合",
    "com.stik.stikdebug": "本机调试与JIT启用",
    "cz.kolbi.wqfiles": "文件浏览与缓存清理",
    "mumu.pduola.WQManager": "文件与备份管理",
}

# Apps pinned to a fixed version at ucoooa's request: the hourly updater
# skips these entirely instead of following the latest release.
# lara-f2 pinned to 1.0.29 on 2026-12-28; delete the entry to resume
# automatic updates for that app.
PINNED = {
    "com.example.calk1.lara": "1.0.29",
}


def apply_short_descriptions(source):
    """Restore each app's required top-level localizedDescription as a
    very short line (empty string for apps not in the map yet)."""
    for app in source.get("apps", []):
        text = SHORT_DESCRIPTIONS.get(app.get("bundleIdentifier"), "")
        rebuilt = {}
        for key, value in app.items():
            rebuilt[key] = value
            if key == "developerName":
                rebuilt["localizedDescription"] = text
        if "localizedDescription" not in rebuilt:
            rebuilt["localizedDescription"] = text
        app.clear()
        app.update(rebuilt)
    return source


TOKEN = os.environ.get("GITHUB_TOKEN", "")
URL_RE = re.compile(
    r"^https://github\.com/([^/]+)/([^/]+)/releases/download/([^/]+)/(.+)$")
STORE_TOKENS = ("sidestore", "altstore", "github")


def api(path):
    req = urllib.request.Request("https://api.github.com" + path)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if TOKEN:
        req.add_header("Authorization", "Bearer " + TOKEN)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def pattern(name):
    """Normalise a filename for pattern comparison."""
    s = unquote(name).lower()
    for tok in STORE_TOKENS:
        s = s.replace(tok, "@store@")
    s = re.sub(r"\d+(?:[._+-]\d+)*", "@ver@", s)
    s = re.sub(r"[0-9a-f]{7,40}", "@hash@", s)
    return s


def pick_asset(assets, current_file):
    ipas = [a for a in assets if a["name"].lower().endswith(".ipa")]
    if not ipas:
        return None, "no IPA in latest release"
    cur = unquote(current_file)
    for a in ipas:
        if unquote(a["name"]) == cur:
            return a, "same filename"
    cur_pat = pattern(cur)
    same_pat = [a for a in ipas if pattern(a["name"]) == cur_pat]
    if same_pat:
        for a in same_pat:
            if "sidestore" in a["name"].lower():
                return a, "SideStore variant"
        if len(same_pat) == 1:
            return same_pat[0], "same pattern"
        # several same-pattern non-SideStore variants: fall through to similarity
    if len(ipas) == 1:
        return ipas[0], "only IPA"
    scored = sorted(
        ((difflib.SequenceMatcher(None, cur_pat, pattern(a["name"])).ratio(), a)
         for a in ipas),
        key=lambda t: t[0], reverse=True)
    if scored[0][0] >= 0.6 and scored[0][0] - scored[1][0] >= 0.08:
        return scored[0][1], "most similar"
    return None, "multiple IPAs, no clear match"


# Dotted version, optionally four-part (2.5.6.287: base + build number),
# optionally the old -YYYYMMDD.build suffix.
MOVING_VERSION_RE = (
    r"(\d+\.\d+(?:\.\d+){0,2}(?:-\d{8}\.\d+(?:\+[0-9a-f]+)?)?)")


def version_from(tag, asset_name, current_version, release_name=""):
    if tag in ("latest", "nightly"):
        # moving tag: try <name>-<version>-... / <name>_<version>.ipa
        # patterns, tolerating a "v" before the version
        # (e.g. WQManager-v0.7.1-20261218.170-unsigned.ipa)
        stem = re.sub(r"\.ipa$", "", asset_name, flags=re.I)
        m = re.search(r"[-_]v?" + MOVING_VERSION_RE + r"(?:[-_]|$)", stem)
        if m:
            return current_version if current_version.startswith(
                m.group(1)) else m.group(1)
        # filename carries no version (e.g. SideStore.ipa): fall back
        # to the release name (e.g. "SideStore 0.7.0-20261218.6+da3afa4").
        # A dotted version is required, so names like
        # "Nightly Release @ 20261214" do not match.
        m = re.search(r"(?<![\d.])" + MOVING_VERSION_RE + r"(?![\d.])",
                      release_name or "")
        if m:
            return current_version if current_version.startswith(
                m.group(1)) else m.group(1)
        # Neither filename nor release name carries a version: signal
        # the caller to read the version from inside the IPA.
        return None
    v = tag[1:] if tag.startswith("v") and len(tag) > 1 and tag[1].isdigit() else tag
    v = re.sub(r"-release$", "", v)
    if not v[:1].isdigit():
        # tag carries a name prefix (e.g. ios-jit-128.9955): take the
        # dotted-version part; if there is none, keep the current version
        m = re.search(r"(\d+(?:\.\d+)+(?:[-+][0-9A-Za-z.-]+)?)", v)
        return m.group(1) if m else current_version
    return v


def fetch_range(url, start, end):
    """Fetch bytes [start, end] of a release asset. The asset size is
    known from the API, so explicit ranges are used (suffix ranges are
    rejected by the storage backend behind GitHub's redirect)."""
    req = urllib.request.Request(url)
    req.add_header("Range", f"bytes={start}-{end}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = resp.read()
        if resp.status == 200:  # server ignored Range: slice the body
            return data[start:end + 1]
    if len(data) != end - start + 1:
        raise ValueError(f"range {start}-{end} returned {len(data)} bytes")
    return data


def ipa_version(url, size, bundle_id):
    """Read CFBundleShortVersionString from the main app's Info.plist
    inside a remote IPA, downloading only the zip end-of-central-
    directory record, the central directory, and that one entry."""
    if not size:
        raise ValueError("asset size unknown")
    tail_start = max(0, size - (22 + 65535))
    tail = fetch_range(url, tail_start, size - 1)
    eocd = tail.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise ValueError("zip end-of-central-directory not found")
    (_sig, _disk, _cd_disk, _entries_disk, entries,
     cd_size, cd_offset, _comment_len) = struct.unpack_from(
        "<IHHHHIIH", tail, eocd)
    if entries == 0xFFFF or cd_size == 0xFFFFFFFF \
            or cd_offset == 0xFFFFFFFF:
        raise ValueError("zip64 IPA not supported")
    if tail_start <= cd_offset and cd_offset + cd_size <= size:
        cd = tail[cd_offset - tail_start:cd_offset - tail_start + cd_size]
    else:
        cd = fetch_range(url, cd_offset, cd_offset + cd_size - 1)

    candidates = []
    pos = 0
    while pos + 46 <= len(cd):
        fields = struct.unpack_from("<IHHHHHHIIIHHHHHII", cd, pos)
        if fields[0] != 0x02014B50:
            break
        method, comp_size = fields[4], fields[8]
        name_len, extra_len, comment_len = fields[10], fields[11], fields[12]
        local_offset = fields[16]
        name = cd[pos + 46:pos + 46 + name_len].decode(
            "utf-8" if fields[3] & 0x800 else "cp437")
        if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", name):
            candidates.append((method, comp_size, local_offset))
        pos += 46 + name_len + extra_len + comment_len
    if not candidates:
        raise ValueError("no Payload/*.app/Info.plist in IPA")

    fallback = None
    for method, comp_size, local_offset in candidates:
        local = fetch_range(url, local_offset, local_offset + 29)
        local_fields = struct.unpack_from("<IHHHHHIIIHH", local)
        if local_fields[0] != 0x04034B50:
            raise ValueError("bad zip local header")
        data_start = local_offset + 30 + local_fields[9] + local_fields[10]
        raw = fetch_range(url, data_start, data_start + comp_size - 1)
        if method == 0:
            plist_data = raw
        elif method == 8:
            plist_data = zlib.decompress(raw, -15)
        else:
            raise ValueError(f"unsupported zip method {method}")
        info = plistlib.loads(plist_data)
        version = str(info.get("CFBundleShortVersionString") or "").strip()
        if not version[:1].isdigit():
            continue
        if info.get("CFBundleIdentifier") == bundle_id:
            return version
        if fallback is None:
            fallback = version
    if fallback is not None:
        return fallback
    raise ValueError("Info.plist has no CFBundleShortVersionString")


def numeric_version(v):
    m = re.match(r"^(\d+(?:\.\d+)*)", v)
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def full_version_key(v):
    """Comparable key across version formats, so a same-base older
    build never overwrites a newer one. The old -YYYYMMDD.build
    suffix (2.5.6-20261225.284) and the short base.build form
    (2.5.6.287) both key as (2, 5, 6, build): the date segment is
    dropped, otherwise its eight digits would outrank every short
    build number and freeze the entry on the old format."""
    m = re.match(r"^(\d+(?:\.\d+)*?)(?:-(\d{8})\.(\d+))?(?:\+[0-9A-Za-z.-]+)?$",
                 (v or "").strip())
    if not m:
        nums = [int(n) for n in re.findall(r"\d+", v or "")]
        return tuple(nums) if nums else None
    nums = [int(n) for n in m.group(1).split(".")]
    if m.group(3) is not None:
        nums.append(int(m.group(3)))
    return tuple(nums)


def main():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "apps.json")
    with open(path, encoding="utf-8") as f:
        source = json.load(f)

    source = strip_descriptions(source)
    source = apply_short_descriptions(source)
    source.pop("news", None)
    source["name"] = SOURCE_NAME
    source["identifier"] = SOURCE_IDENTIFIER
    source["iconURL"] = SOURCE_ICON
    source["website"] = SOURCE_WEBSITE

    updated, unchanged, skipped = [], [], []
    for app in source["apps"]:
        name = app["name"]
        pinned = PINNED.get(app.get("bundleIdentifier"))
        if pinned:
            skipped.append((name, f"pinned to {pinned} at ucoooa's request"))
            continue
        m = URL_RE.match(app.get("downloadURL", ""))
        if not m:
            skipped.append((name, "downloadURL is not a GitHub release URL"))
            continue
        owner, repo, cur_tag, cur_file = m.groups()
        try:
            if cur_tag in ("latest", "nightly"):
                # moving-tag channel: track that tag's release, not the
                # repository's latest stable release
                release = api(f"/repos/{owner}/{repo}/releases/tags/{cur_tag}")
            else:
                release = api(f"/repos/{owner}/{repo}/releases/latest")
        except urllib.error.HTTPError as e:
            skipped.append((name, f"latest release lookup HTTP {e.code}"))
            continue
        except Exception as e:  # network etc.: leave the app untouched
            skipped.append((name, f"latest release lookup failed: {e}"))
            continue
        asset, why = pick_asset(release.get("assets", []), cur_file)
        if asset is None:
            skipped.append((name, why))
            continue
        version = version_from(release["tag_name"], asset["name"],
                               app["version"], release.get("name") or "")
        from_ipa = False
        if version is None:
            # Moving tag whose filename and release name carry no
            # version (LiveContainer nightly): the download URL never
            # changes either, so read the version from inside the IPA.
            try:
                version = ipa_version(asset["browser_download_url"],
                                      asset["size"],
                                      app.get("bundleIdentifier"))
                from_ipa = True
                why = f"{why}, version from IPA Info.plist"
            except Exception as e:
                print(f"  warning: {name}: IPA version read failed: {e}")
                version = app["version"]
        if not from_ipa and asset["browser_download_url"] == app["downloadURL"]:
            version = app["version"]  # same file: keep the curated version string
        cur = app["versions"][0]
        known = max((full_version_key(app["version"]),
                     full_version_key(cur["version"])),
                    key=lambda k: k or ())
        new_key = full_version_key(version)
        if new_key and known and new_key < known:
            skipped.append((name, f"latest asset version {version} is older than current entry"))
            continue
        if from_ipa:
            # Nightly channel: history entries would point at the same
            # ever-changing URL, so keep only the current version.
            app["versions"] = [cur]
        date = release.get("published_at") or app["versionDate"]
        url = asset["browser_download_url"]
        size = asset["size"]
        if (version == app["version"] and url == app["downloadURL"]
                and size == app["size"]
                and version == cur["version"] and url == cur["downloadURL"]
                and size == cur["size"] and date == cur["date"]):
            unchanged.append(name)
            continue
        cur["version"] = version
        cur["date"] = date
        cur["downloadURL"] = url
        cur["size"] = size
        app["version"] = version
        app["versionDate"] = date
        app["downloadURL"] = url
        app["size"] = size
        updated.append((name, version, why))

    source = strip_gh_proxy(source)

    # stable top-level key order
    ordered = {}
    for key in ("name", "identifier",
                "iconURL", "website", "apps"):
        if key in source:
            ordered[key] = source[key]
    for key, value in source.items():
        ordered.setdefault(key, value)

    text = json.dumps(ordered, ensure_ascii=False, indent=2) + "\n"
    with open(path, encoding="utf-8") as f:
        old = f.read()
    if text != old:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        print("apps.json rewritten")
    else:
        print("apps.json unchanged")

    print(f"updated {len(updated)}, unchanged {len(unchanged)}, skipped {len(skipped)}")
    for name, version, why in updated:
        print(f"  updated: {name} -> {version} ({why})")
    for name, why in skipped:
        print(f"  skipped: {name} ({why})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

