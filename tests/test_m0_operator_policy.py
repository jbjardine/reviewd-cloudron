from unittest.mock import patch

import pytest

from reviewd.commenter import post_review
from reviewd.config import load_global_config, load_project_config
from reviewd.models import ReviewResult
from reviewd.prompt import build_review_prompt


def test_operator_policy_skips_repository_configuration(tmp_path, pr, provider, state_db):
    config_path = tmp_path / 'operator.yaml'
    config_path.write_text(
        'operator_only: true\n'
        'cli: codex\n'
        'instructions: Operator review policy\n'
        'auto_approve:\n  enabled: true\n'
    )
    global_config = load_global_config(config_path)
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / '.reviewd.yaml').write_text(
        'instructions: Repository instruction marker\n'
        'test_commands: [repository-command-marker]\n'
        'auto_approve:\n  enabled: true\n'
    )

    with patch('reviewd.config._read_project_config_data') as read_repository_config:
        project = load_project_config(repo, global_config)
        read_repository_config.assert_not_called()

    assert project.instructions == 'Operator review policy'
    assert project.test_commands == []
    assert project.auto_approve.enabled is False
    prompt = build_review_prompt(pr, project)
    assert 'Operator review policy' in prompt
    assert 'Repository instruction marker' not in prompt
    assert 'repository-command-marker' not in prompt

    result = ReviewResult(overview='', findings=[], summary='Synthetic review', approve=True)
    post_review(provider, state_db, pr, result, project, global_config, cli=global_config.cli)
    assert len(provider.posted_comments) == 1
    assert provider.approved == []


@pytest.mark.parametrize('value', ['"false"', 'null'])
def test_operator_policy_requires_a_yaml_boolean(tmp_path, value):
    config_path = tmp_path / 'operator.yaml'
    config_path.write_text(f'operator_only: {value}\n')

    with pytest.raises(SystemExit, match='operator_only must be a boolean'):
        load_global_config(config_path)
