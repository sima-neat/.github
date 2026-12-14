# Connecting a GPU runner to a DevKit

Use `vulcan-devkit-link.yml` to run a program on a GPU machine and another one on a Modalix
DevKit, connected to each other. The usual case is a robot simulator on the GPU machine and the
policy that controls the robot on the DevKit.

You provide the two commands. The workflow gets both machines, creates a private tunnel between
them, and removes it afterwards. You do not write any tunnel code.

## Before you start

- **Your repository must be allowed to use GPU runners.** Today these are `sima-neat/models`
  and `sima-neat/vulcan`. A job from another repository waits and never starts.
- **Your policy must be a server.** The program on the DevKit accepts TCP connections, and the
  program on the GPU machine connects to it. The tunnel does not work the other way around.

## Quick start

Add this job to a workflow in your repository, and replace the two commands and the image:

```yaml
jobs:
  simulate:
    permissions:
      actions: read
      contents: read
    uses: sima-neat/.github/.github/workflows/vulcan-devkit-link.yml@main
    with:
      vulcan_env: production # Both machines. The default is staging.

      # On the DevKit: start your policy server.
      devkit_command: python3 serve_policy.py --host "$POLICY_HOST" --port "$POLICY_PORT"

      # On the GPU machine: run the simulator. Its exit code is the result.
      image: <registry>/<image>@sha256:<digest>
      gpu_command: |
        docker run --rm --init --runtime=nvidia --gpus all --network host \
          -e POLICY_HOST -e POLICY_PORT "$IMAGE" python evaluate.py
```

The workflow sets these variables for your commands:

| Variable | Where | Value |
|---|---|---|
| `POLICY_HOST`, `POLICY_PORT` | Both machines | Where the policy listens, and where the simulator connects |
| `IMAGE` | GPU machine | The `image` you gave |

Both commands run in a checkout of your repository.

## What happens in a run

The workflow runs your commands at the right moment: `devkit_setup` if you gave one, then
`devkit_command`, then `gpu_command`. It does everything else in this diagram by itself.

```mermaid
sequenceDiagram
    participant H as GitHub
    participant D as DevKit
    participant G as GPU machine

    H->>D: Start the job
    Note over D: Your devkit_setup<br/>(optional)
    D->>H: Ask for a connection
    H->>G: Start the machine
    Note over G: Download your image
    G->>H: Its address, encrypted
    H->>D: Pass it on
    D->>G: Connect the tunnel

    rect rgba(120, 160, 220, 0.2)
        Note over D,G: Private tunnel, directly<br/>between the two machines
        Note over D: Your devkit_command<br/>starts the policy server
        G->>D: Is the server ready?
        D-->>G: Yes
        Note over G: Your gpu_command<br/>starts the simulator
        loop Until the simulator is done
            G->>D: Camera images and robot state
            D-->>G: Actions
        end
    end

    G->>H: Result: exit code of gpu_command
    Note over D,G: Stop the server, save your files,<br/>remove the tunnel
```

Without `devkit_setup`, both machines start at the same time.

## Components and where their code is

This is how the parts of a robot evaluation fit together. Your own use may need only some of them.

```mermaid
flowchart LR
    subgraph models["Repository: sima-neat/models"]
        policy["<b>Policy</b><br/>models/‹model›/scripts/accuracy.py"]
        host["<b>Simulator host</b><br/>tools/simulator_hosts"]
    end
    subgraph vulcan["Repository: sima-neat/vulcan"]
        container["<b>Simulator image</b><br/>images/simulators/‹name›"]
        ami["<b>GPU machine image (AMI)</b><br/>images/gpu-runner"]
    end
    subgraph github["Repository: sima-neat/.github"]
        workflow["<b>Shared workflow and tunnel</b><br/>vulcan-devkit-link.yml<br/>scripts/devkit_link.py"]
    end

    subgraph devkit["DevKit"]
        runpolicy["Policy server"]
    end
    subgraph gpu["GPU machine"]
        subgraph box["Simulator container"]
            runhost["Simulator host<br/>runs the episodes"]
        end
    end

    policy -->|checked out| runpolicy
    host -->|checked out, then mounted| runhost
    container -->|downloaded| box
    ami -->|machine starts from it| gpu
    workflow -->|starts both commands,<br/>creates the tunnel| gpu
    workflow --> devkit
    runhost <==>|"private tunnel:<br/>images and actions"| runpolicy
```

