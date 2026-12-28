# Connecting a GPU machine to a DevKit

The workflow `vulcan-devkit-link.yml` runs one program on a GPU machine and one on a Modalix
DevKit, and connects them.

It is mostly used to test robot policies. A policy is the model that controls a robot. The policy
runs on the DevKit, and a simulated robot runs on the GPU machine.

You write one command for each machine. The workflow starts the machines, connects them through a
private tunnel, runs your commands, and removes the tunnel at the end.

## Before you start

- **Check that your repository may use GPU machines.** Today, only `sima-neat/models` and
  `sima-neat/vulcan` may. In any other repository, the job waits and never starts.
- **Make your policy a server.** The GPU machine connects to the DevKit, never the other way
  around.

## Quick start

Add this job to a workflow in your repository:

```yaml
jobs:
  simulate:
    permissions:
      actions: read
      contents: read
    uses: sima-neat/.github/.github/workflows/vulcan-devkit-link.yml@main
    with:
      vulcan_env: production # The default is staging.

      # On the DevKit: start your policy server.
      devkit_command: python3 my_policy_server.py --host "$POLICY_HOST" --port "$POLICY_PORT"

      # On the GPU machine: run the simulator in a container.
      image: <registry>/<name>@sha256:<digest>
      gpu_command: |
        docker run --rm --init --runtime=nvidia --gpus all --network host \
          -e POLICY_HOST -e POLICY_PORT -v "$PWD:/repo:ro" \
          "$IMAGE" python /repo/my_simulation.py
```

Then replace three things:

