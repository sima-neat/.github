# Publish an HTML test report

Use this composite action after the test step on the same Linux runner. It
uploads a static report to an S3 bucket you control. Supply the HTTPS base URL
of your own report viewer. The action does not create infrastructure, grant
public access or set a storage lifecycle.

## Usage

Use a trusted workflow with OIDC access restricted to the intended repository
and branch. Pin the action to a reviewed commit. Set the destination variables
in the calling repository. Keep sensitive configuration in GitHub secrets.
The report link appears in the job summary, so use this only where the
workflow audience may see that URL.

```yaml
permissions:
  contents: read
  id-token: write
steps:
  # Generate the report in a dedicated directory first.
  - name: Publish test report
    id: report
    if: ${{ !cancelled() && github.event_name == 'push' && github.ref_type == 'branch' && github.ref_name == github.event.repository.default_branch }}
    uses: sima-neat/.github/actions/publish-test-report@<reviewed-commit-sha>
    with:
      directory: ./output/report
      role-to-assume: ${{ secrets.REPORT_ROLE_ARN }}
      aws-region: ${{ vars.REPORT_REGION }}
      bucket: ${{ secrets.REPORT_BUCKET }}
      prefix: ${{ vars.REPORT_PREFIX }}
      report-base-url: ${{ vars.REPORT_BASE_URL }}
```

The runner needs Bash, Python 3.10 or newer with venv and pip, and network
access to install the pinned boto3 dependency. The publisher assumes the
bucket belongs to the role's account. Grant create-only object writes under
the caller's prefix. Use a dedicated report directory free of secrets.
The publisher includes all its files, including hidden files, and rejects
symlinks and Git checkouts. A standalone HTML file uploads by itself.

## Layout and metadata

For a directory, provide `index.html` or one top-level HTML file and its
relative assets. Each workflow attempt publishes once. Keep workflow names
distinct after lowercasing and replacing punctuation with hyphens.

Under `<prefix>/<owner>/<repo>/<workflow-slug>/<run-number>-<attempt>/`,
the action uploads assets under `files/` and creates `summary.json` last.
A failed upload leaves no completion marker. Retry with a new attempt.
A failed publication fails the step and says why. Set `continue-on-error: true`
on the step if it must not fail the job. Objects are stored with the content
type of their file extension.
The `url` output appends the same repository and run path to
`report-base-url`, without the S3 prefix.

By default only GitHub and entry file metadata are indexed. Optionally set
`metadata-schema` to a schema identifier matching a directory's `run.json`
and `metadata-format` to a display label. A matching document must supply
`generated` (Unix seconds), `run_id` (string), `summary.passed`,
`summary.total` and a `tests` array with `test_id` and `outcome`.
Failed and error test IDs are indexed. If they do not all fit in the 64 KiB
record, it lists the first ones and counts the rest in `failed_omitted`.
A run is recorded as passed only if `meta.exitstatus` is 0 and it has tests. A
failure or another exit status is recorded as failed. Anything else, such as an
interrupted run, gets no result. Set `max-age-days` to reject stale
structured reports at publish time. It defaults to zero (disabled).
