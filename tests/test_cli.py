import json
import sys

import pytest
from conftest import SERVER

from draftlayer import config
from draftlayer.cli import main
from draftlayer.infer import infer


@pytest.fixture
def run(world, capsys):
    def go(command, *args):
        code = main([command, "--config", str(world.path), *args])
        out = capsys.readouterr()
        return code, out.out + out.err

    return go


def plan(run):
    return json.loads(run("show", "--json")[1])["plan"]


def test_review_and_commit(world, run):
    lead = world.agent("create_lead", name="Cy")
    world.agent("send_text", lead_id=lead["id"], message="hi\x1b[2J\x9b")
    world.agent("update_lead", lead_id=1, stage="won")
    _, shown = run("show")
    assert "(needs 1)" in shown and 'stage: "new" -> "won"' in shown
    assert "\x1b" not in shown and "\x9b" not in shown
    code, out = run("commit")
    assert code == 2 and "--plan" in out and world.saved() is None  # no terminal, no approval
    code, out = run("commit", "--plan", plan(run))
    assert code == 0 and "3 of 3" in out
    assert "empty" in run("show")[1]


def test_an_old_approval_does_not_cover_a_newer_draft(world, run):
    world.agent("update_lead", lead_id=1, stage="won")
    code = plan(run)
    world.agent("send_text", lead_id=1, message="surprise")
    assert run("commit", "--plan", code)[0] == 2
    assert world.saved() is None


def test_conflicts_block_until_a_person_decides(world, run):
    world.agent("update_lead", lead_id=1, stage="won")
    world.other("update_lead", lead_id=1, stage="lost")
    code, out = run("commit", "--plan", plan(run))
    assert code == 1 and "CONFLICT" in out
    assert run("overwrite", "1")[0] == 0
    assert '"lost" -> "won"' in run("show")[1]
    assert run("commit", "--plan", plan(run))[0] == 0
    assert world.saved()["leads"][0]["stage"] == "won"


def test_drop_and_discard(world, run):
    lead = world.agent("create_lead", name="Cy")
    world.agent("send_text", lead_id=lead["id"], message="hi")
    world.agent("update_lead", lead_id=1, stage="won")
    assert "dropped 2" in run("drop", "1")[1]
    assert run("discard")[0] == 0
    assert world.draft is None


def test_settling_an_interrupted_commit(world, run):
    lead = world.agent("create_lead", name="Cy")
    world.agent("send_text", lead_id=lead["id"], message="hi")

    def dies(tool, args):
        world.client.call(tool, args)
        raise ConnectionError("gone")

    world.commit(dies)
    assert "may or may not" in run("commit")[1]
    assert run("discard")[0] == 2
    assert run("settle", "1", "ran")[0] == 2  # needs the id
    assert run("settle", "1", "ran", "--id", "3")[0] == 0
    assert run("commit", "--plan", plan(run))[0] == 0
    assert world.saved()["sent"] == [{"to": "", "message": "hi"}]


def test_init_writes_a_config_that_loads(tmp_path, capsys):
    path = tmp_path / "d.toml"
    command = [sys.executable, str(SERVER), str(tmp_path / "x.json")]
    assert main(["init", "--config", str(path), "--", *command]) == 0
    cfg = config.load(path)
    assert cfg.command == command
    assert {n: t.kind for n, t in cfg.tools.items()} == {
        "get_lead": "get",
        "search_leads": "list",
        "create_lead": "create",
        "update_lead": "update",
        "delete_lead": "delete",
    }
    assert cfg.tool("send_text").kind == "action"
    assert main(["init", "--config", str(path), "--", *command]) == 2  # never overwrites


def test_names_with_a_second_verb_are_not_taken_for_reads(tmp_path):
    names = [
        "get_or_create_lead",
        "find_and_delete_leads",
        "list_leads",
        "search_and_send",
        "search_docs",
        "create_leads",
    ]
    path = tmp_path / "d.toml"
    path.write_text(infer([{"name": n} for n in names], ["x"]))
    cfg = config.load(path)
    assert {n for n in names if cfg.tool(n).kind != "action"} == {"list_leads", "search_docs"}
