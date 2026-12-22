import contextlib
import io
import plistlib
import struct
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

    def test_add_needs_the_marker_at_the_start(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "apps.toml"
            config.write_text('[[app]]\nrepo = "a/b"\n')
            with mock.patch.object(store, "CONFIG", config):
                for comment in ("text <!-- repo: c/d -->", '<!-- repo: c/d"\nx -->', ""):
                    with self.assertRaises(store.StoreError):
                        store.add(comment)
                store.add("<!-- repo: c/d -->\nrest")
                store.add("<!-- repo: C/D -->\nrest")
                self.assertEqual([app["repo"] for app in store.load_config()], ["a/b", "c/d"])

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
        self.assertEqual(target([], tag="v2")["tag"], "v2")
        self.assertIsNone(target([release("v1")], [version("1", commit="abc", built="2025-01-01T00:00:00+00:00")]))
        self.assertIsNone(target([release("v1")], failed={"a/b": "abc"}))
        self.assertIsNotNone(target([release("v1")], failed={"a/b": "abc"}, retry=True))
        # Without a tag the default branch is built at most once a day.
        self.assertIsNone(target([], [version("1", commit="old", built="2026-01-01T12:00:00+00:00")]))
        self.assertIsNotNone(target([], [version("1", commit="old", built="2025-12-31T12:00:00+00:00")]))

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
