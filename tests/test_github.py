import subprocess
from datetime import date
from pathlib import Path

import pytest

import github
from github import (
    GitHubError,
    fetch_merged,
    fetch_others,
    others_search_query,
)


@pytest.mark.parametrize(
    "fetch",
    [lambda: fetch_merged([], date(2026, 10, 27)), lambda: fetch_others([])],
)
def test_fetch_without_repos_returns_empty_without_calling_gh(monkeypatch, fetch):
    def fail(*_args, **_kwargs):
        pytest.fail("gh must not be called")

    monkeypatch.setattr(github.subprocess, "run", fail)

    assert fetch() == {"issueCount": 0, "nodes": []}


@pytest.fixture
def graphql_calls(monkeypatch):
    calls = []

    def fake(query_path, variables, required):
        calls.append((query_path.name, variables, required))
        return {"search": {"issueCount": 1, "nodes": []}}

    monkeypatch.setattr(github, "_graphql", fake)
    return calls


def test_fetch_contributed_repos_returns_the_connection(monkeypatch):
    calls = []
    contributed = {"totalCount": 0, "nodes": []}

    def fake(query_path, variables, required):
        calls.append((query_path.name, variables, required))
        return {"viewer": {"repositoriesContributedTo": contributed}}

    monkeypatch.setattr(github, "_graphql", fake)

    assert github.fetch_contributed_repos() == contributed
    assert calls == [("contributed_repos.graphql", {}, {"viewer"})]


@pytest.fixture
def activity_calls(monkeypatch):
    """Fake GitHub with 3 authored, 7 reviewed and 1 requested pull requests."""
    found = {
        github.AUTHORED_QUERY: ["a0", "a1", "a2"],
        github.REVIEWED_QUERY: [f"r{i}" for i in range(7)],
        github.REQUESTED_QUERY: ["q0"],
    }
    calls = []

    def fake(query_path, variables, required):
        calls.append((query_path.name, variables, required))
        if query_path.name == "activity_search.graphql":
            ids = found[variables["q"]]
            search = {"issueCount": len(ids) + 10, "nodes": [{"id": i} for i in ids]}
            return {"viewer": {"login": "me"}, "search": search}
        return {"nodes": [{"id": i, "number": i} for i in variables["ids"]]}

    monkeypatch.setattr(github, "_graphql", fake)
    return calls


def test_fetch_activity_sends_each_search_separately(activity_calls):
    github.fetch_activity()

    searches = [c for c in activity_calls if c[0] == "activity_search.graphql"]
    assert sorted(c[1]["q"] for c in searches) == sorted(
        [
            "is:pr is:open author:@me sort:updated-desc",
            "is:pr is:open reviewed-by:@me -author:@me sort:updated-desc",
            (
                "is:pr is:open review-requested:@me -reviewed-by:@me"
                " -author:@me sort:updated-desc"
            ),
        ]
    )
    assert all(c[1]["limit"] == 50 for c in searches)
    assert all(c[2] == {"viewer", "search"} for c in searches)


def test_fetch_activity_loads_details_in_chunks(activity_calls):
    github.fetch_activity()

    details = [c for c in activity_calls if c[0] == "activity.graphql"]
    assert sorted(len(c[1]["ids"]) for c in details) == [3, 8]
    assert all(c[2] == {"nodes"} for c in details)


def test_fetch_activity_puts_details_under_their_search(activity_calls):
    data = github.fetch_activity()

    assert data["viewer"] == {"login": "me"}
    assert data["authored"] == {
        "issueCount": 13,
        "nodes": [{"id": i, "number": i} for i in ["a0", "a1", "a2"]],
    }
    assert data["reviewed"]["issueCount"] == 17
    assert [n["id"] for n in data["reviewed"]["nodes"]] == [f"r{i}" for i in range(7)]
    assert data["requested"]["nodes"] == [{"id": "q0", "number": "q0"}]


def test_fetch_activity_skips_empty_search_nodes(monkeypatch):
    def fake(query_path, variables, _required):
        if query_path.name == "activity_search.graphql":
            search = {"issueCount": 3, "nodes": [None, {}, {"id": "p"}]}
            return {"viewer": {"login": "me"}, "search": search}
        return {"nodes": [{"id": i} for i in variables["ids"]]}

    monkeypatch.setattr(github, "_graphql", fake)

    data = github.fetch_activity()

    assert data["authored"]["nodes"] == [{"id": "p"}]


