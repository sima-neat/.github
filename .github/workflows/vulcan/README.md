# Vulcan Workflows

Use the Vulcan reusable build workflow when a repository needs to run a
Palette SDK build on an ephemeral AWS runner.

The workflow lives in this repository at:

```text
sima-neat/.github/.github/workflows/vulcan-build.yml
```

It requests a Vulcan runner, waits for the scaler to launch the matching EC2
Spot instance, checks out your repository, makes sure the SDK container is
running, and executes the build command you provide.

## Protected-Branch Failure Notifications

Use `vulcan-notify-slack.yml` from a small `workflow_run` listener when a
repository needs proactive Slack notification after its complete Vulcan CI
workflow fails. Keep the listener separate from `vulcan-build.yml`: the build
workflow cannot observe failures in caller-owned hygiene, publication,
hardware-test, or promotion jobs.

The listener workflow must exist on the caller repository's default branch.
This example reports actionable failures from `main` and `develop` while
ignoring successful and superseded/cancelled runs:

```yaml
name: Vulcan CI Slack Notification

on:
  workflow_run:
    workflows: ["Vulcan CI"]
    types: [completed]
    branches: [main, develop]

permissions:
  actions: read
  contents: read

jobs:
  notify-failure:
    if: >-
      ${{
        github.event.workflow_run.conclusion == 'failure' ||
        github.event.workflow_run.conclusion == 'timed_out' ||
        github.event.workflow_run.conclusion == 'action_required' ||
        github.event.workflow_run.conclusion == 'startup_failure' ||
        github.event.workflow_run.conclusion == 'stale'
      }}
    uses: sima-neat/.github/.github/workflows/vulcan-notify-slack.yml@main
    with:
      channel_id: ${{ vars.SLACK_VULCAN_EVENT_CHANNEL_ID }}
      run_id: ${{ github.event.workflow_run.id }}
      repository: ${{ github.event.workflow_run.repository.full_name }}
      workflow_name: ${{ github.event.workflow_run.name }}
      branch: ${{ github.event.workflow_run.head_branch }}
      head_sha: ${{ github.event.workflow_run.head_sha }}
      conclusion: ${{ github.event.workflow_run.conclusion }}
      run_attempt: ${{ github.event.workflow_run.run_attempt }}
      run_url: ${{ github.event.workflow_run.html_url }}
      actor: ${{ github.event.workflow_run.actor.login }}
      commit_message: ${{ github.event.workflow_run.head_commit.message || '' }}
    secrets:
      slack_bot_token: ${{ secrets.SLACK_BOT_TOKEN }}
```

Configure these settings for the caller repository or its organization:

- secret `SLACK_BOT_TOKEN`: bot token with `chat:write` permission;
- variable `SLACK_VULCAN_EVENT_CHANNEL_ID`: the Slack channel ID, not its
  display name.

Invite the bot to the target channel. The listener grants `actions: read` so
the shared notifier can include failed job names in the message. Pass only the
Slack bot token explicitly; do not use `secrets: inherit`.

## Versioned SDK Selection

Repositories that call `vulcan-resolve-config.yml` select a Palette SDK cache with
the `sdk` object in `deps/manifest.json`:

```json
{
  "platform-version": "2.1.3",
  "sdk": {
    "channel": "develop"
  }
}
```

The resolver combines the top-level platform version with the SDK channel into
`sdk-2.1.3-develop`. Supported channels are `develop` and `official`. If the
manifest has no SDK selector, the resolver uses the Terraform-managed
environment default.

For backward compatibility, `develop` without a top-level platform version
continues to resolve to `sdk-develop`. Legacy `main` and numeric `sdk.channel`
values resolve to `sdk-latest` and `sdk-{value}` during migration.

## Minimal Caller

Add a workflow like this to the repository that needs to build on Vulcan:

```yaml
name: build

on:
  workflow_dispatch:

permissions:
  contents: read
  packages: read

jobs:
  build:
    uses: sima-neat/.github/.github/workflows/vulcan-build.yml@main
    with:
      sdk_cache: sdk-latest
      capacity: default
      build_command: ./build.sh --all --clean
```

