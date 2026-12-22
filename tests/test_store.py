import contextlib
import io
import plistlib
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import store  # noqa: E402


def version(number, build="1", prerelease=False, url="https://example.com/a.ipa", **upstream):
    return {"version": number, "buildVersion": build, "date": "2026-01-01T00:00:00Z", "downloadURL": url,
            "upstream": {"prerelease": prerelease, **upstream}}


def release(tag, prerelease=False, *assets):
    return {"tag_name": tag, "prerelease": prerelease, "body": "",
            "assets": [{"name": name, "state": "uploaded", "id": name} for name in assets]}


def make_ipa(path, bundle="com.example.app", **extra):
    entitlements = plistlib.dumps({"com.apple.security.application-groups": ["group.x"]})
    with zipfile.ZipFile(path, "w") as ipa:
        ipa.writestr("Payload/App.app/Info.plist", plistlib.dumps({
            "CFBundleIdentifier": bundle, "CFBundleShortVersionString": "1.2.0", "CFBundleVersion": "7",
            "CFBundleName": "App", "CFBundleExecutable": "App", "MinimumOSVersion": "16.0",
            "NSCameraUsageDescription": "Scan codes", "NSMicrophoneUsageDescription": " ", **extra}))
        ipa.writestr("Payload/App.app/App", b"code\xfa\xde\x71\x71" + struct.pack(">I", len(entitlements) + 8)
                     + entitlements + b"tail")


