#!/usr/bin/env python3
"""Generate the SideStore / LiveContainer source from apps.toml.

Uses only the standard library and the gh CLI.

  store.py plan            print the builds needed by apps that publish no IPA
  store.py sync            refresh public/apps.json (--dry-run: print it, change nothing)
  store.py check           validate the add-app request in $ISSUE_BODY
  store.py add             add the app named in the check comment read from stdin
"""
import argparse
import datetime as dt
import hashlib
import html
import json
import os
import plistlib
import re
import struct
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "apps.toml"
OUTPUT = ROOT / "public" / "apps.json"
FAILED = ROOT / "failed-builds.json"
SELF = os.environ.get("GITHUB_REPOSITORY", "0ekk/ipa-store")
KEEP = 5  # versions kept per channel
REPO = r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+"
CATEGORIES = ["developer", "entertainment", "games", "lifestyle", "photo-video", "social", "utilities", "other"]
OTHER_PLATFORM = re.compile(r"tvos|macos|watchos|visionos|xros|simulator", re.I)


class StoreError(Exception):
    pass


# --- GitHub -----------------------------------------------------------------

def run(*command):
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode:
        raise StoreError(f"{' '.join(command[:4])}: {result.stderr.strip()[:300]}")
    return result.stdout


def api(path):
    return json.loads(run("gh", "api", path))


def list_releases(repo):
    releases = [r for r in api(f"repos/{repo}/releases?per_page=100") if not r["draft"]]
    return sorted(releases, key=lambda r: r["published_at"], reverse=True)


def ipa_asset(release, pattern=None):
    for asset in release["assets"]:
        name = asset["name"]
        if asset["state"] != "uploaded" or not name.lower().endswith(".ipa"):
            continue
        if re.search(pattern, name) if pattern else not OTHER_PLATFORM.search(name):
            return asset
    return None


def pick_releases(releases, pattern=None):
    """Return the newest KEEP (release, asset) pairs of each channel."""
    picked = {False: [], True: []}
    for release in releases:
        asset = ipa_asset(release, pattern)
        if asset and len(picked[release["prerelease"]]) < KEEP:
            picked[release["prerelease"]].append((release, asset))
    return picked[False] + picked[True]


def is_rolling(tag):
    """Tell whether the tag moves with the code. An empty tag stands for the default branch."""
    # ponytail: a tag without digits ("nightly", "latest") is taken as overwritten in place.
    # Add a per-app setting in apps.toml if an upstream reuses a numbered tag.
    return not re.search(r"\d", tag)


# --- IPA --------------------------------------------------------------------

def read_entitlements(binary):
    keys = set()
    for match in re.finditer(rb"\xfa\xde\x71\x71(.{4})", binary, re.S):
        length = struct.unpack(">I", match.group(1))[0]
        try:
            keys |= set(plistlib.loads(binary[match.start() + 8:match.start() + length]))
        except Exception:  # the magic bytes also occur outside a signature
            continue
    return keys


