# Vulcan Runner Profiles

The shared `vulcan-build.yml` workflow supports multiple Vulcan runner
profiles while keeping the original SDK build behavior as the default.

## SDK Profile

Existing callers do not need to change. Omitting `runner_profile` keeps the
legacy SDK label set:

```yaml
jobs:
  build:
    uses: sima-neat/.github/.github/workflows/vulcan-build.yml@main
    with:
      vulcan_env: production
      sdk_cache: sdk-2.1.2-official
      capacity: default
      ensure_sdk_container: true
```

This resolves to the existing runner labels:

```text
self-hosted, linux, arm64, vulcan-production, sdk-build, sdk-2.1.2-official, default
```

## Generic Ubuntu Profile

Use `runner_profile: ubuntu` for large CI jobs that need Vulcan capacity but do
not need an SDK container or Model Compiler cache.

```yaml
jobs:
  build:
    uses: sima-neat/.github/.github/workflows/vulcan-build.yml@main
    with:
      vulcan_env: production
      runner_profile: ubuntu
      architecture: amd64
      capacity: expensive
      ensure_sdk_container: false
      build_command: ./build.sh
```

The profile emits labels such as:

```text
self-hosted, linux, amd64, vulcan-production,
vulcan-profile-ubuntu, vulcan-arch-amd64, vulcan-size-expensive, expensive
```

## ROS2 Profile

Use `runner_profile: ros2` for native ARM64 ROS2 builds. The runner mounts a
Vulcan snapshot containing the ROS2 SDK image, and the workflow starts that
cached image with `--pull=never`. Build commands run inside the container with
the checkout mounted at `/workspace`; generated files remain available to the
normal artifact-upload step.

```yaml
jobs:
  build:
    uses: sima-neat/.github/.github/workflows/vulcan-build.yml@main
    with:
      vulcan_env: staging
      runner_profile: ros2
      architecture: arm64
      cache: ros2-latest
      capacity: default
      build_command: ./build-all.sh
```

The profile emits these labels:

```text
self-hosted, linux, arm64, vulcan-staging, ros2, ros2-latest, default
```

`ros2_image` defaults to
`ghcr.io/sima-vertical-solutions/ros2-sdk:latest`. The selected snapshot must
already contain that exact local image tag. Override the input only when a
matching immutable image tag was deliberately baked into another snapshot.
The ROS2 profile currently rejects `amd64`.

## Model Compiler Profile

Use `runner_profile: model-compiler` for jobs that need a Model Compiler cache
snapshot. Capacity uses the standard Vulcan tiers; choose `most-expensive` only
when the job needs the largest configured runner.

```yaml
jobs:
  build:
    uses: sima-neat/.github/.github/workflows/vulcan-build.yml@main
    with:
      vulcan_env: production
      runner_profile: model-compiler
      architecture: amd64
      capacity: expensive
      cache: model-compiler-2.1.2-amd64
      ensure_sdk_container: false
      build_command: llima-compile --help
```

The workflow adds the cached Model Compiler virtual environment to `PATH` when
the profile is `model-compiler`.

## GPU Profile

Use `runner_profile: gpu` for single-GPU work such as quantization-aware
training or robot simulation. It replaces the former `qat` profile. GPU runners
are available in staging and production, support AMD64 only, and register only after the
NVIDIA driver, Docker, and NVIDIA container runtime pass host validation.

```yaml
jobs:
  qat:
    uses: sima-neat/.github/.github/workflows/vulcan-build.yml@main
    with:
      vulcan_env: staging
      runner_profile: gpu
      architecture: amd64
      capacity: default
      ensure_sdk_container: false
      build_command: ./models/example/qat/train.sh
```

The profile emits these labels:

```text
self-hosted, linux, amd64, vulcan-staging, gpu, default
```

Use `capacity: moderate` for jobs limited by CPU or host memory, such as
simulators. It has more CPU and host memory than `default` but less GPU memory:
16 GB instead of 24 GB. See `docs/runner-scaler.md` in `sima-neat/vulcan` for
all GPU tiers.

Set `vulcan_env` to `staging` or `production`. The workflow rejects GPU requests
for any other environment, including the `dev` default.

GPU runners use Spot by default. Jobs from any branch of `sima-neat/models` and
`sima-neat/vulcan` may set `market: on-demand`. On-Demand requests from other
repositories are refused and stay queued.

Callers should resolve `capacity` from a schema-validated model resource
request before invoking the GPU job. The model owns minimum GPU/host memory and
storage requirements; Vulcan owns the mapping from capacity labels to approved
EC2 pools. Do not put raw EC2 instance types in model configuration.

To connect a GPU job to a Modalix DevKit, use [`vulcan-devkit-link.yml`](vulcan-devkit-link.md).