## Common Caller With Inputs

This form lets you choose the Vulcan environment, SDK cache snapshot, and runner
size at dispatch time:

```yaml
name: build

on:
  workflow_dispatch:
    inputs:
      vulcan_env:
        description: Vulcan environment override. Empty uses vars.VULCAN_ENV, then dev.
        required: false
        default: ""
        type: string
      sdk_cache:
        description: SDK cache label.
        required: true
        default: sdk-latest
        type: string
      capacity:
        description: Vulcan capacity label.
        required: true
        default: default
        type: choice
        options:
          - cheaper
          - cheap
          - default
          - expensive
          - most-expensive

permissions:
  contents: read
  packages: read

jobs:
  build:
    uses: sima-neat/.github/.github/workflows/vulcan-build.yml@main
    with:
      vulcan_env: ${{ inputs.vulcan_env }}
      sdk_cache: ${{ inputs.sdk_cache }}
      capacity: ${{ inputs.capacity }}
      working_directory: .
      build_command: ./build.sh --all --clean
```

## Inputs

| Input | Default | Description |
| --- | --- | --- |
| `vulcan_env` | empty | Vulcan environment override. Empty uses the caller repository or organization `VULCAN_ENV` variable, then `dev`. |
| `sdk_cache` | `sdk-latest` | SDK cache snapshot label requested from Vulcan, such as `sdk-latest` or `sdk-2.1`. |
| `runner_profile` | `sdk` | Runner environment: `sdk`, `ros2`, `model-compiler`, `ubuntu`, or `gpu`. |
| `architecture` | `arm64` | Runner architecture. The ROS2 profile currently supports only `arm64`, and the GPU profile only `amd64`. |
| `cache` | empty | Profile cache label. Use `ros2-latest` for the ROS2 profile. |
| `capacity` | `default` | Runner size hint. Supported aliases are `cheaper`, `cheap`, `default`, `moderate`, `expensive`, and `most-expensive`. |
| `working_directory` | `.` | Directory in the checked-out repository where commands run. |
| `build_command` | `./build.sh --all --clean` | Main build command. |
| `pre_build_command` | empty | Optional command to run before `build_command`. |
| `post_build_command` | empty | Optional command to run after `build_command`. |
| `ensure_sdk_container` | `true` | Runs `sima-cli sdk setup` before the build. |
| `sdk_setup_args` | `-y -n --no-model-sdk --no-insight` | Arguments passed to `sima-cli sdk setup`. |
| `ensure_ros2_container` | `true` | Starts the cached ROS2 SDK image and executes build commands in it for the ROS2 profile. |
| `ros2_image` | `ghcr.io/sima-vertical-solutions/ros2-sdk:latest` | Exact local image tag expected in the selected ROS2 snapshot. The workflow never pulls it. |
| `fetch_depth` | `1` | Checkout fetch depth. Use `0` when versioning depends on tags or full history. |
| `checkout_submodules` | `recursive` | Value passed to `actions/checkout` for submodule fetching. |

## Release Branches And Draft Releases

Use `vulcan-release.yml` for manually managed release lines that branch from
`main` and publish patch tags from the release branch.

The workflow creates or reuses `release-<release_line>`, creates an annotated
`v<tag>` tag at the release branch HEAD, and creates a draft GitHub release.

Example caller:

```yaml
name: release

on:
  workflow_dispatch:
    inputs:
      release_line:
        description: Minor release line, for example 2.1
        required: true
        type: string
      tag:
        description: Patch release version without v prefix, for example 2.1.2
        required: true
        type: string
      tag_exists_behavior:
        description: Use move only for draft release correction.
        required: false
        default: fail
        type: choice
        options:
          - fail
          - move

permissions:
  contents: write

jobs:
  release:
    uses: sima-neat/.github/.github/workflows/vulcan-release.yml@main
    with:
      release_line: ${{ inputs.release_line }}
      tag: ${{ inputs.tag }}
      source_branch: main
      tag_exists_behavior: ${{ inputs.tag_exists_behavior }}
```