class StoreTest(unittest.TestCase):
    def setUp(self):  # Actions would show the printed ::error:: lines as real errors
        output = contextlib.redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def test_inspect_ipa(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "a.ipa"
            make_ipa(path)
            info = store.inspect_ipa(path)
        self.assertEqual((info["bundle"], info["version"], info["build"], info["min_os"]),
                         ("com.example.app", "1.2.0", "7", "16.0"))
        self.assertEqual(info["privacy"], {"NSCameraUsageDescription": "Scan codes"})  # blank text is dropped
        self.assertEqual(info["entitlements"], ["com.apple.security.application-groups"])

    def test_order_is_numeric_unique_and_limited(self):
        versions = [version("1.9.0"), version("1.10.0"), version("1.10.0", url="old"), version("0.1.0", "9"),
                    version("0.1.0", "114"), version("0.0.1"), version("0.0.2")]
        ordered = store.order(versions)
        self.assertEqual([(v["version"], v["buildVersion"]) for v in ordered],
                         [("1.10.0", "1"), ("1.9.0", "1"), ("0.1.0", "114"), ("0.1.0", "9"), ("0.0.2", "1")])
        self.assertNotEqual(ordered[0]["downloadURL"], "old")

    def test_order_compares_the_base_version_before_the_suffix(self):
        names = ["1.0-nightly.20260102", "1.0.1-nightly.20260101", "1.0-nightly.20260103"]
        self.assertEqual([v["version"] for v in store.order(map(version, names))], [names[1], names[2], names[0]])

    def test_channels(self):
        both = store.channels([version("2.0.0", prerelease=True), version("1.0.0")])
        self.assertEqual([v["version"] for v in both["versions"]], ["1.0.0"])
        self.assertEqual([t["track"] for t in both["releaseChannels"]], ["stable", "nightly"])
        only_beta = store.channels([version("2.0.0", prerelease=True)])
        self.assertEqual([v["version"] for v in only_beta["versions"]], ["2.0.0"])
        self.assertNotIn("releaseChannels", only_beta)

    def test_pick_releases_skips_other_platforms_and_empty_releases(self):
        picked = store.pick_releases([release("3"), release("2", False, "App-tvOS.ipa", "App.ipa"),
                                      release("1b", True, "App.IPA")])
        self.assertEqual([(r["tag_name"], a["name"]) for r, a in picked], [("2", "App.ipa"), ("1b", "App.IPA")])

    def test_parse_repo(self):
        for text, expected in {"### GitHub repository\n\nhttps://github.com/a-b/c.d": "a-b/c.d",
                               "https://github.com/a/b.git": "a/b", "https://github.com/a/b/releases": "a/b",
                               "https://gitlab.com/a/b": None, "https://github.com/a/$(id)": None}.items():
            self.assertEqual(store.parse_repo(text), expected, text)

    def test_add_writes_the_block_at_the_start_of_the_comment(self):
        def comment(repo):
            return f'```toml\n[[app]]\nrepo = "{repo}"\nnote = "x"\n```\nrest'

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "apps.toml"
            config.write_text('[[app]]\nrepo = "a/b"\n')
            with mock.patch.object(store, "CONFIG", config):
                for refused in ("text\n" + comment("c/d"), comment("not a repo"), "already in the store", ""):
                    with self.assertRaises(store.StoreError):
                        store.add(refused)
                store.add(comment("c/d").replace("\n", "\r\n"))
                store.add(comment("C/D"))
                self.assertEqual(store.load_config(), [{"repo": "a/b"}, {"repo": "c/d", "note": "x"}])

    def test_suggested_config_survives_hostile_answers(self):
        form = store.parse_form("### GitHub repository\r\n\r\nhttps://github.com/a/b\r\n\r\n### Category\r\n\r\ngames"
                                '\r\n\r\n### Note\r\n\r\nSay "hi" \\ 你好\x7f 🎮\r\n```\r\n[[app]]\r\nrepo = "x/y"')
        app = store.suggest_config("a/b", "", form, [{"type": "blob", "path": "logo.png", "size": 1}])
        self.assertEqual(app, {"repo": "a/b", "note": 'Say "hi" \\ 你好 🎮 ``` [[app]] repo = "x/y"', "category": "games",
                               "icon": "https://raw.githubusercontent.com/a/b/HEAD/logo.png"})
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "apps.toml"
            config.write_text("")
            with mock.patch.object(store, "CONFIG", config):
                store.add(f"```toml\n{store.config_block(app)}\n```\nrest")
                self.assertEqual(store.load_config(), [app])

    def test_empty_answers_fall_back_to_the_readme(self):
        readme = ("<h1>App</h1>\n\n[![Badge](a)](b)\n\n# Title\n\n- a list that is long enough to count\n\n"
                  "> **App** is a [small](https://x) tool that &amp; does things.\n")
        form = store.parse_form("### Category\n\n_No response_\n\n### Note\n\n_No response_")
        self.assertEqual(form, {})
        with mock.patch.object(store, "run", return_value=readme):
            app = store.suggest_config("a/b", "An app", form, [{"type": "blob", "path": "x", "size": 1}])
            self.assertEqual(app, {"repo": "a/b", "note": "App is a small tool that & does things.",
                                   "icon": "https://github.com/a.png"})
            self.assertNotIn("note", store.suggest_config("a/b", "is a small tool", form, [{"type": "tree"}]))

    def test_icon_prefers_the_main_light_icon(self):
        paths = ["A.xcassets/AppIconAlternate.appiconset/a.png", "A.xcassets/AppIcon.appiconset/Dark.png",
                 "A.xcassets/AppIcon.appiconset/Light.png", "A.xcassets/AppIcon.appiconset/Mac.png", "docs/icon.png"]
        tree = [{"type": "blob", "path": p, "size": 100 - i if "Light" not in p else 1} for i, p in enumerate(paths)]
        self.assertTrue(store.icon_url("a/b", tree).endswith("/AppIcon.appiconset/Light.png"))
        self.assertTrue(store.icon_url("a/b", tree[-1:]).endswith("/docs/icon.png"))

    def test_untrusted_text_cannot_leave_the_code_span(self):
        self.assertEqual(store.code("`@owner\n# x"), "` @owner # x`")

    def test_build_target(self):
        now = datetime(2026, 1, 2, tzinfo=UTC)
        app = {"repo": "a/b"}

        def target(releases, versions=(), failed=None, retry=False, tag=""):
            with mock.patch.object(store, "list_releases", return_value=releases), \
                    mock.patch.object(store, "newest_tag", return_value=tag), \
                    mock.patch.object(store, "api", return_value={"sha": "abc"}):
                return store.build_target(app, {"versions": list(versions)}, failed or {}, retry, now)

        self.assertIsNone(target([release("1", False, "App.ipa")]))
        self.assertEqual(target([release("v1")])["tag"], "v1")
        self.assertEqual((target([], tag="v2")["tag"], target([], tag="v2")["suffix"]), ("v2", ""))
        for releases, tag, prerelease, suffix in [
                ([release("v1")], "v1", False, ""), ([release("v2b", True)], "v2b", True, ""),
                ([release("nightly", True)], "nightly", True, "nightly.20260102"), ([], "", True, "nightly.20260102")]:
            build = target(releases)
            self.assertEqual((build["tag"], build["prerelease"], build["suffix"]), (tag, prerelease, suffix))
        self.assertIsNone(target([release("v1")], [version("1", commit="abc", built="2025-01-01T00:00:00+00:00")]))
        self.assertIsNone(target([release("v1")], failed={"a/b": "abc"}))
        self.assertIsNotNone(target([release("v1")], failed={"a/b": "abc"}, retry=True))
        # Without a tag the default branch is built at most once a day.
        self.assertIsNone(target([], [version("1", commit="old", built="2026-01-01T12:00:00+00:00")]))
        self.assertIsNotNone(target([], [version("1", commit="old", built="2025-12-31T12:00:00+00:00")]))

    def test_default_branch_builds_are_nightly_until_a_stable_version_exists(self):
        hosted = f"https://github.com/{store.SELF}/releases/download/a.b/"
        commit = {"commit": {"committer": {"date": "2026-01-02T00:00:00Z"}}, "description": "App"}

        def update(previous, build):
            with tempfile.TemporaryDirectory() as directory:
                ipa = Path(directory) / "a.b.ipa"
                make_ipa(ipa, CFBundleShortVersionString=build["version"])
                build |= {"suffix": "" if build["tag"] else "nightly", "prerelease": not build["tag"]}
                with mock.patch.object(store, "list_releases", return_value=[]), \
                        mock.patch.object(store, "api", return_value=commit), \
                        mock.patch.object(store, "icon_url", return_value="icon"), \
                        mock.patch.object(store, "host", return_value=hosted + build["sha"]):
                    return store.update_app({"repo": "a/b"}, previous, build, ipa, Path(directory), False)

        nightly = update({}, {"tag": "", "sha": "one", "version": "1.0-nightly.20260101"})
        nightly = update(nightly, {"tag": "", "sha": "two", "version": "1.0-nightly.20260102"})
        self.assertEqual([v["version"] for v in nightly["versions"]], ["1.0-nightly.20260102", "1.0-nightly.20260101"])
        self.assertTrue(all(v["upstream"]["prerelease"] for v in nightly["versions"]))
        self.assertIn("Nightly build", nightly["versions"][0]["localizedDescription"])
        stable = update(nightly, {"tag": "v1.1", "sha": "three", "version": "1.1"})
        self.assertEqual([v["version"] for v in store.all_versions(stable)], ["1.1"])

    def test_build_script_adds_the_version_suffix(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_ipa(root / "made.ipa")
            (root / "custom.sh").write_text(f'cp "{root}/made.ipa" "$1"\n')
            script = Path(store.__file__).with_name("build.sh")
            for suffix, expected in {"nightly.20260102": "1.2.0-nightly.20260102", "": "1.2.0"}.items():
                subprocess.run(["bash", script, root / "out.ipa", root / "custom.sh"], check=True,
                               env={"PATH": "/usr/local/bin:/usr/bin:/bin", "VERSION_SUFFIX": suffix})
                info = store.inspect_ipa(root / "out.ipa")
                self.assertEqual((info["version"], info["build"], info["entitlements"]),
                                 (expected, "7", ["com.apple.security.application-groups"]))

    def test_prune(self):
        base = f"https://github.com/{store.SELF}/releases/download/"

        def hosted(tag, author, *names):
            return {"tag_name": tag, "author": {"login": author},
                    "assets": [{"name": n, "browser_download_url": f"{base}{tag}/{n}"} for n in names]}

        bot = "github-actions[bot]"
        releases = [hosted("a.b", bot, "old", "previous", "new"), hosted("gone.app", bot, "x"),
                    hosted("manual", "someone", "y")]
        old = [{"versions": [version("1", url=base + "a.b/previous")]}]
        new = [{"versions": [version("2", url=base + "a.b/new")]}]
        with mock.patch.object(store, "api", return_value=releases), mock.patch.object(store, "run") as run:
            store.prune(old, new)
        self.assertEqual([call.args[1:5] for call in run.call_args_list],
                         [("release", "delete-asset", "a.b", "old"), ("release", "delete", "gone.app", "-R")])

    def test_sync_keeps_the_last_good_entry_of_a_broken_app(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.toml").write_text('[[app]]\nrepo = "a/a"\n[[app]]\nrepo = "b/b"\n[[app]]\nrepo = "c/c"\n'
                                           '[[app]]\nrepo = "d/d"\n')
            old = {"bundleIdentifier": "old.a", "upstream": "a/a", "versions": [version("1.0.0")]}
            store.save_json(root / "apps.json", {"apps": [old]})

            (root / "b.b.ipa").touch()
            (root / "c.c.failed").touch()  # d/d has neither file: its build found no runner
            ipas = {}

            def update(app, _previous, _build, ipa, *_):
                ipas[app["repo"]] = ipa
                if app["repo"] == "a/a":
                    raise store.StoreError("upstream is down")
                return {"bundleIdentifier": "same.id", "upstream": app["repo"], "versions": [version("1.0.0")]}

            with mock.patch.multiple(store, CONFIG=root / "apps.toml", OUTPUT=root / "apps.json",
                                     FAILED=root / "failed.json", update_app=update, prune=mock.DEFAULT):
                store.sync([{"repo": f"{name}/{name}", "sha": f"sha-{name}"} for name in "bcd"], root, dry_run=False)
            self.assertEqual(ipas, {"a/a": None, "b/b": root / "b.b.ipa", "c/c": None, "d/d": None})
            apps = store.load_json(root / "apps.json", {})["apps"]
            # a/a keeps its entry; c/c and d/d are dropped because b/b already owns the bundle identifier.
            self.assertEqual([app["upstream"] for app in apps], ["a/a", "b/b"])
            self.assertEqual(store.load_json(root / "failed.json", {}), {"c/c": "sha-c"})


if __name__ == "__main__":
    unittest.main()
