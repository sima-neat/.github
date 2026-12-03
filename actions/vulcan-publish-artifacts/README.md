# Publish local artifacts to Vulcan

Publish a prepared directory directly from the runner that built it. No GitHub
artifact upload or second runner is needed. The action uses the same publication
implementation as `vulcan-publish-artifacts.yml`, including registered repository
roles/namespaces, metadata-resource checksums, manifest/index updates, and
CloudFront verification. The reusable workflow remains available for callers
that need to transport GitHub artifacts between jobs.

Use a trusted push job with the registered GitHub environment. It needs
`contents: read` and `id-token: write`; existing repository/environment Vulcan
variables and OIDC roles apply. It does not use the EC2 instance profile to widen
publication access. Prepare a directory containing only public release files;
symlinks are rejected. Sign and qualify the files before invoking the action.

```yaml
permissions:
  contents: read
  id-token: write
steps:
  # Build, qualify and stage public files first.
  - name: Publish directly from this runner
    uses: sima-neat/.github/actions/vulcan-publish-artifacts@<commit>
    with:
      environment_name: production
      local_path: ${{ runner.temp }}/public-package
      artifact_folder: neat-minimal
      min_artifact_count: 12
```

The local directory is not deleted. Credential cleanup runs through the AWS
credentials action. Publication failure fails the caller's job; diagnostic logs
can still be uploaded separately with `if: always()`. This action does not advance
the SDK's shared latest pointer.
