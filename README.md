# IPA Store

An app source for [SideStore](https://sidestore.io) and [LiveContainer](https://github.com/LiveContainer/LiveContainer). It checks every app for a new IPA every six hours and builds the app from source when upstream publishes none.

## Add the source

Source URL:

```
https://0ekk.github.io/ipa-store/apps.json
```

Or paste one of these into Safari on the device:

```
sidestore://source?url=https%3A%2F%2F0ekk.github.io%2Fipa-store%2Fapps.json
livecontainer://source?url=https%3A%2F%2F0ekk.github.io%2Fipa-store%2Fapps.json
```

SideStore offers stable versions. To also get pre-releases, turn on beta updates in the SideStore settings and choose the `nightly` track; the switch applies to every source. LiveContainer shows stable versions only.

The source contains an 18+ app (HentaiPark).

## Add an app

**Anyone:** open an [Add an app](https://github.com/0ekk/ipa-store/issues/new?template=add-app.yml) issue with a GitHub repository link. The category and a note are optional. A bot replies with the lines it would add to `apps.toml`: the icon comes from the repository, and an empty note is filled from the introduction of the README. The owner can edit that comment and then accept it with `/approve`.

**Owner:** add two lines to [`apps.toml`](apps.toml) and push.

```toml
[[app]]
repo = "owner/repo"
```

The name, version, bundle identifier, permissions and icon are read from the IPA and the repository. A note is added only for requests. The optional keys are listed at the top of `apps.toml`.

### Apps without an IPA

The newest release tag is built, then the newest tag, then the default branch (at most once a day). Builds of the default branch are marked as nightly: the version becomes, for example, `1.2.0-nightly.20260102`, and they belong to the `nightly` track. Xcode, XcodeGen and CocoaPods projects are detected. For anything else, add `builds/<owner>.<repo>.sh`: it runs in the checkout on a macOS runner and must write the IPA to `$1`.

A commit that fails to build is not tried again until upstream changes. When no macOS runner is free, the next sync tries again. To force a retry, run the Sync workflow with **retry**.

### Old versions

The source lists five versions per track. IPAs stored in this repository's releases are deleted once neither the current nor the previous source links to them. To remove an app, delete it from `apps.toml`: its files are deleted by the second sync after that.

## Development

```sh
python3 -m unittest discover tests
python3 scripts/store.py sync --dry-run
```

Needs Python 3.11+ and an authenticated `gh`. The design is described in [docs/plans](docs/plans/2026-12-22-ipa-store.md).

## Licenses

IPAs are linked from upstream releases. Unmodified copies of rolling builds, and apps built here, are stored in this repository's [releases](https://github.com/0ekk/ipa-store/releases). Every app keeps its own license; the source commit of each hosted file is recorded in `apps.json`.
