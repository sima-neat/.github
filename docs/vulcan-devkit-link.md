# Connecting a GPU runner to a DevKit

`vulcan-devkit-link.yml` runs one command on a Vulcan GPU runner and one on a Modalix
DevKit, at the same time and connected by a private tunnel. For example, the GPU machine
runs a robot simulator and the DevKit runs the policy that controls it.

```yaml
jobs:
  simulate:
    permissions:
      actions: read
      contents: read
    uses: sima-neat/.github/.github/workflows/vulcan-devkit-link.yml@main
    with:
      devkit_command: python3 serve_policy.py --host "$POLICY_HOST" --port "$POLICY_PORT"
      gpu_command: |
        docker run --rm --init --runtime=nvidia --gpus all --network host \
          -e POLICY_HOST -e POLICY_PORT "$IMAGE" python evaluate.py
      image: <registry>/<image>@sha256:<digest>
```

## What you provide

- **`devkit_command`** must accept TCP connections on `POLICY_HOST:POLICY_PORT` and keep
  serving. The workflow stops it when the GPU job finishes. It may end by itself when the GPU
  side no longer needs it; if it ends with an error, the job fails.
- **`gpu_command`** starts once that server answers. Its exit code is the result.

Both run in a checkout of your repository with `bash -eo pipefail`. `POLICY_HOST` and
`POLICY_PORT` are the same on both machines. To check whether your server is ready, the
workflow opens a connection and closes it without sending anything, so the server must
tolerate that.

