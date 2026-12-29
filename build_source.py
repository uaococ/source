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
version (e.g. "SideStore.ipa") it is parsed from the release name
(e.g. "SideStore 0.7.0-20261218.6+da3afa4"); if that also fails the
current version string is kept and only the file (URL/size/date) is
refreshed.
"""
import difflib
import json
import os
import re
import sys
import urllib.request
import urllib.error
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
    "com.huami.facet": "官方版，基于 Terminus 内核读写与 hotd0g 进行系统设置修改",
    "com.wq.gestalt": "基于 worse_query 进行系统设置修改",
    "app.local.iPadn": "应用下载与安装",
    "com.ireloc.ios": "虚拟定位工具",
    "com.kdt.livecontainer": "容器运行其他应用",
    "com.example.calk1.lara": "系统定制工具箱",
    "com.mystyle.purelive.liu": "直播聚合观看",
    "com.example.RubyReel": "短剧观看",
    "com.frizzlem.sideinstaller": "本机安装SideStore",
    "com.zhosix.sidekite": "iOS签名工具",
    "com.SideStore": "侧载安装工具",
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


# Dotted version, optionally four-part (2.5.6.287: base + build number,
# iPadn from 2026-12-25), optionally the old -YYYYMMDD.build suffix.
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
        return current_version
    v = tag[1:] if tag.startswith("v") and len(tag) > 1 and tag[1].isdigit() else tag
    v = re.sub(r"-release$", "", v)
    if not v[:1].isdigit():
        # tag carries a name prefix (e.g. ios-jit-128.9955): take the
        # dotted-version part; if there is none, keep the current version
        m = re.search(r"(\d+(?:\.\d+)+(?:[-+][0-9A-Za-z.-]+)?)", v)
        return m.group(1) if m else current_version
    return v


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
        if asset["browser_download_url"] == app["downloadURL"]:
            version = app["version"]  # same file: keep the curated version string
        cur = app["versions"][0]
        known = max((full_version_key(app["version"]),
                     full_version_key(cur["version"])),
                    key=lambda k: k or ())
        new_key = full_version_key(version)
        if new_key and known and new_key < known:
            skipped.append((name, f"latest asset version {version} is older than current entry"))
            continue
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