| Component | Source | Owner |
|---|---|---|
| **GPU machine image (AMI):** NVIDIA driver, Docker and WireGuard tools | `images/gpu-runner` in `sima-neat/vulcan` (SiMa only) | Vulcan |
| **Simulator image:** the simulator and its Python packages | `images/simulators` in `sima-neat/vulcan` (SiMa only) | Vulcan |
| **Simulator host:** chooses and runs the episodes, and saves the results | `tools/simulator_hosts` in `sima-neat/models`, not published yet | Models team |
| **Policy** on the DevKit | The model's `scripts/accuracy.py` in `sima-neat/models` | Models team |
| **Shared workflow and tunnel** | This repository | Vulcan |

The simulator host is not inside the simulator image. Each run takes it from a checkout of
`sima-neat/models` and mounts it into the container.

## Rules for your commands

**The server in `devkit_command`:**

- Listen on `POLICY_HOST`, never on `0.0.0.0`. The connection has no login.
- Ignore a connection that closes without sending anything. That is how the workflow checks
  whether your server is ready.
- Keep serving until the GPU side is done. The workflow then stops your server. Ending earlier
  is fine if the GPU side no longer needs it and there is no error.

**The container in `gpu_command`:**

- Use `--network host`, or it cannot reach the DevKit.
- Keep `--rm --init`, and do not run it in the background. Otherwise it can keep running after
  the workflow tries to stop it.

## Choosing an image

Vulcan publishes these simulator images. Choose the one for your policy. The two LIBERO images
are not interchangeable, because they follow different evaluation protocols.

| Image | Simulator | Policies |
|---|---|---|
| `libero-lerobot` | LIBERO, as LeRobot runs it | SmolVLA, π0.5 |
| `libero-groot` | LIBERO, as Isaac-GR00T runs it | GR00T N1.7 |
| `robocasa-groot` | RoboCasa, as Isaac-GR00T runs it | GR00T N1.6 |