Common inputs:

| Input | Default | Description |
| --- | --- | --- |
| `release_line` | required | Minor release line such as `2.1`; the workflow uses `release-2.1`. |
| `tag` | required | Patch release version without `v`, such as `2.1.2`; must match the release line. |
| `source_branch` | `main` | Source branch used only when creating a new release branch. |
| `branch_exists_behavior` | `reuse` | One of `reuse`, `fail`, or `update_from_source`. |
| `tag_exists_behavior` | `fail` | One of `fail` or `move`; moving is refused if the GitHub release is already published. |
| `release_notes_mode` | `generated` | One of `generated`, `empty`, or `from_file`. |
| `release_notes_file` | empty | File path used when `release_notes_mode` is `from_file`. |
| `prerelease` | `false` | Marks the draft release as a prerelease. |
| `latest` | `true` | Controls GitHub's latest-release marker. |
| `dry_run` | `false` | Resolves and prints actions without pushing branches, tags, or releases. |

## Capacity Labels

| Label | EC2 instance type |
| --- | --- |
| `cheaper` | `c7g.xlarge` |
| `cheap` | `c7g.2xlarge` |
| `default` | `c7g.4xlarge` |
| `expensive` | `c7g.8xlarge` |
| `most-expensive` | `c7g.16xlarge` |

Use `default` for normal SDK builds. Use `cheaper` for smoke tests and small
jobs. Use larger labels only for builds that need the cores or memory.

## Environment Selection

Set an organization-level `VULCAN_ENV=dev` variable during rollout. Individual
repositories can override that variable, or a manually dispatched workflow can
pass `vulcan_env`.

The reusable workflow turns the environment into a runner label:

```text
vulcan-dev
vulcan-staging
vulcan-production
```

Each Vulcan environment should map to its own AWS account, scaler Lambda,
secrets, cache snapshots, IAM roles, and concurrency limits.

## What Happens During A Build

1. Your repository calls `sima-neat/.github/.github/workflows/vulcan-build.yml@main`.
2. GitHub queues a job with labels like `vulcan-dev`, `sdk-build`,
   `sdk-latest`, and `default`.
3. The Vulcan scaler sees the queued job and launches a matching EC2 Spot
   runner.
4. The runner mounts the requested SDK cache snapshot and registers with
   GitHub.
5. The reusable workflow checks out your repository and runs your build command.
6. The runner exits after one job, deregisters, terminates the EC2 instance, and
   deletes the attached cache volume.

## AWS Access From The Build

The reusable build workflow does not request GitHub OIDC and does not publish
artifacts by default. Keep AWS writes in the publish workflows below so build
jobs and publish jobs stay separated.

## Publish Artifacts

Use `vulcan-publish-artifacts.yml` after a build job uploads GitHub Actions
artifacts. The workflow downloads those artifacts, assumes the Vulcan artifact
publisher role through GitHub OIDC, uploads files to S3, and refreshes the
repository branch index.

Published files use this S3 layout:

```text
s3://<bucket>/<repo>/<branch>/<sha12>/<artifact_folder>/<artifact files>
s3://<bucket>/<repo>/<branch>/<sha12>/<artifact_folder>/manifest.json
s3://<bucket>/<repo>/branches.json
```

The repository folder is always derived from the caller repository name. The
branch folder is always derived from the current branch and URL-encoded so
branch names are reversible and do not collide. For example, `feature/foo`
becomes `feature%2Ffoo`.

Example caller:

```yaml
name: publish

on:
  workflow_dispatch:

permissions:
  contents: read
  actions: write
  id-token: write

jobs:
  publish:
    uses: sima-neat/.github/.github/workflows/vulcan-publish-artifacts.yml@main
    with:
      bucket: sima-neat-artifacts-dev
      role_to_assume: ${{ vars.ARTIFACT_PUBLISHER_ROLE_ARN }}
      environment_name: ${{ vars.VULCAN_ENV || 'dev' }}
      artifact_pattern: neat-build-*
      artifact_glob: "**/*"
      artifact_folder: artifacts
```

