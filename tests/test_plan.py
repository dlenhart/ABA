import copy
import pytest
import yaml

from aba.plan import (
    PlanChangedSinceApproval,
    PlanInvalid,
    PlanNotApproved,
    SCHEMA_PATH,
    compute_plan_hash,
    load_plan,
    render_schema,
    require_approved_plan,
)
from tests.helpers import approve_plan, copy_valid_plan_repo, edit_plan


# --- plan model ---

@pytest.fixture()
def repo(tmp_path):
    return copy_valid_plan_repo(tmp_path / "repo", with_git=False)


def test_valid_fixture_loads(repo):
    plan = load_plan(repo)
    assert [item.id for item in plan.items] == ["I1", "I2"]
    assert len(plan.scenarios) == 2
    assert plan.scenarios_for("I2")[0].id == "S2"


def test_rejects_duplicate_yaml_keys(repo):
    path = repo / "aba" / "plan.yaml"
    path.write_text(path.read_text() + "app_kind: cli\n")
    with pytest.raises(PlanInvalid, match="duplicate key 'app_kind'"):
        load_plan(repo)


def _item(document, item_id):
    return next(item for item in document["items"] if item["id"] == item_id)


INVALID_EDITS = {
    "unknown-dependency": lambda d: _item(d, "I1").update(depends_on=["I9"]),
    "cycle": lambda d: _item(d, "I1").update(depends_on=["I2"]),
    "scenario-owned-twice": lambda d: _item(d, "I1").update(acceptance=["S1", "S2"]),
    "scenario-unowned": lambda d: d["scenarios"].append({"id": "S3", "description": "x", "steps": ["x"], "expected": "x"}),
    "item-without-acceptance": lambda d: _item(d, "I1").update(acceptance=[]),
    "dotdot-id": lambda d: _item(d, "I1").update(id="../x"),
    "slash-id": lambda d: _item(d, "I1").update(id="a/b"),
    "reserved-id": lambda d: (_item(d, "I2").update(depends_on=["final"]), _item(d, "I1").update(id="final")),
    "unsupported-service": lambda d: d.update(services=[{"name": "mysql", "version": "8"}]),
    "unknown-key": lambda d: d.update(surprise=True),
    "schema-version-2": lambda d: d.update(schema_version=2),
    "no-items": lambda d: d.update(items=[]),
}


@pytest.mark.parametrize("edit", INVALID_EDITS.values(), ids=INVALID_EDITS.keys())
def test_rejects_invalid_plan(repo, edit):
    edit_plan(repo, edit)
    with pytest.raises(PlanInvalid):
        load_plan(repo)


def test_dependency_order_is_topological_and_stable(repo):
    def reorder(document):
        first, second = document["items"]
        document["items"] = [second, first]
        document["items"].append({"id": "I3", "title": "t", "description": "d", "acceptance": ["S3"]})
        document["scenarios"].append({"id": "S3", "description": "x", "steps": ["x"], "expected": "x"})

    edit_plan(repo, reorder)
    assert [item.id for item in load_plan(repo).items_in_dependency_order()] == ["I1", "I2", "I3"]


def test_schema_file_is_current():
    assert SCHEMA_PATH.read_text() == render_schema()


# --- plan loader ---

def test_hash_has_prefix(repo):
    assert compute_plan_hash(repo).startswith("sha256:")


def test_hash_ignores_approved_block(repo):
    before = compute_plan_hash(repo)
    approve_plan(repo)
    assert compute_plan_hash(repo) == before


def test_hash_changes_when_plan_changes(repo):
    before = compute_plan_hash(repo)
    edit_plan(repo, lambda d: d.update(app_kind="api"))
    assert compute_plan_hash(repo) != before


def test_hash_changes_when_spec_doc_changes(repo):
    before = compute_plan_hash(repo)
    (repo / "docs" / "product" / "spec.md").write_text("# changed\n")
    assert compute_plan_hash(repo) != before


def test_hash_changes_when_doc_added(repo):
    before = compute_plan_hash(repo)
    (repo / "docs" / "architecture" / "decisions").mkdir()
    (repo / "docs" / "architecture" / "decisions" / "0001.md").write_text("adr\n")
    assert compute_plan_hash(repo) != before


def test_require_approved_rejects_missing_approval(repo):
    with pytest.raises(PlanNotApproved):
        require_approved_plan(repo)