| Input | Default | Purpose |
|---|---|---|
| `devkit_setup` | none | Command that prepares the DevKit first, see below |
| `setup_minutes` | `20` | Time limit for `devkit_setup`, at most 60 |
| `devkit_environment` | none | GitHub environment of your repository for the DevKit job, see below |
| `name` | `link` | Give each call in the same workflow run its own name |
| `vulcan_env` | `staging` | `staging` or `production` |
| `capacity` | `moderate` | GPU machine size, see [GPU profile](vulcan-runner-profiles.md#gpu-profile) |
| `devkit_labels` | `["modalix-som-16gig"]` | Extra labels the DevKit must have, such as a firmware version |
| `image` | none | Container image to download first, see [Images](#images). `gpu_command` gets it as `IMAGE` |
| `timeout_minutes` | `30` | Time limit for the commands, at most 75 |
| `ready_seconds` | `300` | How long the server may take to start answering |
| `artifact_path` | none | Files on the GPU machine to upload, also after a failure |
| `devkit_artifact_path` | none | Files on the DevKit to upload, also after a failure |

In a public repository, anyone signed in to GitHub can download the uploaded files.

The outputs `gpu_artifact` and `devkit_artifact` are the names of those uploads, or empty if
nothing was uploaded. Use them in a later job instead of building the names, which change when
a job runs again. Give that job `if: ${{ !cancelled() }}` to run it after a failure too.

## Images

`image` is downloaded to the GPU machine before `gpu_command` starts. Without it, `gpu_command`
runs directly on the machine.

Vulcan publishes these simulator images. Choose the one that matches your policy; the two LIBERO
images follow different evaluation protocols and are not interchangeable.

| Image | Simulator | Policies |
|---|---|---|
| `libero-lerobot` | LIBERO, as LeRobot runs it | SmolVLA, π0.5 |
| `libero-groot` | LIBERO, as Isaac-GR00T runs it | GR00T N1.7 |
| `robocasa-groot` | RoboCasa, as Isaac-GR00T runs it | GR00T N1.6 |

They have been tested on the GPU machines, but not yet with a DevKit. Their full names, and how
to run each one, are in
[`images/simulators`](https://github.com/sima-neat/vulcan/tree/develop/images/simulators)
(SiMa only).

| Image from | Supported |
|---|---|
| Vulcan's registry | Yes. The GPU machines are already signed in |
| A public registry | Yes |
| Another private registry, such as private GitHub packages | No. The workflow cannot sign in to it |

Your own image must be built for `linux/amd64`. To render on the GPU, it also needs
`NVIDIA_DRIVER_CAPABILITIES` to include `graphics`, and `--runtime=nvidia --gpus all`.

Name an image by its digest (`@sha256:…`), so that every run uses the same one.

## Preparing the DevKit

Downloads and installation belong in `devkit_setup`. The GPU machine is requested only after it
succeeds, so it costs nothing while the DevKit prepares. It runs in the same checkout and
folder as `devkit_command`, so what it makes there is still there afterwards.

Only `devkit_setup` gets credentials:

- **`GH_TOKEN`** is the job's token. With the permissions below it can read this run's
  artifacts through the GitHub API.
- **OIDC.** Grant `id-token: write` in the calling job. The setup then finds
  `ACTIONS_ID_TOKEN_REQUEST_URL` and `ACTIONS_ID_TOKEN_REQUEST_TOKEN`, and can exchange them
  for AWS credentials. Callers that do not need this grant nothing more than before.
- **`devkit_environment`.** Many AWS roles trust only jobs in a certain GitHub environment. Name
  it here, such as `staging`, and the OIDC token says `repo:<your repository>:environment:staging`.
  The environment's own rules, such as required reviewers, then apply to the DevKit job.

Grant nothing else: the setup gets every permission of the calling job. Do not write credentials
to the checkout or to `GITHUB_ENV`, where `devkit_command` would find them. A DevKit is shared
and is not reset between jobs, so delete them when the setup is done.

```yaml
    permissions:
      actions: read
      contents: read
      id-token: write
    with:
      devkit_setup: tools/prepare_devkit.sh
```

## Requirements

- **Repository access.** GPU runners accept jobs only from repositories on Vulcan's allow
  list, and always On-Demand here. A job from another repository waits without starting.
- **DevKit.** Its runner needs passwordless `sudo`; the job says so if it is missing.
- **Waiting.** Each side gives up after 15 minutes without the other. Each Vulcan environment
  may run only one GPU machine at a time, so a busy pool can cause that. Use
  `max-parallel: 1` in a matrix.

## When something goes wrong

| What happens | Result |
|---|---|
| `gpu_command` fails | The GPU job fails. The DevKit job stops its server and passes |
| `devkit_setup` fails or takes too long | The DevKit job fails, and no GPU machine is started |
| `devkit_command` ends with an error | Both jobs fail, and the GPU machine is released |
| `devkit_command` ends without an error | The DevKit job keeps the connection until the GPU job finishes |
| Either machine is lost | The other notices after about four minutes and fails |
| The time limit is reached, or the run is cancelled | Both commands are stopped |

Commands get a termination signal and are killed 5 seconds later, including processes
started with `sudo`. Run containers in the foreground with `--rm --init`; without `--init`,
a container can ignore the signal and keep running. DevKits are shared and are not reset
between jobs.

## What the tunnel allows

- The GPU machine can reach only the policy port on the DevKit. The DevKit cannot open
  connections to the GPU machine, and neither machine forwards traffic to its own network.
- Bandwidth is limited to 100 Mbit/s, to protect the lab's uplink.
- The tunnel and its keys are removed at the end of both jobs. If a job is killed first, a
  timer on the machine removes them, and so does the next run on that machine.

Each machine makes its own WireGuard key for every run, and private keys never leave it. The
jobs exchange public keys as artifacts, which others can download in a public repository.
The GPU machine's address is therefore encrypted with a one-time key from the DevKit, and
the workflow does not print it. The job token and OIDC variables are not passed to
`devkit_command` and `gpu_command`.

The policy connection itself has no login. Serve only on `POLICY_HOST`, never on `0.0.0.0`.

## Changing it

The workflow checks out `scripts/devkit_link.py` from its own commit, so pinning the
workflow also pins the script. Run `python -m pytest tests/test_devkit_link.py` after a change,
and test on real machines from a branch: call the workflow at that branch from a repository
that may use GPU runners.