Common inputs:

| Input | Default | Description |
| --- | --- | --- |
| `bucket` | required | Vulcan artifact S3 bucket. |
| `role_to_assume` | required | AWS IAM role ARN for GitHub OIDC. |
| `aws_region` | `us-west-2` | AWS region for STS and S3. |
| `environment_name` | `dev` | GitHub environment used for variables and approvals. |
| `artifact_namespace` | registered primary root | Optional primary or alias artifact root registered to the caller repository. |
| `artifact_folder` | `artifacts` | Folder under repo/branch where files are uploaded. |
| `source_branch` | caller branch | Optional branch used for the artifact path; use the upstream branch for `workflow_run` callers. |
| `source_commit` | caller SHA | Optional commit SHA used for the artifact path; use the upstream SHA for `workflow_run` callers. |
| `artifact_pattern` | required | GitHub Actions artifact name pattern to download. |
| `artifact_glob` | `**/*` | File glob to publish from downloaded artifacts. |
| `min_artifact_count` | `1` | Minimum matching file count required. |
| `merge_multiple` | `true` | Merge matching GitHub artifacts before publishing. |
| `publish_manifest` | `true` | Upload `manifest.json` with file hashes and run metadata. |
| `install_awscli` | `false` | Install AWS CLI v2 from Amazon's Linux installer. Leave false when the runner already has `aws`. |
| `artifact_base_url` | environment config | Artifact CloudFront base URL used to verify published metadata. |
| `cleanup_github_artifacts` | `true` | Delete matching GitHub Actions artifacts after a successful S3 publish. |

The AWS role trust policy must restrict GitHub OIDC subjects to the intended
repositories, branches, and environments. The workflow is public, so AWS IAM is
the enforcement point for who can publish to each bucket/prefix.

Repositories that own more than one top-level artifact root may select a
config-registered namespace alias with `artifact_namespace`. Unregistered roots
are rejected before credentials are assumed or artifacts are uploaded.

The branch index is fetched with the workflow's `GITHUB_TOKEN`. Transient GitHub
API `5xx` responses are retried with exponential backoff. If those retries are
exhausted, the workflow uses an unauthenticated request only after verifying the
caller repository is public; it never uses that fallback for private repositories
or for authentication and authorization failures such as `401` or `403`.

For SiMa-owned repositories, the publisher checks whether the commit-scoped S3
prefix existed before upload. New prefixes are verified through CloudFront
without invalidation. Existing prefixes are invalidated before verification;
if verification of a new prefix detects stale or cached-negative content, the
publisher performs the same narrow invalidation as a fallback. URL-encoded S3
keys are converted into their CloudFront viewer paths, so an S3 branch key such
as `feature%2Ffoo` is invalidated as `feature%252Ffoo`. Required invalidations
are limited to the commit prefix and awaited before `metadata-all.json`,
`metadata.json`, or `manifest.json` is verified through the configured artifact
base URL. Mutable `latest.tag` and `branches.json` paths use non-caching
behaviors and are not invalidated.

`branches.json` is generated from the caller repository's current active
GitHub branches each time artifacts are published. It is stored at:

```text
s3://<bucket>/<repo>/branches.json
```

## Publish Private Builds

Use `vulcan-publish-private.yml` for builds that must not be on the public download site. It adds
the files to a private folder of the bucket and moves the branch's `latest.tag`, in one job:

```text
s3://<bucket>/<folder>/<branch or tag>/<first 12 characters of the commit>/<files>
s3://<bucket>/<folder>/<branch or tag>/<first 12 characters of the commit>/manifest.json
s3://<bucket>/<folder>/<branch or tag>/latest.tag
```