def test_require_approved_rejects_changed_plan(repo):
    approve_plan(repo)
    (repo / "docs" / "product" / "spec.md").write_text("# changed after approval\n")
    with pytest.raises(PlanChangedSinceApproval):
        require_approved_plan(repo)


def test_require_approved_accepts_matching_hash(repo):
    approve_plan(repo)
    assert require_approved_plan(repo).approved.by == "tester"


def test_hash_covers_workbench_dockerfile(repo):
    before = compute_plan_hash(repo)
    (repo / "aba" / "workbench.Dockerfile").write_text("RUN echo hi\n")
    with_dockerfile = compute_plan_hash(repo)
    (repo / "aba" / "workbench.Dockerfile").write_text("RUN echo changed\n")
    assert len({before, with_dockerfile, compute_plan_hash(repo)}) == 3


# --- package (Plan 4) ---


def test_web_plan_requires_package(repo):
    edit_plan(repo, lambda d: d.pop("package"))
    with pytest.raises(PlanInvalid, match="needs `package`"):
        load_plan(repo)


def test_cli_plan_package_optional(repo):
    edit_plan(repo, lambda d: (d.pop("package"), d.update(app_kind="cli")))
    assert load_plan(repo).package is None


@pytest.mark.parametrize("port", [0, 65536])
def test_package_port_out_of_range(repo, port):
    edit_plan(repo, lambda d: d.update(package={"service": "web", "port": port}))
    with pytest.raises(PlanInvalid):
        load_plan(repo)


def test_hash_same_from_working_tree_and_commit(tmp_path):
    from aba.repository import CommitFiles, HardenedGit
    from aba.verify import IntegrityGuard
    from tests.helpers import run_git

    repo = copy_valid_plan_repo(tmp_path / "repo").resolve()
    (repo / "docs" / "product" / "flows").mkdir()
    (repo / "docs" / "product" / "flows" / "a.md").write_text("a")
    (repo / "docs" / "product" / "flows-b.md").write_text("b")  # sorts differently by path vs string
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "plan")
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    git = HardenedGit(repo, hooks, IntegrityGuard(repo))
    assert compute_plan_hash(repo, CommitFiles(git, git.head())) == compute_plan_hash(repo)


# --- stamping approval ---

STAMP_AT = __import__("datetime").datetime(2026, 12, 14, 12, 0, tzinfo=__import__("datetime").timezone.utc)


def test_stamp_approval_replaces_block_and_keeps_comments(repo):
    from aba.plan import stamp_approval

    approve_plan(repo)
    path = repo / "aba" / "plan.yaml"
    text = path.read_text()
    text = "# My plan, keep this comment\n" + text.replace("approved:", "# about approval\napproved:")
    text = text.replace("items:", "# the work\nitems:")
    path.write_text(text)
    edit_before = text
    stamp_approval(repo, "drew", STAMP_AT)
    after = path.read_text()
    assert after.startswith("# My plan, keep this comment\n")
    assert "# about approval\napproved:\n  by: \"drew\"" in after
    assert "# the work\nitems:" in after
    assert after.count("approved:") == 1
    # Everything outside the approval block is byte-for-byte unchanged.
    def without_block(t):
        lines = t.splitlines()
        start = lines.index("approved:")
        end = start + 1
        while end < len(lines) and lines[end].startswith("  "):
            end += 1
        return lines[:start] + lines[end:]
    assert without_block(after) == without_block(edit_before)


def test_stamp_approval_appends_when_missing(repo):
    from aba.plan import stamp_approval

    before = (repo / "aba" / "plan.yaml").read_text()
    approval = stamp_approval(repo, "drew", STAMP_AT)
    after = (repo / "aba" / "plan.yaml").read_text()
    assert after.startswith(before)
    assert approval.plan_hash == compute_plan_hash(repo)


def test_stamped_plan_is_approved(repo):
    from aba.plan import stamp_approval

    stamp_approval(repo, "drew \"quoted\"", STAMP_AT)
    approved = require_approved_plan(repo).approved
    assert approved.by == "drew \"quoted\"" and approved.at == STAMP_AT


def test_stamp_refuses_invalid_plan(repo):
    from aba.plan import stamp_approval

    edit_plan(repo, lambda d: d.update(items=[]))
    with pytest.raises(PlanInvalid):
        stamp_approval(repo, "drew", STAMP_AT)


