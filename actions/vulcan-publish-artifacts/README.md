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
symlinks are rejected. A missing, empty, or whitespace-only `local_path`, a missing
directory, or a file path fails before AWS credentials are configured. Sign and
qualify the files before invoking the action.

```yaml
permissions:
  contents: read
  id-token: write
steps:
  # Build, qualify and stage public files first.
  - name: Publish directly from this runner
    uses: sima-neat/.github/actions/vulcan-publish-artifacts@<commit>
    # Forward variables at the workflow step; vars is unavailable inside composites.
    env:
      VULCAN_ARTIFACT_BUCKET: ${{ vars.VULCAN_ARTIFACT_BUCKET }}
      VULCAN_ARTIFACT_PUBLISHER_ROLE_ARN: ${{ vars.VULCAN_ARTIFACT_PUBLISHER_ROLE_ARN }}
      VULCAN_ARTIFACT_KMS_KEY_ID: ${{ vars.VULCAN_ARTIFACT_KMS_KEY_ID }}
      VULCAN_ARTIFACT_CLOUDFRONT_DISTRIBUTION_ID: ${{ vars.VULCAN_ARTIFACT_CLOUDFRONT_DISTRIBUTION_ID }}
      VULCAN_ARTIFACT_BASE_URL: ${{ vars.VULCAN_ARTIFACT_BASE_URL }}
      VULCAN_CONFIG_S3_URI: ${{ vars.VULCAN_CONFIG_S3_URI }}
      VULCAN_CONFIG_READER_ROLE_ARN: ${{ vars.VULCAN_CONFIG_READER_ROLE_ARN }}
      VULCAN_DEV_AWS_ACCOUNT_ID: ${{ vars.VULCAN_DEV_AWS_ACCOUNT_ID }}
      VULCAN_STAGING_AWS_ACCOUNT_ID: ${{ vars.VULCAN_STAGING_AWS_ACCOUNT_ID }}
      VULCAN_PRODUCTION_AWS_ACCOUNT_ID: ${{ vars.VULCAN_PRODUCTION_AWS_ACCOUNT_ID }}
    with:
      environment_name: production
      local_path: ${{ runner.temp }}/public-package
      artifact_folder: neat-minimal
      min_artifact_count: 12
```

The local directory is not deleted. The AWS credentials action cleans up at job
end, not when this composite action returns. Publisher credentials replace any
previously configured AWS credentials and remain available to subsequent steps;
the previous credentials are not restored. The action also writes `AWS_REGION`,
`ARTIFACT_BUCKET`, `SSE_KMS_KEY_ID`, `CLOUDFRONT_DISTRIBUTION_ID`,
`ARTIFACT_BASE_URL`, and `ARTIFACT_NAMESPACE` to the job environment. Later steps
inherit those values.

Direct publication gives the build job the registered environment and
`id-token: write`. Any step in that job can request the publisher role, including
steps before this action runs. Clearing credentials after publication does not
restore isolation between build and publication. Use direct publication only
when all code and actions in the job are trusted to hold publisher access. Use
the transport workflow in a separate job when that isolation is required.

Publication failure fails the caller's job; diagnostic logs can still be uploaded
separately with `if: always()`. This action does not advance the SDK's shared
latest pointer.


The transport workflow pins the composite action to an immutable commit. Pinning
the workflow therefore also fixes its publisher implementation; updates require
an explicit action-pin change. When changing the action, update and review that
pin with the wrapper. Keep a commit containing the action available before
referencing it from the wrapper.

To validate the transport path after merge, use a trusted, registered caller
repository and its staging environment. In a dedicated test branch:

1. Create a small public text file and a `SHA256SUMS` file. Upload those two files
   with `actions/upload-artifact`, using a unique name such as
   `vulcan-transport-smoke-${{ github.run_id }}`.
2. Call `vulcan-publish-artifacts.yml` at the merged commit from a separate job
   that needs the upload job. Set `environment_name: staging`, `artifact_pattern`
   to that same name, `artifact_folder: transport-smoke`, `min_artifact_count: 2`,
   and `cleanup_github_artifacts: true`. Leave source branch/commit unset so the
   publisher uses the test branch and run commit. Forward the required permissions
   (`contents: read`, `actions: write`, `id-token: write`).
3. Confirm the publication and CloudFront checks pass. Download the text file,
   checksum file, and generated `manifest.json` from the logged publication URL;
   verify the downloaded checksum and manifest against the original file.
4. Confirm the matching temporary GitHub artifact has been deleted from the run.

This test exercises transport, wrapper delegation, publication, and cleanup. It
does not call a latest-pointer workflow. It does write a test-branch package and
update the repository branch index, so use staging rather than production. The
successful SDK direct-publication run does not replace this transport check.