```yaml
jobs:
  publish:
    needs: build
    if: github.event_name == 'push'
    permissions:
      contents: read
      id-token: write
    uses: sima-neat/.github/.github/workflows/vulcan-publish-private.yml@main
    with:
      folder: products/widget
      role_to_assume: arn:aws:iam::<account>:role/<role>
      artifact_pattern: widget-package
      files: "*.deb"
      file_count: 1
```

- **Set up first:** the folder, and a role that accepts the repository's branches or tags, in Vulcan.
- **Added once:** a published file is never replaced. A repeated run keeps it, and `manifest.json`
  describes it.
- **Latest:** an older commit that finishes late does not become the latest.
- **Not for pull requests:** the job fails for them.
- **GitHub artifacts** stay until they expire.

## Update Latest Artifacts

Use `vulcan-update-latest-artifacts.yml` when a repository wants to promote a
published artifact set by updating only `latest.tag`.

The file is written to:

```text
s3://<bucket>/<repo>/<branch>/latest.tag
```

By default, the workflow first verifies that
`s3://<bucket>/<repo>/<branch>/<sha12>/<artifact_folder>/manifest.json` exists. This
prevents promoting a branch/folder that has not published artifacts yet.

### Optional production receipt

A refresh can replace files under an already promoted commit before its new
manifest is ready. The tag body alone cannot distinguish these generations.
For a production `develop` **root** publication, opt in on the updater **after**
all required validation jobs pass. Example workflow-call inputs:

```yaml
with:
  environment_name: production
  artifact_folder: "."
  bind_root_promotion: true
```

Use a `push` or `workflow_dispatch` on `refs/heads/develop`, the repository's own
namespace (lowercase letters, digits and hyphens, starting with a letter), and
`prod` or `production`. Keep manifest validation enabled and omit `latest_tag`.
Reserve this prefix for the canonical branch, serialize writers including
refreshes, and rerun the full workflow rather than just the promotion step.

The updater matches the manifest to this commit, run and attempt. It streams
each listed object from `https://artifacts.neat.sima.ai` to verify its size and
SHA-256. The inventory must list 1–128 unique files totaling at most 1 GiB,
with ASCII letters, digits, periods, underscores, plus signs or hyphens in
each path segment. The updater compares CDN version IDs with S3 before and
after writing the tag. This requires bucket versioning, existing permission
to HEAD each object and the tag, and CDN forwarding of `x-amz-version-id`.
The workflow adds no permissions.

The same tag write records the raw manifest SHA-256, run ID and attempt in
`x-amz-meta-manifest-sha256`, `x-amz-meta-run-id` and
`x-amz-meta-run-attempt`. The selector body is unchanged. Confirm these headers
survive CDN readback before enabling dependent gates. A readback failure fails
the job but cannot undo the write. This receipt binds content, not the final
workflow conclusion or an immutable snapshot. Consumers must match the exact
manifest to the receipt and check the bytes of every file they use, even when
the commit is unchanged.

### Default pointer example

Without the opt-in, existing callers retain their current behavior.

```yaml
name: promote-latest

on:
  workflow_dispatch:
    inputs:
      latest_tag:
        description: Value to write into latest.tag
        required: true
        type: string

permissions:
  contents: read
  id-token: write

jobs:
  latest:
    uses: sima-neat/.github/.github/workflows/vulcan-update-latest-artifacts.yml@main
    with:
      bucket: sima-neat-artifacts-dev
      role_to_assume: ${{ vars.ARTIFACT_PUBLISHER_ROLE_ARN }}
      environment_name: ${{ vars.VULCAN_ENV || 'dev' }}
      artifact_folder: artifacts
      latest_tag: ${{ inputs.latest_tag }}
```

If `latest_tag` is empty, the workflow writes the current short commit SHA.
Use `source_branch` and `source_commit` when the workflow is called from a
`workflow_run` that must publish the triggering run's branch and commit rather
than the downstream workflow's default-branch context.

## Automated failure diagnosis