# --- changing and removing finished scenarios (Plan 11) ---

def add_item(**fields):
    def change(document):
        document["items"].append({"id": "I3", "title": "t", "description": "d", "depends_on": ["I2"], "acceptance": [], **fields})
        if "S3" in fields.get("acceptance", ()):
            document["scenarios"].append({"id": "S3", "description": "x", "steps": ["x"], "expected": "x"})
    return change


def test_item_may_only_change_a_scenario(repo):
    edit_plan(repo, add_item(changes=["S1"]))  # I3 depends on I2, which depends on I1
    plan = load_plan(repo)
    assert [scenario.id for scenario in plan.scenarios_for("I3")] == ["S1"] and plan.owner_of("S1") == "I1"


@pytest.mark.parametrize("fields, message", [
    ({"changes": ["S9"]}, "changes unknown scenario 'S9'"),
    ({"changes": ["S1"], "depends_on": []}, "must depend on its owner, I1"),
    ({"removes": ["S1"]}, "needs a scenario of its own showing it's gone"),
    ({"removes": ["S1"], "changes": ["S2"]}, "needs a scenario of its own showing it's gone"),
    ({"acceptance": ["S3"], "changes": ["S1"], "removes": ["S1"]}, "both changes and removes S1"),
])
def test_bad_changes_are_refused(repo, fields, message):
    edit_plan(repo, add_item(**fields))
    with pytest.raises(PlanInvalid, match=message):
        load_plan(repo)


def test_removed_scenario_no_longer_lasts_and_cannot_be_changed_later(repo):
    edit_plan(repo, add_item(acceptance=["S3"], removes=["S1"]))
    plan = load_plan(repo)
    assert [scenario.id for scenario in plan.lasting_scenarios] == ["S2", "S3"]
    edit_plan(repo, lambda d: d["items"].append(
        {"id": "I4", "title": "t", "description": "d", "depends_on": ["I3"], "acceptance": [], "changes": ["S1"]}))
    with pytest.raises(PlanInvalid, match="which I3 removes"):
        load_plan(repo)


def built_so_far(repo, *item_ids):
    from aba.plan import BuiltWork

    built = BuiltWork()
    for item_id in item_ids:
        built = built.with_item(load_plan(repo), item_id)
    return built


def test_undeclared_and_declared_changes_to_finished_work(repo):
    from aba.plan import describe_declared_changes, find_undeclared_changes

    built = built_so_far(repo, "I1", "I2")
    edit_plan(repo, lambda d: d["scenarios"][0].update(expected="Something new"))
    assert "changes: [S1]" in find_undeclared_changes(built, load_plan(repo))[0]
    assert find_undeclared_changes(built_so_far(repo), load_plan(repo)) == []  # nothing finished yet
    edit_plan(repo, add_item(changes=["S1"]))
    assert find_undeclared_changes(built, load_plan(repo)) == []
    described = describe_declared_changes(built, load_plan(repo))
    assert len(described) == 1 and "expected after: Something new" in described[0] and "expected today: " in described[0]


def test_changed_steps_are_shown_too(repo):
    from aba.plan import describe_declared_changes

    built = built_so_far(repo, "I1", "I2")
    edit_plan(repo, lambda d: d["scenarios"][0].update(steps=["Type 500 characters"]))
    edit_plan(repo, add_item(changes=["S1"]))
    described = describe_declared_changes(built, load_plan(repo))[0]
    assert "steps after: Type 500 characters" in described and "expected" not in described


def test_declared_change_with_the_same_text_is_refused(repo):
    from aba.plan import find_undeclared_changes

    built = built_so_far(repo, "I1", "I2")
    edit_plan(repo, add_item(changes=["S1"]))
    assert "the same as before" in find_undeclared_changes(built, load_plan(repo))[0]


def test_finished_items_lists_cannot_change(repo):
    from aba.plan import find_undeclared_changes

    built = built_so_far(repo, "I1", "I2")
    edit_plan(repo, lambda d: d["items"][1].update(removes=["S1"]))  # I2 is finished and depends on I1
    assert "item I2 is already built, so its `removes` can't change" in find_undeclared_changes(built, load_plan(repo))[0]


