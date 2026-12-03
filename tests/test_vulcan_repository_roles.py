from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def workflow(name: str) -> str:
    content = (WORKFLOWS / name).read_text(encoding="utf-8")
    if name == "vulcan-publish-artifacts.yml":
        content += (ROOT / "actions/vulcan-publish-artifacts/action.yml").read_text(encoding="utf-8")
    return content


def test_config_resolver_prefers_repository_role_over_owner_role() -> None:
    content = workflow("vulcan-resolve-config.yml")

    assert ".artifacts.publisher_repository_roles[$repository] // empty" in content
    assert 'artifact_publisher_role_arn="${repository_publisher_role_arn:-${owner_publisher_role_arn}}"' in content


def test_config_resolver_exposes_dataset_reader_contract() -> None:
    content = workflow("vulcan-resolve-config.yml")

    for output in ("dataset_bucket", "dataset_aws_region", "dataset_reader_role_arn"):
        assert f"{output}: ${{{{ steps.config.outputs.{output} }}}}" in content
    assert "emit dataset_bucket '.datasets.bucket'" in content
    assert "emit dataset_aws_region '.datasets.aws_region' us-west-2" in content
    assert "emit dataset_reader_role_arn '.datasets.reader_role_arn'" in content


def test_publish_workflows_enforce_registered_repository_role() -> None:
    for name in ("vulcan-publish-artifacts.yml", "vulcan-update-latest-artifacts.yml"):
        content = workflow(name)

        assert ".artifacts.publisher_repository_roles[$repository] // empty" in content
        assert 'registered_role_to_assume="${repository_role_to_assume:-${owner_role_to_assume}}"' in content
        assert '"${INPUT_ROLE_TO_ASSUME}" != "${registered_role_to_assume}"' in content
        assert 'role_to_assume="${registered_role_to_assume}"' in content


def test_publish_workflows_allow_only_registered_namespace_aliases() -> None:
    for name in ("vulcan-publish-artifacts.yml", "vulcan-update-latest-artifacts.yml"):
        content = workflow(name)

        assert ".artifacts.namespace_aliases[$repository] // []" in content
        assert "'$aliases | index($requested) != null'" in content
        assert "is not registered to '${SOURCE_REPOSITORY}'" in content
        assert 'artifact_namespace="${INPUT_ARTIFACT_NAMESPACE}"' in content


def test_composite_uses_supported_context_and_wrapper_forwards_variables() -> None:
    import re
    import yaml

    action_text = (ROOT / "actions/vulcan-publish-artifacts/action.yml").read_text()
    assert not re.search(r"\$\{\{\s*vars\.", action_text)
    action = yaml.safe_load(action_text)
    wrapper = yaml.safe_load((WORKFLOWS / "vulcan-publish-artifacts.yml").read_text())
    publish = next(step for step in wrapper["jobs"]["publish"]["steps"]
                   if step.get("name") == "Publish local artifacts to Vulcan")
    referenced = set(re.findall(r"\$\{\{ env\.(VULCAN_\w+) \}\}", action_text))
    assert len(referenced) == 10
    for variable in referenced:
        assert publish["env"][variable] == "${{ vars." + variable + " }}"
    assert action["runs"]["using"] == "composite"
