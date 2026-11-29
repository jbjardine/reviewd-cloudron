import json
from dataclasses import replace

import httpx
import pytest
import respx

from reviewd import daemon
from reviewd.cloudron_publisher import Publisher
from reviewd.models import CLI, Finding, GitlabConfig, ReviewResult, Severity
from reviewd.providers.gitlab import GitlabProvider, GitlabReviewUnavailableError, GitlabRevision

ORIGIN = 'https://gitlab.example.test/gitlab'
MRS = f'{ORIGIN}/api/v4/projects/team%2Fmy-repo/merge_requests'
MR = f'{MRS}/42'
REVISION = GitlabRevision(123, 'a' * 40, 'b' * 40, 'c' * 40)
FILES = [{'old_path': 'old.py', 'new_path': 'new.py', 'diff': '@@ -1 +1 @@\n-before\n+after\n'}]


def version(revision):
    return {
        'id': revision.version_id,
        'base_commit_sha': revision.base_sha,
        'start_commit_sha': revision.start_sha,
        'head_commit_sha': revision.head_sha,
        'state': 'collected',
        'real_size': '1',
    }


def gitlab_routes(api, current, *, fork=False):
    api.get(MR).mock(
        side_effect=lambda request: httpx.Response(
            200,
            json={
                'iid': 42, 'state': 'opened', 'title': 'Synthetic merge request', 'author': {'username': 'test-author'},
                'source_project_id': 21 if fork else 22, 'target_project_id': 22,
                'source_branch': 'shared', 'target_branch': 'main',
                'sha': current[0].head_sha, 'diff_refs': current[0].position,
                'web_url': f'{ORIGIN}/-/merge_requests/42',
            },
        )
    )
    api.get(f'{MR}/versions', params={'per_page': '1'}).mock(
        side_effect=lambda request: httpx.Response(200, json=[version(current[0])])
    )
    if not fork:
        api.get(MRS.removesuffix('/merge_requests')).respond(
            200, json={'id': 22, 'visibility': 'private', 'archived': False},
        )
        api.get(f'{ORIGIN}/api/v4/user').respond(200, json={'id': 7})
        api.get(f'{MR}/discussions').respond(200, json=[])


@pytest.fixture
def operator_config(global_config, pr):
    global_config.operator_only = True
    global_config.gitlab = GitlabConfig('synthetic-gitlab-token', ORIGIN)
    global_config.repos[0] = replace(global_config.repos[0], provider='gitlab', repo_slug=pr.repo_slug, cli=CLI.CODEX)
    pr.source_commit = REVISION.head_sha
    return global_config


def process(pr, config, state_db, project_config, *, dry_run=False):
    return daemon._process_pr(
        pr, config.repos[0], project_config, config, state_db, dry_run=dry_run,
        operator_publish=lambda provider, state, pr, revision, generate:
        Publisher(provider, state, pr, revision).publish(generate),
    )


def finding():
    return Finding(Severity.CRITICAL, 'Correctness', 'Example finding', 'new.py', 1, None, 'Synthetic issue', priority='P2')


def test_reviews_exact_version_and_retries_for_new_target_sha(
    monkeypatch, pr, state_db, project_config, operator_config,
):
    current = [REVISION]
    second = replace(REVISION, version_id=124, start_sha='d' * 40)
    received = []

    def review(revision, files, instructions):
        received.append((revision, files))
        return ReviewResult(overview='', findings=[finding()], summary='Synthetic review', approve=True)

    def no_checkout(*args, **kwargs):
        pytest.fail('Pinned review should not call the checkout-based reviewer')

    monkeypatch.setattr(daemon, 'review_gitlab_diff', review)
    monkeypatch.setattr(daemon, 'review_pr', no_checkout)
    with respx.mock(assert_all_called=False) as api:
        gitlab_routes(api, current)
        for item in (REVISION, second):
            api.get(f'{MR}/versions/{item.version_id}').respond(200, json={**version(item), 'diffs': FILES})
        posts = api.post(f'{MR}/discussions').mock(side_effect=lambda request: httpx.Response(
            201, json={'notes': [{'id': 20, **json.loads(request.content)}]},
        ))
        summaries = api.post(f'{MR}/notes').mock(side_effect=lambda request: httpx.Response(
            201, json={'id': 21, **json.loads(request.content)},
        ))
        deletes = api.delete(url__regex=rf'{MR}/notes/\d+').respond(204)

        process(pr, operator_config, state_db, project_config)
        process(pr, operator_config, state_db, project_config)
        current[0] = second
        process(pr, operator_config, state_db, project_config)

    assert received == [(REVISION, FILES), (second, FILES)]
    assert posts.call_count == summaries.call_count == 2
    assert deletes.call_count == 0
    for call, item in zip(posts.calls, (REVISION, second), strict=True):
        assert json.loads(call.request.content)['position'] == {
            **item.position, 'position_type': 'text', 'old_path': 'old.py', 'new_path': 'new.py', 'new_line': 1,
        }
        assert call.request.headers['Authorization'] == 'Bearer synthetic-gitlab-token'
    assert str(second.version_id) in json.loads(summaries.calls.last.request.content)['body']
    assert state_db.has_review(pr.repo_slug, pr.pr_id, second.state_key)


