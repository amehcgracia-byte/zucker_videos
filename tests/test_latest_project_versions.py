from server.projects import latest_project_versions


def row(name, path, modified):
    return {
        "name": name,
        "path": path,
        "modified_at": modified,
    }


def test_latest_version_is_selected():
    old = row("Concert", "/owner/Concert.zuckervid", "2026-12-01")
    new = row("Concert", "/owner/Concert-2.zuckervid", "2026-12-19")
    assert latest_project_versions([old, new]) == [new]


def test_distinct_projects_remain_visible():
    a = row("Concert", "/owner/A.zuckervid", "2026-12-01")
    b = row("Rehearsal", "/owner/B.zuckervid", "2026-12-19")
    assert len(latest_project_versions([a, b])) == 2


def test_distinct_locations_are_not_merged():
    a = row("Concert", "/owner-a/A.zuckervid", "2026-12-01")
    b = row("Concert", "/owner-b/B.zuckervid", "2026-12-19")
    assert len(latest_project_versions([a, b])) == 2


def test_original_project_records_are_preserved():
    projects = [
        row("Concert", "/owner/A.zuckervid", "2026-12-01"),
        row("Concert", "/owner/B.zuckervid", "2026-12-19"),
    ]
    latest_project_versions(projects)
    assert len(projects) == 2