def test_fetch_activity_fails_when_details_cannot_be_read(monkeypatch):
    # GitHub answers an unreadable node ID with errors, which _graphql raises.
    def fake(query_path, _variables, _required):
        if query_path.name == "activity_search.graphql":
            search = {"issueCount": 1, "nodes": [{"id": "gone"}]}
            return {"viewer": {"login": "me"}, "search": search}
        raise GitHubError(query_path.name, detail="Could not resolve to a node")

    monkeypatch.setattr(github, "_graphql", fake)

    with pytest.raises(GitHubError, match="Could not resolve"):
        github.fetch_activity()


@pytest.mark.parametrize(
    ("fetch", "query_file", "query"),
    [
        (
            lambda: fetch_others(["o/a"]),
            "open_prs.graphql",
            (
                "is:pr is:open -author:@me -reviewed-by:@me -review-requested:@me"
                " sort:updated-desc repo:o/a"
            ),
        ),
        (
            lambda: fetch_merged(["o/a"], date(2026, 10, 27)),
            "merged_prs.graphql",
            "is:pr is:merged sort:updated-desc merged:>=2026-10-27 repo:o/a",
        ),
    ],
)
def test_fetch_with_repos_returns_the_search(graphql_calls, fetch, query_file, query):
    assert fetch() == {"issueCount": 1, "nodes": []}
    assert graphql_calls == [(query_file, {"q": query, "limit": 100}, {"search"})]


def test_others_search_query_adds_repo_qualifiers():
    query = others_search_query(["o/a", "o/b"])

    assert query.endswith(" repo:o/a repo:o/b")


def test_others_search_query_rejects_empty_repos():
    with pytest.raises(ValueError, match="must not be empty"):
        others_search_query([])


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


@pytest.mark.parametrize(
    ("run", "message"),
    [
        (lambda: _completed(1, stderr="HTTP 502"), "failed \\(exit 1\\): HTTP 502"),
        (lambda: _completed(stdout="<html>"), "non-JSON"),
        (
            lambda: _completed(stdout='{"errors": [{"message": "bad"}]}'),
            "GraphQL errors: bad",
        ),
        (lambda: _completed(stdout='{"data": {}}'), "missing \\['search'\\]"),
        (lambda: _completed(stdout='{"data": null}'), "missing \\['search'\\]"),
    ],
)
def test_graphql_failures_raise_github_error(monkeypatch, run, message):
    monkeypatch.setattr(github.subprocess, "run", lambda *_a, **_k: run())

    with pytest.raises(GitHubError, match=message):
        github._graphql(Path("q.graphql"), {}, {"search"})


def test_graphql_passes_ints_with_capital_f_and_strings_with_lowercase_f(monkeypatch):
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        assert kwargs["timeout"] == github.GH_TIMEOUT_SECONDS
        return _completed(stdout='{"data": {"search": {}}}')

    monkeypatch.setattr(github.subprocess, "run", run)

    data = github._graphql(Path("q.graphql"), {"q": "@me", "limit": 5}, {"search"})

    assert commands[0] == [
        "gh",
        "api",
        "graphql",
        "-F",
        "query=@q.graphql",
        "-f",
        "q=@me",
        "-F",
        "limit=5",
    ]
    assert data == {"search": {}}


def test_graphql_passes_lists_as_repeated_array_fields(monkeypatch):
    commands = []

    def run(command, **_kwargs):
        commands.append(command)
        return _completed(stdout='{"data": {"nodes": []}}')

    monkeypatch.setattr(github.subprocess, "run", run)

    github._graphql(Path("q.graphql"), {"ids": ["A", "B"]}, {"nodes"})

    assert commands[0][5:] == ["-f", "ids[]=A", "-f", "ids[]=B"]


def test_graphql_timeout_raises_github_error(monkeypatch):
    def timeout(*_args, **_kwargs):
        command = ["gh"]
        raise subprocess.TimeoutExpired(command, github.GH_TIMEOUT_SECONDS)

    monkeypatch.setattr(github.subprocess, "run", timeout)

    with pytest.raises(GitHubError, match="timed out"):
        github._graphql(Path("q.graphql"), {}, {"search"})
