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
  serving. The workflow stops it when the GPU job finishes. If it ends earlier, the job fails.
- **`gpu_command`** starts once that server answers. Its exit code is the result.

Both run in a checkout of your repository with `bash -eo pipefail`. `POLICY_HOST` and
`POLICY_PORT` are the same on both machines. To check whether your server is ready, the
workflow opens a connection and closes it without sending anything, so the server must
tolerate that.

| Input | Default | Purpose |
|---|---|---|
| `name` | `link` | Give each call in the same workflow run its own name |
| `vulcan_env` | `staging` | `staging` or `production` |
| `capacity` | `moderate` | GPU machine size, see [GPU profile](vulcan-runner-profiles.md#gpu-profile) |
| `devkit_labels` | `["modalix-som-16gig"]` | Extra labels the DevKit must have, such as a firmware version |
| `image` | none | Container image to download first. `gpu_command` gets it as `IMAGE` |
| `timeout_minutes` | `30` | Time limit for the commands, at most 75 |
| `ready_seconds` | `300` | How long the server may take to start answering |
| `artifact_path` | none | Files on the GPU machine to upload, also after a failure |

## Requirements

- **Repository access.** GPU runners accept jobs only from repositories on Vulcan's allow
  list, and always On-Demand here. A job from another repository waits without starting.
- **DevKit.** Its runner needs passwordless `sudo`; the job says so if it is missing.
- **Waiting.** Each side gives up after 15 minutes without the other. Each Vulcan environment
  may run only one GPU machine at a time, so a busy pool can cause that.

## When something goes wrong

| What happens | Result |
|---|---|
| `gpu_command` fails | The GPU job fails. The DevKit job stops its server and passes |
| `devkit_command` ends early | Both jobs fail, and the GPU machine is released |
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
the workflow does not print it. The job token is not passed to your commands.

The policy connection itself has no login. Serve only on `POLICY_HOST`, never on `0.0.0.0`.

## Changing it

The workflow checks out `scripts/devkit_link.py` from its own commit, so pinning the
workflow also pins the script. Run `python -m pytest tests/test_devkit_link.py` after a change,
and test on real machines from a branch: call the workflow at that branch from a repository
that may use GPU runners.