def inspect_ipa(path):
    """Read the values that SideStore compares with the source before installing."""
    with zipfile.ZipFile(path) as ipa:
        names = ipa.namelist()
        plists = [n for n in names if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", n)]
        if len(plists) != 1:
            raise StoreError(f"expected one app in the IPA, found {len(plists)}")
        root = plists[0][:-len("Info.plist")]
        main = plistlib.loads(ipa.read(plists[0]))
        extensions = [n for n in names
                      if re.fullmatch(re.escape(root) + r"(PlugIns|Extensions)/[^/]+\.appex/Info\.plist", n)]
        privacy, entitlements = {}, set()
        for name in [*extensions, plists[0]]:
            info = plistlib.loads(ipa.read(name))
            # SideStore rejects the whole source when a privacy key has no description.
            privacy |= {k: v for k, v in info.items()
                        if k.endswith("UsageDescription") and isinstance(v, str) and v.strip()}
            executable = name[:-len("Info.plist")] + info.get("CFBundleExecutable", "")
            if executable in names:
                entitlements |= read_entitlements(ipa.read(executable))
    bundle, version = main.get("CFBundleIdentifier", ""), main.get("CFBundleShortVersionString", "")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", bundle) or not version:
        raise StoreError("the IPA has no valid bundle identifier or version")
    return {
        "name": main.get("CFBundleDisplayName") or main.get("CFBundleName") or bundle,
        "bundle": bundle,
        "version": version,
        "build": main.get("CFBundleVersion"),
        "min_os": main.get("MinimumOSVersion"),
        "privacy": privacy,
        "entitlements": sorted(entitlements),
    }


def make_version(ipa, info, url, date, notes, upstream):
    digest = hashlib.sha256(ipa.read_bytes()).hexdigest()
    entry = {
        "version": info["version"],
        "buildVersion": info["build"],
        "date": date,
        "localizedDescription": notes,
        "downloadURL": url,
        "size": ipa.stat().st_size,
        "sha256": digest,
        "minOSVersion": info["min_os"],
        "upstream": upstream,
        "_info": info,
    }
    return {k: v for k, v in entry.items() if v is not None}


# --- Versions ---------------------------------------------------------------

def numbers(text):
    return [int(n) for n in re.findall(r"\d+", text or "")]


def version_key(version):
    base, _, suffix = version["version"].partition("-")  # 1.0-nightly.20260101 is older than 1.0.1
    return numbers(base), numbers(suffix), numbers(version.get("buildVersion")), version["date"]


def order(versions):
    """Drop repeated version+build pairs (the first one wins), then sort newest first."""
    unique = {}
    for v in versions:
        unique.setdefault((v["version"], v.get("buildVersion")), v)
    return sorted(unique.values(), key=version_key, reverse=True)[:KEEP]


def channels(versions):
    """Map versions to source fields: SideStore reads releaseChannels, LiveContainer reads versions."""
    stable = order(v for v in versions if not v["upstream"]["prerelease"])
    beta = order(v for v in versions if v["upstream"]["prerelease"])
    if stable and beta:
        return {"versions": stable, "releaseChannels": [
            {"track": "stable", "releases": stable}, {"track": "nightly", "releases": beta}]}
    return {"versions": stable or beta}


def all_versions(app):
    tracks = [t["releases"] for t in app.get("releaseChannels", [])] or [app.get("versions", [])]
    return [v for track in tracks for v in track]


def is_hosted(version):
    return version["downloadURL"].startswith(f"https://github.com/{SELF}/releases/")


# --- Source generation ------------------------------------------------------

def load_config():
    return tomllib.loads(CONFIG.read_text()).get("app", [])


def load_json(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def save_json(path, value):
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def host(repo, ipa, info, dry_run):
    """Upload an IPA to this repository's release for the app and return its URL."""
    tag = slug(repo)
    digest = hashlib.sha256(ipa.read_bytes()).hexdigest()
    label = re.sub(r"[^A-Za-z0-9._-]", "_", f"{info['version']}-{info['build']}")
    target = ipa.with_name(f"{repo.split('/')[1]}-{label}-{digest[:7]}.ipa")
    if not dry_run:
        ipa.rename(target)
        try:
            run("gh", "release", "view", tag, "-R", SELF)
        except StoreError:
            run("gh", "release", "create", tag, "-R", SELF, "--latest=false", "--title", repo, "--notes",
                f"Unmodified nightly copies or unsigned builds of https://github.com/{repo}. "
                "The exact source of each file is recorded under upstream in apps.json.")
        run("gh", "release", "upload", tag, str(target), "-R", SELF, "--clobber")
        target.rename(ipa)
    return f"https://github.com/{SELF}/releases/download/{tag}/{target.name}"


def slug(repo):
    return repo.replace("/", ".")


def icon_url(repo, tree=None):
    """Return the largest icon of the best kind in the repository, or the owner's avatar."""
    tree = tree or api(f"repos/{repo}/git/trees/HEAD?recursive=1")["tree"]
    owner, name = repo.split("/")
    for pattern in (r"AppIcon[^/]*\.appiconset/(?![^/]*mac)[^/]+\.png$",
                    r"(^|/)(app[-_ ]?)?(icon|logo)[-_ ]?\d*\.png$",
                    rf"(^|/){re.escape(name)}([-_ ]?(icon|logo))?\.png$"):
        icons = [f for f in tree if f["type"] == "blob" and re.search(pattern, f["path"], re.I)]
        if icons:
            # Prefer the main icon over alternates, and the light one over dark or tinted variants.
            path = max(icons, key=lambda f: ("/AppIcon.appiconset/" in f["path"],
                                             not re.search("dark|tinted", f["path"], re.I), f["size"]))["path"]
            return f"https://raw.githubusercontent.com/{repo}/HEAD/{quote(path)}"
    return f"https://github.com/{owner}.png"


def readme_intro(repo):
    """Return the first paragraph of prose in the README, without markup."""
    try:
        text = run("gh", "api", f"repos/{repo}/readme", "-H", "Accept: application/vnd.github.raw")
    except StoreError:
        return ""
    text = re.sub(r"(?s)```.*?```|<!--.*?-->|<(table|picture|details|h[1-6])\b.*?</\1>", "", text)
    for block in re.split(r"\n\s*\n", text):
        if re.match(r"\s*(#|\||[-*+] |\d+\. |---|===)|.*\n[-=]{3,}\s*$", block):
            continue  # heading, table, list or rule
        block = re.sub(r"!\[[^\]]*\](\([^)]*\)|\[[^\]]*\])", "", block)  # images and badges
        block = re.sub(r"\[([^\]]*)\](\([^)]*\)|\[[^\]]*\])", r"\1", block)  # keep the text of links
        block = re.sub(r"<[^>]+>|\*+|`|(?m:^\s*>\s?)|\[!\w+\]", "", block)
        block = html.unescape(" ".join(block.split()))
        if len(block) >= 25 and "·" not in block and " | " not in block:  # not a navigation line
            return block
    return ""


def update_app(app, previous, build, ipa, work, dry_run):
    """Return the source entry of one app, reusing every version that is already known."""
    repo = app["repo"]
    known = all_versions(previous)
    by_asset = {v["upstream"].get("asset"): v for v in known}
    fresh = []
    for release, asset in pick_releases(list_releases(repo), app.get("asset")):
        tag = release["tag_name"]
        upstream = {"tag": tag, "asset": asset["id"], "prerelease": release["prerelease"]}
        if asset["id"] in by_asset:
            version = by_asset[asset["id"]]
            fresh.append(version | {"upstream": version["upstream"] | upstream})
            continue
        path = work / "upstream.ipa"
        run("gh", "release", "download", tag, "-R", repo, "-p", asset["name"], "-O", str(path), "--clobber")
        info = inspect_ipa(path)
        rolling = is_rolling(tag)
        if rolling:  # the tag will move, so record which source this copy belongs to
            upstream["commit"] = api(f"repos/{repo}/commits/{quote(tag, safe='')}")["sha"]
        url = host(repo, path, info, dry_run) if rolling else asset["browser_download_url"]
        date = asset["updated_at"] if rolling else release["published_at"]
        notes = (release["body"] or "").strip()[:1000] or tag
        fresh.append(make_version(path, info, url, date, notes, upstream))
    if ipa:
        info = inspect_ipa(ipa)
        commit = api(f"repos/{repo}/commits/{build['sha']}")
        upstream = {"tag": build["tag"], "commit": build["sha"], "prerelease": build["prerelease"],
                    "built": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")}
        source = build["tag"] or "the default branch"
        notes = f"{'Nightly build. ' if build['suffix'] else ''}Built from {source} at commit {build['sha'][:7]}."
        fresh.append(make_version(ipa, info, host(repo, ipa, info, dry_run),
                                  commit["commit"]["committer"]["date"], notes, upstream))
    versions = fresh + [v for v in known if is_hosted(v)]
    if any(not v["upstream"]["prerelease"] for v in versions):
        # Nightly builds stop once there is a stable version, so the old ones would go stale.
        versions = [v for v in versions if "built" not in v["upstream"] or not is_rolling(v["upstream"]["tag"])]
    if not versions:
        raise StoreError("no IPA available yet")

    top = channels(versions)["versions"][0]
    info = top.get("_info")
    bundle = info["bundle"] if info else previous["bundleIdentifier"]
    if previous and previous["bundleIdentifier"] != bundle:
        raise StoreError(f"bundle identifier changed from {previous['bundleIdentifier']} to {bundle}")
    versions = [v for v in versions if v.get("_info", {"bundle": bundle})["bundle"] == bundle]
    versions = [{k: x for k, x in v.items() if k != "_info"} for v in versions]

    description = app.get("description") or api(f"repos/{repo}")["description"] or repo
    parts = [app.get("note"), description, f"Source code: https://github.com/{repo}"]
    entry = {
        "name": info["name"] if info else previous["name"],
        "bundleIdentifier": bundle,
        "developerName": repo.split("/")[0],
        "localizedDescription": "\n\n".join(p for p in parts if p),
        "iconURL": app.get("icon") or icon_url(repo),
        "category": app.get("category", "utilities"),
        **channels(versions),
        "appPermissions": {"entitlements": info["entitlements"], "privacy": info["privacy"]}
        if info else previous["appPermissions"],
        "upstream": repo,
    }
    return entry


def prune(old, new):
    """Delete hosted IPAs that neither the previous nor the new source links to.

    This goes through the releases, not the apps, so it also clears apps that left apps.toml.
    """
    used = {v["downloadURL"] for app in [*old, *new] for v in all_versions(app)}
    for release in api(f"repos/{SELF}/releases?per_page=100"):
        if release["author"]["login"] != "github-actions[bot]":
            continue  # made by hand
        tag, assets = release["tag_name"], release["assets"]
        unused = [a["name"] for a in assets if a["browser_download_url"] not in used]
        if len(unused) == len(assets):
            run("gh", "release", "delete", tag, "-R", SELF, "--yes", "--cleanup-tag")
            continue
        for name in unused:
            run("gh", "release", "delete-asset", tag, name, "-R", SELF, "--yes")


def sync(builds, built_dir, dry_run):
    old = load_json(OUTPUT, {}).get("apps", [])
    previous = {a["upstream"]: a for a in old}
    failed = load_json(FAILED, {})
    reported = set(failed)
    builds = {b["repo"]: b for b in builds}
    apps, errors, bundles = [], [], {}
    for app in load_config():
        repo = app["repo"]
        build = builds.get(repo)
        ipa = built_dir / f"{slug(repo)}.ipa" if build else None
        if build:
            failed.pop(repo, None)
            if not ipa.is_file():
                # Without the marker the build never ran (no runner was free): the next sync tries again.
                if ipa.with_suffix(".failed").exists():
                    failed[repo] = build["sha"]
                ipa = None
        try:
            with tempfile.TemporaryDirectory() as work:
                entry = update_app(app, previous.get(repo, {}), build, ipa, Path(work), dry_run)
            owner = bundles.setdefault(entry["bundleIdentifier"], repo)
            if owner != repo:
                raise StoreError(f"bundle identifier {entry['bundleIdentifier']} is already used by {owner}")
            apps.append(entry)
        except Exception as error:  # one broken upstream must not take the other apps down
            # A failed build turns the run red once, not on every sync until upstream changes.
            known = repo in reported and not build
            errors += [] if known else [repo]
            print(f"::{'warning' if known else 'error'}::{repo}: {error}")
            if ipa:
                failed[repo] = build["sha"]
            if repo in previous and previous[repo]["bundleIdentifier"] not in bundles:
                bundles[previous[repo]["bundleIdentifier"]] = repo
                apps.append(previous[repo])
    owner, name = SELF.split("/")
    source = {
        "name": "IPA Store",
        "identifier": f"io.github.{owner}.{name}",
        "subtitle": "Open source iOS apps, updated automatically",
        "description": "Tracks the latest IPA of each app and builds it from source when upstream publishes none.",
        "iconURL": f"https://github.com/{owner}.png",
        "website": f"https://github.com/{SELF}",
        "apps": apps,
        "news": [],
    }
    if dry_run:  # hosted URLs do not exist yet, so never write them to the published file
        print(json.dumps(source, indent=2, ensure_ascii=False))
        return
    save_json(OUTPUT, source)
    save_json(FAILED, failed)
    prune(old, apps)
    set_output("errors", len(errors))


# --- Builds -----------------------------------------------------------------

def newest_tag(repo):
    refs = run("git", "ls-remote", "--tags", "--refs", "--sort=-v:refname", f"https://github.com/{repo}")
    return refs.split("\n")[0].partition("refs/tags/")[2]


def build_target(app, previous, failed, retry, now):
    """Return the commit to build, or None when upstream ships IPAs or nothing changed."""
    repo = app["repo"]
    releases = list_releases(repo)
    if pick_releases(releases, app.get("asset")):
        return None
    tag = releases[0]["tag_name"] if releases else newest_tag(repo)
    sha = api(f"repos/{repo}/commits/{quote(tag or 'HEAD', safe='')}")["sha"]
    built = [v["upstream"] for v in all_versions(previous) if "built" in v["upstream"]]
    if any(b["commit"] == sha for b in built) or (failed.get(repo) == sha and not retry):
        return None
    nightly = is_rolling(tag)
    day_ago = now - dt.timedelta(days=1)
    if nightly and any(dt.datetime.fromisoformat(b["built"]) > day_ago for b in built):
        return None
    return {"repo": repo, "slug": slug(repo), "tag": tag, "sha": sha,
            "prerelease": nightly or (bool(releases) and releases[0]["prerelease"]),
            "suffix": f"nightly.{now:%Y%m%d}" if nightly else ""}


def plan(retry):
    previous = {a["upstream"]: a for a in load_json(OUTPUT, {}).get("apps", [])}
    failed = load_json(FAILED, {})
    builds = []
    for app in load_config():
        try:
            target = build_target(app, previous.get(app["repo"], {}), failed, retry, dt.datetime.now(dt.UTC))
        except StoreError as error:  # sync reports the same upstream again and fails the run
            print(f"::warning::{app['repo']}: {error}")
            continue
        if target:
            builds.append(target)
    set_output("builds", json.dumps(builds))


def set_output(name, value):
    print(f"{name}={value}")
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a") as output:
            output.write(f"{name}={value}\n")


# --- Requests ---------------------------------------------------------------

def parse_repo(text):
    match = re.search(rf"github\.com/({REPO})", text)
    return match.group(1).removesuffix(".git").rstrip(".") if match else None


def code(value):
    """Quote untrusted text so that it cannot mention people or inject markup."""
    return "`" + re.sub(r"[`\r\n]", " ", str(value))[:200] + "`"


def parse_form(body):
    """Return the answers of the issue form by label. GitHub writes _No response_ for an empty one."""
    fields = re.findall(r"### (.+?)\n\n(.*?)(?=\n\n### |\Z)", body.replace("\r\n", "\n"), re.S)
    return {label: value.strip() for label, value in fields if value.strip() != "_No response_"}


def one_line(text, limit=300):
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def config_block(app):
    # A JSON string is a valid TOML string because one_line removed the control characters.
    return "[[app]]\n" + "\n".join(f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in app.items())


def suggest_config(repo, description, form, tree):
    """Fill in the optional keys from the form, the README and the repository files."""
    app = {"repo": repo}
    note = one_line(form.get("Note", "") or readme_intro(repo))
    known = one_line(description or "").lower()
    if note and note.lower() not in known and not (known and known in note.lower()):
        app["note"] = note
    app["icon"] = icon_url(repo, tree)
    if form.get("Category") in CATEGORIES:
        app["category"] = form["Category"]
    return app


def check(body):
    """Return the comment for a request. An acceptable one starts with the lines /approve adds to apps.toml."""
    repo = parse_repo(body)
    if not repo:
        return "No GitHub repository link found. Please open a new request."
    try:
        details = api(f"repos/{repo}")
    except StoreError:
        return f"{code(repo)} does not exist or is not public. Please open a new request."
    repo = details["full_name"]
    if details["private"]:
        return f"{code(repo)} is not public."
    if repo.lower() in (app["repo"].lower() for app in load_config()):
        return f"{code(repo)} is already in the store."

    lines = [f"- Repository: {code(repo)}", f"- License: {code((details['license'] or {}).get('spdx_id', 'none'))}"]
    picked = pick_releases(list_releases(repo))
    tree = api(f"repos/{repo}/git/trees/HEAD?recursive=1")["tree"]
    if picked:
        release, asset = picked[0]
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "check.ipa"
            run("gh", "release", "download", release["tag_name"], "-R", repo, "-p", asset["name"], "-O", str(path))
            try:
                info = inspect_ipa(path)
            except (StoreError, zipfile.BadZipFile) as error:
                return f"The IPA {code(asset['name'])} cannot be read: {code(error)}"
        for app in load_json(OUTPUT, {}).get("apps", []):
            if app["bundleIdentifier"] == info["bundle"]:
                return f"Bundle identifier {code(info['bundle'])} is already used by {code(app['upstream'])}."
        lines += [f"- IPA: {code(asset['name'])} from release {code(release['tag_name'])}",
                  f"- App: {code(info['name'])} {code(info['version'])}, iOS {code(info['min_os'])}+",
                  f"- Bundle identifier: {code(info['bundle'])}"]
        others = [a["name"] for a in release["assets"] if a["name"].lower().endswith(".ipa") and a != asset]
        if others:
            lines.append(f"- Other IPAs in the release: {code(', '.join(others))}. "
                         "Set `asset` in `apps.toml` to use one of them.")
    else:
        projects = [f["path"] for f in tree
                    if re.search(r"\.xcodeproj/project\.(pbxproj|xcproj)$|(^|/)project\.yml$", f["path"])]
        lines.append(f"- IPA: none published, it will be built from {code(projects[0])}" if projects else
                     f"- IPA: none published and no Xcode project found. "
                     f"Add `builds/{slug(repo)}.sh` before approving.")
    app = suggest_config(repo, details["description"], parse_form(body), tree)
    return "\n".join(["```toml", config_block(app), "```", f'<img src="{app["icon"]}" width="64" alt="Icon">', "",
                      *lines, "", "The owner can edit the block above, then accept it with `/approve`."])


def add(comment):
    match = re.match(r"```toml\n(.*?)\n```", comment.replace("\r\n", "\n"), re.S)
    apps = tomllib.loads(match.group(1)).get("app", []) if match else []
    if len(apps) != 1 or not re.fullmatch(REPO, apps[0].get("repo", "")):
        raise StoreError("the first bot comment does not contain an accepted app")
    app, repo = apps[0], apps[0]["repo"]
    if repo.lower() not in (app["repo"].lower() for app in load_config()):
        with CONFIG.open("a") as config:
            config.write(f"\n{config_block(app)}\n")
    set_output("repo", repo)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["plan", "sync", "check", "add"])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--retry", action="store_true", help="build again a commit that failed before")
    parser.add_argument("--builds", type=json.loads, default=[], help="output of plan")
    parser.add_argument("--built", type=Path, default=Path("built"), help="directory with the build artifacts")
    args = parser.parse_args()
    if args.command == "plan":
        plan(args.retry)
    elif args.command == "sync":
        sync(args.builds, args.built, args.dry_run)
    elif args.command == "check":
        print(check(os.environ["ISSUE_BODY"]))
    else:
        add(sys.stdin.read())


if __name__ == "__main__":
    main()