1. `my_policy_server.py` with your policy server.
2. `my_simulation.py` with the program that runs your simulation.
3. `image` with a [container image](#choosing-a-container-image) that has your simulator.

The run passes if `gpu_command` succeeds.

Both commands start in a checkout of your repository. The container does not see that checkout by
itself: `-v "$PWD:/repo:ro"` makes it available as `/repo`.

The workflow sets these variables:

| Variable | Meaning |
|---|---|
| `POLICY_HOST`, `POLICY_PORT` | The address of the policy server. It is the same on both machines |
| `GPU_HOST`, `DEVKIT_HOST` | Each machine's address in the tunnel. They are the same on both machines |
| `IMAGE` | The container image from `image`. Only on the GPU machine |

## What happens in a run

Boxes that start with "Your" are the commands you wrote. The workflow does the rest.

```mermaid
sequenceDiagram
    participant H as GitHub
    participant D as DevKit
    participant G as GPU machine

    H->>D: Start the job
    Note over D: Your devkit_setup<br/>(optional)
    D->>H: Ask for a GPU machine
    H->>G: Start the machine
    Note over G: Download the<br/>container image
    G->>H: Send its encrypted address
    H->>D: Pass on the address
    D->>G: Open the tunnel

    rect rgba(120, 160, 220, 0.2)
        Note over D,G: Private tunnel, directly<br/>between the two machines
        Note over D: Your devkit_command<br/>starts the policy server
        G->>D: Is the server ready?
        D-->>G: Yes
        Note over G: Your gpu_command<br/>starts the simulation
        loop Until the simulation ends
            G->>D: Camera pictures, robot state
            D-->>G: Actions for the robot
        end
    end

    G->>H: Report the result
    Note over D,G: Stop the server, save files,<br/>remove the tunnel
```

Without `devkit_setup`, both machines start at the same time.

## Rules for your commands

Your policy server must:

- **Listen only on `POLICY_HOST`,** never on `0.0.0.0`. The connection has no login.
- **Ignore empty connections.** To check that the server is ready, the workflow connects and
  disconnects without sending anything.
- **Keep running until the simulation ends.** The workflow then stops it. The server may also
  stop by itself at the end, if it stops without an error.

Your `docker run` command must:

- **Use `--network host`.** Without it, the container cannot reach the DevKit.
- **Mount the files it needs,** with `-v`. Without it, the container has only what is in its image.
- **Use `--rm --init`, and stay in the foreground.** Otherwise the container can keep running
  after the workflow tries to stop it.

## Sending other traffic: `open_link`

By default the tunnel carries one thing: TCP from the GPU machine to the policy server. For
anything else, such as ROS 2 topics or MAVLink, set `open_link: true`. Then:

- **All traffic between the two machines passes,** TCP and UDP, started by either side. Use
  `GPU_HOST` and `DEVKIT_HOST` as the addresses.
- **`gpu_command` starts as soon as the tunnel is up.** The workflow does not wait for a policy
  server, and `ready_seconds` is not used. Your commands must wait for each other.
- **The tunnel carries no multicast,** so automatic discovery does not find the other machine.
  Name it instead. In ROS 2 Jazzy or later, set `ROS_STATIC_PEERS` to the other machine's address;
  in older versions, list it as a peer in your DDS configuration.
- **Limit DDS to the tunnel, the `vlink0` interface.** Otherwise DDS also announces each machine's
  other addresses, which the other side cannot reach, and discovery becomes slow or unreliable. In
  Cyclone DDS, set the network interface to `vlink0`. In Fast DDS, allow only `GPU_HOST` or
  `DEVKIT_HOST` in its interface allowlist.
- **Use `--network host`** for the container, as above. Otherwise traffic from the DevKit cannot
  reach it.
- **Speed is limited to 100 Mbit/s,** unless you raise it, see [Link speed](#link-speed). Traffic
  above the limit waits at most 50 ms, then is dropped. Larger UDP messages are split into packets
  of up to 1,420 bytes and put back together, but if one packet is dropped, the whole message is
  lost. Compress camera images: raw 640×480 color at 30 frames per second needs about 220 Mbit/s.

```yaml
    with:
      open_link: true
      devkit_command: ROS_STATIC_PEERS="$GPU_HOST" ros2 launch my_robot policy.launch.py
      gpu_command: >-
        docker run --rm --init --runtime=nvidia --gpus all --network host
        -e ROS_STATIC_PEERS="$DEVKIT_HOST" "$IMAGE"
        ros2 launch my_robot sim.launch.py
```

With `open_link`, code on the GPU machine can reach every service on the DevKit that listens on
`DEVKIT_HOST` or `0.0.0.0`, and the other way round. Turn it on only when you need it.

## Link speed

Each direction is limited to 100 Mbit/s. To raise the limit, set `speed_mbit`, up to 800:

```yaml
    with:
      speed_mbit: 600
```

- **Ask only for what you need.** All DevKits of an appliance share one 1 Gbit/s connection, so a
  fast run can slow down the others.
- **It is a limit, not a promise.** The tunnel uses the DevKit's CPU, so the real speed can be lower,
  above all while your own command keeps the DevKit busy.
- **A higher limit does not prevent loss in bursts.** Several camera images sent at once can still
  lose packets, even when the average is far below the limit. Spread the packets of each image over
  time, and measure your own traffic.

## Choosing a container image

For a robot simulation, use one of these. Choose by policy:

| Policy | Container image | Simulator |
|---|---|---|
| SmolVLA, π0.5 | `libero-lerobot` | LIBERO, as LeRobot runs it |
| GR00T N1.7 | `libero-groot` | LIBERO, as Isaac-GR00T runs it |
| GR00T N1.6 | `robocasa-groot` | RoboCasa, as Isaac-GR00T runs it |

The two LIBERO images give different results, so do not swap them.

Find the full names and instructions in
[`images/simulators`](https://github.com/sima-neat/vulcan/tree/develop/images/simulators) (SiMa
only).

To use your own container image:

- Build it for `linux/amd64`.
- Put it in Vulcan's registry or a public one. The workflow cannot sign in anywhere else.
- If it draws on the GPU, set `NVIDIA_DRIVER_CAPABILITIES` to include `graphics`.

Always give the digest (`@sha256:…`), so that every run uses the same version.

If you do not need a container, leave out `image`. `gpu_command` then runs directly on the
machine.

## Preparing the DevKit

If the DevKit must download or install something first, do it in `devkit_setup`:

```yaml
    with:
      devkit_setup: ./my_setup.sh # Your own script.
      setup_minutes: 20
```

The GPU machine costs money, and it starts only after the setup succeeds.

The setup runs in the same folder as `devkit_command`, so `devkit_command` finds the files it
made. DevKits are shared and are not cleaned between jobs. Delete anything the next user should
not see.

### Using credentials in the setup

Only `devkit_setup` gets credentials. The other two commands never do.

**Files from an earlier job in the same run:** download them through the GitHub API, with the
token in `GH_TOKEN`. The `gh` program may be missing on a DevKit.

**AWS:** add these two lines to the job:

```yaml
    permissions:
      actions: read
      contents: read
      id-token: write # 1. Lets the setup prove to AWS which job it is.
    with:
      devkit_environment: production # 2. The GitHub environment that your AWS role trusts.
```

The setup can then get a GitHub OIDC token, using `ACTIONS_ID_TOKEN_REQUEST_URL` and
`ACTIONS_ID_TOKEN_REQUEST_TOKEN`, and exchange it for AWS credentials. If your AWS role does not
ask for an environment, leave out line 2.

To keep credentials safe:

- Do not add other permissions to the job. The setup gets all of them.
- Do not save credentials in the checkout or in `GITHUB_ENV`. `devkit_command` could read them.
- Delete them at the end of the setup.

## Saving files

Give the path of the files to save:

| To save files from | Set | Then use this output |
|---|---|---|
| The GPU machine | `artifact_path` | `gpu_artifact` |
| The DevKit | `devkit_artifact_path` | `devkit_artifact` |

Files that a container writes are lost when it ends, unless they are in a mounted folder:

```yaml
      gpu_command: |
        install -d -m 0777 out # The container may run as another user.
        docker run … -v "$PWD/out:/out" "$IMAGE" python /repo/my_simulation.py --output /out
      artifact_path: out
```

The workflow saves the files even if the run fails. In a public repository, anyone signed in to GitHub
can download them.

The output holds the name of the saved artifact. Use it to get the files in a later job:

```yaml
  report:
    needs: simulate
    if: ${{ !cancelled() }} # Also run after a failure.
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
| `devkit_command` | | Starts the policy server on the DevKit |
| `gpu_command` | | Runs the simulation on the GPU machine |
| `image` | none | Container image for `gpu_command` |
| `devkit_setup` | none | Prepares the DevKit |
| `devkit_environment` | none | GitHub environment of the DevKit job |
| `artifact_path` | none | Files to save from the GPU machine |
| `devkit_artifact_path` | none | Files to save from the DevKit |
| `open_link` | `false` | Let all traffic pass between the two machines, see [Sending other traffic](#sending-other-traffic-open_link) |
| `speed_mbit` | `100` | Speed limit in each direction, in Mbit/s. At most 800, see [Link speed](#link-speed) |
| **Time limits** | | |
| `timeout_minutes` | `30` | For `gpu_command`, including the wait for the policy server. At most 75 |
| `ready_seconds` | `300` | For the policy server to start. Not used with `open_link` |
| `setup_minutes` | `20` | For `devkit_setup`. At most 60 |
| **Machines** | | |
| `vulcan_env` | `staging` | `staging` or `production`, for both machines |
| `capacity` | `moderate` | Size of the GPU machine, see [GPU profile](vulcan-runner-profiles.md#gpu-profile) |
| `devkit_labels` | `["modalix-som-16gig"]` | Labels the DevKit must have, such as its memory size |
| `name` | `link` | A different name for each call, if one workflow calls this more than once |

## When something goes wrong

| What you see | Cause | What to do |
|---|---|---|
| The GPU job never starts | Other jobs are using all of the environment's GPU machines | Wait |
| | Your repository may not use GPU machines | See [Before you start](#before-you-start) |
| `did not connect within … seconds` | One machine was busy for too long | Run it again. In a matrix, set `max-parallel: 1` |
| `has no passwordless sudo` | This DevKit cannot open a tunnel | Tell the Vulcan team |
| `The policy server did not answer` | The server started too slowly, or does not listen on `POLICY_HOST` | Read the DevKit job's log. If it was only slow, raise `ready_seconds` |
| `The DevKit command ended with code …` | The policy server failed | Read the DevKit job's log |
| The GPU job is skipped | `devkit_setup` failed or took too long | Read the DevKit job's log |
| `The connection to the other machine was lost` | One machine disappeared | Run it again |
| `The time limit was reached` | `gpu_command` took too long | Raise `timeout_minutes`, or split the work into several runs |

If `gpu_command` fails, only the GPU job is marked as failed. The DevKit job still passes.

## Security

- **Private:** only the GPU machine can reach the policy server, or with `open_link`, only the
  two machines can reach each other. Neither machine can reach the other one's network.
- **New keys for each run:** the workflow deletes the tunnel and its keys at the end. If a job is
  killed first, a timer on the machine deletes them.
- **Hidden address:** the GPU machine's address is encrypted before it is sent, and is never
  printed.
- **Limited speed:** 100 Mbit/s unless the caller sets `speed_mbit`, to protect the lab's internet
  connection.

## Where the code is

For a robot evaluation, the parts come from three repositories:

```mermaid
flowchart LR
    subgraph models["sima-neat/models"]
        policy["<b>Policy server</b><br/>models/‹model›/scripts/accuracy.py"]
        host["<b>Evaluation program</b><br/>tools/simulator_hosts"]
    end
    subgraph vulcan["sima-neat/vulcan"]
        container["<b>Container image</b><br/>images/simulators/‹name›"]
        ami["<b>Machine image (AMI)</b><br/>images/gpu-runner"]
    end
    subgraph github["sima-neat/.github"]
        workflow["<b>This workflow</b><br/>vulcan-devkit-link.yml<br/>scripts/devkit_link.py"]
    end

    subgraph devkit["DevKit"]
        runpolicy["Policy server"]
    end
    subgraph gpu["GPU machine"]
        subgraph box["Container"]
            runhost["Evaluation program<br/>and simulator"]
        end
    end

    policy -->|checked out| runpolicy
    host -->|checked out| runhost
    container -->|downloaded| box
    ami -->|starts the machine| gpu
    workflow -->|runs the commands,<br/>opens the tunnel| gpu
    workflow --> devkit
    runhost <==>|tunnel| runpolicy
```

| Part | What it does | Owner |
|---|---|---|
| Policy server | Runs the compiled model on the DevKit | Models team |
| Evaluation program | Chooses the simulated tasks, runs them, and saves the results | Models team |
| Container image | Contains the simulator and its Python packages | Vulcan team |
| Machine image (AMI) | Contains the NVIDIA driver, Docker and the tunnel software | Vulcan team |
| This workflow | Starts both commands and manages the tunnel | Vulcan team |

The evaluation program is not inside the container image. Each run mounts it from a checkout of
`sima-neat/models`. It is not published there yet.

## Changing this workflow

1. Change `vulcan-devkit-link.yml` or `scripts/devkit_link.py` on a branch.
2. Run `python -m pytest tests/test_devkit_link.py`.
3. Test on real machines: in a repository that may use GPU machines, call the workflow with your
   branch name instead of `@main`.

A caller that pins the workflow to a commit also gets the script from that commit.