def test_dropping_a_finished_scenario_points_to_removes(repo):
    from aba.plan import find_undeclared_changes

    built = built_so_far(repo, "I1", "I2")

    def drop_s2(document):
        document["scenarios"] = document["scenarios"][:1]
        document["items"][1]["acceptance"] = ["S9"]
        document["scenarios"].append({"id": "S9", "description": "x", "steps": ["x"], "expected": "x"})

    edit_plan(repo, drop_s2)
    assert any("`removes`" in finding and "S2" in finding for finding in find_undeclared_changes(built, load_plan(repo)))


# --- described services ---

def _described(**changes):
    service = {"name": "mysql", "image": "mysql:8.4", "port": 3306, "data": "/var/lib/mysql",
               "environment": {"MYSQL_PASSWORD": "{password}"}, "health": ["mysqladmin", "ping"],
               "connection": {"DATABASE_URL": "mysql://app:{password}@{host}:{port}/app"}}
    return {key: value for key, value in {**service, **changes}.items() if value is not None}


def test_accepts_any_described_service_next_to_a_built_in_one(repo):
    edit_plan(repo, lambda d: d.update(services=[{"name": "redis", "version": "7"}, _described()]))
    redis, mysql = load_plan(repo).services
    assert redis.connection_variables == ("REDIS_URL",) and mysql.connection_variables == ("DATABASE_URL",)


@pytest.mark.parametrize("image", ["mongo:8.0", "ghcr.io/acme/db:1", "localhost:5000/db:2", "db@sha256:" + "a" * 64])
def test_accepts_images_that_name_a_version(repo, image):
    edit_plan(repo, lambda d: d.update(services=[_described(image=image)]))
    assert load_plan(repo).services[0].image == image


@pytest.mark.parametrize("changes", [
    {"image": "mysql"}, {"image": "mysql:latest"}, {"image": "localhost:5000/db"}, {"image": "--privileged"}, {"image": "db@sha256:"},
    {"name": "postgres"}, {"name": "trial-db"}, {"name": "workbench"}, {"name": "My_SQL"}, {"port": 0},
    {"data": "data"}, {"data": "/"}, {"data": "/a/../b"}, {"data": "/a:/b"},
    {"connection": {}}, {"connection": None}, {"connection": {"PATH": "/x"}}, {"connection": {"NODE_OPTIONS": "x"}},
    {"connection": {"ABA_APP_URL": "x"}}, {"connection": {"DATABASE_URL": "{passwrod}"}},
    {"connection": {"DATABASE_URL": "{ password }"}}, {"connection": {"DATABASE_URL": "{admin-password}"}},
    {"connection": {"HTTP_PROXY": "x"}},
    {"privileged": True}, {"volumes": ["/:/host"]}, {"ports": ["3306:3306"]},
])
def test_refuses_unsafe_or_unclear_described_services(repo, changes):
    edit_plan(repo, lambda d: d.update(services=[_described(**changes)]))
    with pytest.raises(PlanInvalid):
        load_plan(repo)


def test_two_services_cannot_set_the_same_variable(repo):
    edit_plan(repo, lambda d: d.update(services=[{"name": "postgres", "version": "16"}, _described()]))
    with pytest.raises(PlanInvalid, match="duplicate connection variable 'DATABASE_URL'"):
        load_plan(repo)


def test_unknown_built_in_service_says_how_to_describe_it(repo):
    edit_plan(repo, lambda d: d.update(services=[{"name": "mysql", "version": "8"}]))
    with pytest.raises(PlanInvalid, match="describe it with `image`"):
        load_plan(repo)


@pytest.mark.parametrize("service", [{"name": ["x"], "version": "1"}, {"name": "postgres", "version": "latest"}])
def test_malformed_built_in_service_is_refused(repo, service):
    edit_plan(repo, lambda d: d.update(services=[service]))
    with pytest.raises(PlanInvalid):
        load_plan(repo)


def test_plans_approved_before_described_services_stay_approved():
    """The hash ABA computed for this Postgres plan before `services` could describe an image."""
    from tests.helpers import VALID_PLAN_FIXTURE

    assert compute_plan_hash(VALID_PLAN_FIXTURE) == "sha256:41f4b28aa2d5e967bde8063ac2db2bd4002f02f2b1492c110569a57418ae5e9b"
