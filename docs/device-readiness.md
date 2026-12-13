# Device readiness for an eLxr build

Run **Device readiness** (`device-readiness.yml`) before moving the CRACKLS repos to
a new eLxr build. Enter the build as `deps/manifest.json` spells it, for example
`3.1.0_develop_B3393`. The run summary says which CI devices are on that build, and
the `device-readiness` artifact holds the same answer as JSON (`ready` is the
verdict). The run only reads. Updating a device stays a manual step.

A run that finishes is green even when devices are not ready; it then shows a
warning. A red run means the report could not be made.

## What is checked

- **DevKits.** Each entry in [`policies/device-readiness.json`](../policies/device-readiness.json)
  is a kind of device CI needs: its runner labels, how many must be online on the
  build, and who uses it. One DevKit can satisfy several entries. The build is the
  runner's firmware label, the one `vulcan-resolve-modalix-runner.yml` selects by. An
  official build is translated to its DevKit build with the same
  [compatibility map](modalix-runner-resolution.md).
- **Runner group.** `modalix-devkit-<platform>` exists and every listed repository
  can use it.
- **PCIe.** Core and this repository can use the `pcie-hosts` runner group. On the
  host labelled `<platform>-pcie-test`, the card reports this exact build and the
  host has a PCIe device for it.
- **PCIe host driver.** The report shows the loaded kernel module behind the device,
  with its version and the source fingerprint Linux keeps (`srcversion`), however it
  was installed. It is not ready when the module file installed on the host differs
  from the loaded one. To require a particular driver, copy its version or
  fingerprint from a report for a build known to work into `pcie_driver`.

The check logs in to the card with the key core CI keeps on the host and has no
password. After the card is flashed, run core's `pcie_host/scripts/pcie-setup.sh` on
the host once, or the report says the card refused the login. The check waits while
a core PCIe test is using the host.

When a repository changes the labels its device jobs ask for, update
`policies/device-readiness.json` too. Nothing checks this automatically.