Their full names, and how to run each one, are in
[`images/simulators`](https://github.com/sima-neat/vulcan/tree/develop/images/simulators)
(SiMa only). They have been tested on the GPU machines, but not yet with a DevKit.

You can also use your own image:

- It must be built for `linux/amd64`.
- It must come from Vulcan's registry or a public one. The workflow cannot sign in to another
  private registry, such as private GitHub packages.
- To render on the GPU, it needs `NVIDIA_DRIVER_CAPABILITIES` to include `graphics`.

Name an image by its digest (`@sha256:…`), so that every run uses the same one. Without `image`,
`gpu_command` runs directly on the machine.

## Preparing the DevKit

Put downloads and installation in `devkit_setup`, not in `devkit_command`. The GPU machine costs
money, and it starts only after the setup succeeds.

```yaml
    with:
      devkit_setup: ./prepare_devkit.sh # Your own script, in your repository.
      setup_minutes: 20
```

The setup runs in the same folder as `devkit_command`, so the files it makes are still there.
DevKits are shared and are not reset between jobs, so do not leave anything behind that the next
job should not see.

### If the setup needs credentials

Only the setup gets credentials. `devkit_command` and `gpu_command` do not.

**To download an artifact from an earlier job of the same run,** use the GitHub API with
`GH_TOKEN`, which is already set. Do not rely on the `gh` program: the DevKit we checked does
not have it.

**To use AWS,** add two lines to the job:

```yaml
    permissions:
      actions: read
      contents: read
      id-token: write # Lets the setup ask for an OIDC token.
    with:
      devkit_environment: production # The GitHub environment that the AWS role trusts.
```

The setup can then use `ACTIONS_ID_TOKEN_REQUEST_URL` and `ACTIONS_ID_TOKEN_REQUEST_TOKEN` to get
an OIDC token, and exchange it for AWS credentials. Leave out `devkit_environment` if the role
does not ask for one. If the environment has rules, such as required reviewers, they apply.

Keep the credentials safe:

- Grant no other permissions. The setup gets all permissions of the job.
- Do not write credentials to the checkout or to `GITHUB_ENV`, where `devkit_command` would find
  them. Delete them when the setup is done.

## Saving files

| Input | Saves files from | Name of the upload, as an output |
|---|---|---|
| `artifact_path` | The GPU machine | `gpu_artifact` |
| `devkit_artifact_path` | The DevKit | `devkit_artifact` |

Files are saved after a failure too. In a public repository, anyone signed in to GitHub can
download them.

To use the files in a later job, take the name from the output, because it changes when a job
runs again:

```yaml
  report:
    needs: simulate
    if: ${{ !cancelled() }} # Also after a failure.
    runs-on: ubuntu-latest
    steps:
      - uses: actions/download-artifact@v7
        if: needs.simulate.outputs.gpu_artifact != '' # Empty if nothing was saved.
        with:
          name: ${{ needs.simulate.outputs.gpu_artifact }}
```

## All inputs

Only `devkit_command` and `gpu_command` are required.

| Input | Default | Purpose |
|---|---|---|
| `devkit_command` | | Your server on the DevKit |
| `gpu_command` | | Your program on the GPU machine |
| `image` | none | Container image to download for `gpu_command` |
| `devkit_setup` | none | Prepares the DevKit before the GPU machine starts |
| `devkit_environment` | none | GitHub environment for the DevKit job |
| `artifact_path` | none | Files to save from the GPU machine |
| `devkit_artifact_path` | none | Files to save from the DevKit |
| **Time limits** | | |
| `timeout_minutes` | `30` | For `gpu_command`, with the wait for your server. At most 75 |
| `ready_seconds` | `300` | For your server to start answering |
| `setup_minutes` | `20` | For `devkit_setup`. At most 60 |
| **Machines** | | |
| `vulcan_env` | `staging` | `staging` or `production`, for both machines |
| `capacity` | `moderate` | GPU machine size, see [GPU profile](vulcan-runner-profiles.md#gpu-profile) |
| `devkit_labels` | `["modalix-som-16gig"]` | Labels the DevKit must have, such as its memory size or firmware |
| `name` | `link` | Needed if one workflow run calls this more than once. Give each call its own |

## When something goes wrong

| What you see | Why, and what to do |
|---|---|
| The GPU job waits and never starts | Your repository may not use GPU runners, or another job has the GPU machine. There is only one in each environment |
| `did not connect within … seconds` | One machine was busy for more than 15 minutes. Run it again. In a matrix, set `max-parallel: 1` |
| `has no passwordless sudo` | That DevKit cannot create a tunnel. Report it to the Vulcan team |
| `The policy server did not answer` | Your server did not start in time, or does not listen on `POLICY_HOST`. Look at the DevKit job's log, and raise `ready_seconds` if it only needs longer |
| `The DevKit command ended with code …` | Your server stopped with an error. Look at the DevKit job's log |
| The DevKit job failed and the GPU job was skipped | `devkit_setup` failed or took too long. No GPU machine was started |
| `The connection to the other machine was lost` | One machine disappeared. The other notices after about four minutes. Run it again |
| `The time limit was reached` | Raise `timeout_minutes`, or split the work into more runs |

If `gpu_command` fails, the GPU job fails and the DevKit job passes. When a command must stop, it
gets a termination signal and is killed 5 seconds later.

## Security

- **The tunnel lets in only the policy connection.** The DevKit cannot open connections to the
  GPU machine, and neither machine gives access to its own network.
- **Every run has new keys.** Private keys never leave their machine. At the end the tunnel and
  its keys are removed. If a job is killed first, a timer on the machine removes them.
- **The GPU machine's address is not shown.** The two jobs exchange their public keys as
  artifacts, which others can download in a public repository, so the address is encrypted.
- **Bandwidth is limited to 100 Mbit/s,** to protect the lab's connection.

## Changing the workflow

The tunnel is made by `scripts/devkit_link.py`. The workflow uses the script from its own commit,
so pinning the workflow pins the script too.

After a change, run `python -m pytest tests/test_devkit_link.py`. Then test on real machines:
from a repository that may use GPU runners, call the workflow at your branch instead of `@main`.
