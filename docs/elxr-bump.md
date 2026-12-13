# eLxr bump dry run

Run **eLxr bump dry run** (`elxr-bump.yml`) to see what moving sdk, core, runner,
apps, codecs, kernels, llima and scheduler to an eLxr build would involve. Enter the
build, for example `3.1.0_develop_B3393`, and for an official build also the release,
for example `3.1.0`. It only reads: it opens no PR, merges nothing and creates no tag.

The run summary gives one of four answers:

| Answer | Meaning |
|---|---|
| Can start | Nothing stands in the way |
| Waiting for people | Devices need updating, or Tracker speed needs measuring |
| Cannot start | Something would break the bump, for example failing CI or a tag that already exists |
| Nothing to do | Every repository is on this build and tagged |

Below that it lists every manifest change, tag and package version in build order. The
`elxr-bump-plan` artifact holds the same as JSON (`status`). A red run means the plan
could not be made, for example because the build is not published.

It plans against `<platform>-prep`. The build order and the pins between repositories
are in [`policies/elxr-bump.json`](../policies/elxr-bump.json). The order is checked
against each repository's own `deps/manifest.json`, so a new dependency that the order
does not cover is reported.

The run first does the [device readiness](device-readiness.md) check, which waits while
a core PCIe test is using the host.

Run summaries in this repository are public. The plan shows versions, tags and whether
CI passes for the private repositories, but no source and no workflow names.