Set `analyze_failure: true` on `vulcan-notify-slack.yml` and pass the
`openai_api_key` secret to append a diagnosis to its original Slack message.
The initial alert is posted before analysis starts. The notifier exports
`channel_id` and `message_ts` for other follow-ups.

The reusable `reusable-failure-analysis.yml` also supports other notification
mechanisms. Pass `repository`, `run_id`, `run_attempt`, `channel_id`, `thread_ts`,
plus `openai_api_key` and `slack_bot_token`. The timestamp identifies the parent.
Set `dry_run: true` to collect/analyze without any Slack credentials or message.
The caller token needs `actions: read` and `contents: read` on the source repository;
cross-repository evidence collection is not supported by a caller-scoped token.

The caller follows the shared workflow at `@main`. Implementation code always
comes from protected shared `main`: the hosted collector resolves it once and
exports its immutable checkout SHA. The bridge and reply jobs use that SHA.
There is no caller-supplied implementation ref. If collection fails before
resolution, the hosted fallback reply checks out shared `main` directly.
Keep shared `main` protected; it is the trust boundary for executable code.

Evidence collection runs on a hosted runner and fetches jobs for the specified
attempt. Up to eight failed jobs contribute bounded, redacted log excerpts.
The analyzer runs on `[self-hosted, bridge]` and requires Python 3, HTTPS access
to `api.openai.com`, and the caller's `openai_api_key`. It sends one tool-free
Responses API request to the fixed endpoint, using `gpt-5.6-terra`, strict JSON
output, `tools: []`, `tool_choice: none`, `store: false`, and a 120-second timeout.
The request is billed to the API key's project; it does not use a Codex login.

No agent process, shell, filesystem tool, MCP server, or tool dispatcher is
started. The model receives only the supplied evidence and report instructions;
it cannot read runner files or execute generated commands. Credentials are used
only by the deterministic HTTP client in its Authorization header, never in the
model input. Redirects and environment proxy overrides are disabled, and any
unexpected tool-call output, refusal, incomplete response, or malformed report
is rejected. This replaces the previous read-only Codex session, which did not
prevent reads of persistent runner credentials. Prompt injection can still bias
the diagnosis, so generated advice must be reviewed before acting on it.

The report contains what failed, likely cause, evidence, next action, and
confidence. The hosted reply renders generated text without interpreting Slack
mentions and separates sections with spacing and dividers. Collection, API, or
validation failures produce an analysis-unavailable reply. A runner that cannot
start may queue until GitHub expires the job; the original alert is independent.
Evidence and reports are retained for seven days. Redaction is best-effort;
GitHub log masking remains required for build secrets.

Rerunning a notifier creates a new parent/reply pair. Rerun the source build when
retrying a CI/docs failure. Cancellation can prevent the follow-up but never
removes the parent alert.

`test-failure-analysis.yml` runs regression tests only on hosted PR runners.
Neither fork nor same-repository PR code is eligible for the bridge smoke test.
`smoke-failure-analysis.yml` runs only after relevant protected-main pushes and
checks out that exact push SHA. Configure `OPENAI_API_KEY` in the shared repository
for its live synthetic smoke test; otherwise it emits an explicit warning and
skips live inference. The consumer's key does not populate the shared repo secret.
There is no PR or arbitrary-ref dispatch trigger. No smoke test posts to Slack.

Prior Codex CLI qualification does not qualify the new API credential or model
access. Validate a live dry run with the caller's API credential before rollout.
Labels can select the same physical bridge for multiple matrix entries; a
successful check qualifies only the runner and credential actually exercised.

### Per-job purchase option

`vulcan-build.yml` accepts `market: spot` or `market: on-demand`, independently
of `capacity`. Omitting `market` preserves the Vulcan scaler profile default.
For example:

```yaml
with:
  runner_profile: sdk
  capacity: expensive
  market: on-demand
```

On-Demand overrides require a Terraform-managed repository/branch market grant
in Vulcan as well as the existing capacity and cache permissions. Deploy the
scaler changes and policy before adding the input to callers. Instances remain
ephemeral with the existing concurrency and cleanup behavior.
