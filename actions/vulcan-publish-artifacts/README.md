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

The local directory is not deleted. Credential cleanup runs through the AWS
credentials action. Publication failure fails the caller's job; diagnostic logs
can still be uploaded separately with `if: always()`. This action does not advance
the SDK's shared latest pointer.