@pytest.mark.parametrize('with_old_notes', [False, True])
def test_changed_refs_prevent_every_mutation(
    monkeypatch, pr, state_db, project_config, operator_config, with_old_notes,
):
    current = [REVISION]
    if with_old_notes:
        state_db.record_comment(pr.repo_slug, pr.pr_id, 17)

    def review(revision, files, instructions):
        current[0] = replace(revision, version_id=124, base_sha='d' * 40)
        return ReviewResult(overview='', findings=[finding()], summary='Synthetic review')

    monkeypatch.setattr(daemon, 'review_gitlab_diff', review)
    with respx.mock(assert_all_called=False) as api:
        gitlab_routes(api, current)
        api.get(f'{MR}/versions/123').respond(200, json={**version(REVISION), 'diffs': FILES})
        process(pr, operator_config, state_db, project_config)
        assert all(call.request.method == 'GET' for call in api.calls)

    assert state_db.get_comment_ids(pr.repo_slug, pr.pr_id) == ([17] if with_old_notes else [])
    assert not state_db.has_review(pr.repo_slug, pr.pr_id, REVISION.state_key)


def test_dry_run_leaves_revision_available_for_review(monkeypatch, pr, state_db, project_config, operator_config):
    def review(revision, files, instructions):
        return ReviewResult(overview='', findings=[], summary='Synthetic review')

    monkeypatch.setattr(daemon, 'review_gitlab_diff', review)
    with respx.mock(assert_all_called=False) as api:
        gitlab_routes(api, [REVISION])
        api.get(f'{MR}/versions/123').respond(200, json={**version(REVISION), 'diffs': FILES})
        process(pr, operator_config, state_db, project_config, dry_run=True)
        assert all(call.request.method == 'GET' for call in api.calls)
    assert state_db.get_review_history(pr.repo_slug) == []


def test_one_shot_reviews_fork_from_target_project_without_a_checkout(monkeypatch, tmp_path, operator_config):
    def review(revision, files, instructions):
        assert revision == REVISION
        assert files == FILES
        return ReviewResult(overview='', findings=[], summary='Synthetic review')

    def no_checkout(*args, **kwargs):
        pytest.fail('Operator-only mode must not run checkout cleanup')

    monkeypatch.setattr(daemon, 'review_gitlab_diff', review)
    monkeypatch.setattr(daemon, 'cleanup_stale_worktrees', no_checkout)
    monkeypatch.setattr(daemon.signal, 'signal', lambda *args: None)
    operator_config.state_db = str(tmp_path / 'state.db')
    with respx.mock as api:
        gitlab_routes(api, [REVISION], fork=True)
        api.get(f'{MR}/versions/123').respond(200, json={**version(REVISION), 'diffs': FILES})
        daemon.review_single_pr(operator_config, operator_config.repos[0].name, 42, dry_run=True)
        assert all(call.request.method == 'GET' for call in api.calls)


@pytest.mark.parametrize(
    'override',
    [
        {'start_commit_sha': 'd' * 40},
        {'id': 124},
        {'state': 'overflow'},
        {'real_size': '2'},
        {'diffs': [{**FILES[0], 'collapsed': True}]},
        {'diffs': [{**FILES[0], 'diff': ''}]},
    ],
)
def test_rejects_incomplete_or_unbound_diff(override):
    with respx.mock as api:
        api.get(f'{MR}/versions/123').respond(200, json={**version(REVISION), 'diffs': FILES, **override})
        with pytest.raises(GitlabReviewUnavailableError):
            GitlabProvider(GitlabConfig('synthetic-token', ORIGIN), operator_only=True).load_review_diff(
                'team/my-repo', 42, REVISION,
            )


def test_pagination_on_same_origin_keeps_query():
    with respx.mock as api:
        api.get(MRS, params={'state': 'opened', 'per_page': '100'}).respond(
            200, json=[], headers={'Link': f'<{MRS}?page=2&state=opened>; rel="next"'},
        )
        api.get(f'{MRS}?page=2&state=opened').respond(200, json=[])
        assert GitlabProvider(GitlabConfig('synthetic-token', ORIGIN), operator_only=True).list_open_prs(
            'team/my-repo',
        ) == []


@pytest.mark.parametrize(
    'next_url',
    [
        'https://other.example.test/gitlab/api/v4/projects/team%2Fmy-repo/merge_requests?page=2',
        f'{MRS}/42',
        f'{MRS}?state=opened&per_page=100',
    ],
)
def test_pagination_guard_stops_before_another_request(next_url):
    with respx.mock as api:
        api.get(MRS).respond(200, json=[], headers={'Link': f'<{next_url}>; rel="next"'})
        with pytest.raises(GitlabReviewUnavailableError):
            GitlabProvider(GitlabConfig('synthetic-token', ORIGIN), operator_only=True).list_open_prs('team/my-repo')
        assert len(api.calls) == 1
