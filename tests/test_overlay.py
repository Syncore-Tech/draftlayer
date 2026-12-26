from dataclasses import replace

from draftlayer.config import Tool
from draftlayer.overlay import find_items, find_record, payload
from draftlayer.store import mentions, substitute


def test_nothing_reaches_the_server_until_commit(world):
    lead = world.agent("create_lead", name="Cy")
    world.agent("update_lead", lead_id=1, stage="won")
    world.agent("delete_lead", lead_id=2)
    world.agent("send_text", lead_id=lead["id"], message="hi")
    world.agent("some_unknown_tool", x=1)
    assert world.saved() is None


def test_the_agent_reads_its_own_changes(world):
    world.agent("update_lead", lead_id=1, stage="qualified")
    world.agent("update_lead", lead_id=1, owner="lee")
    lead = world.agent("get_lead", lead_id=1)
    assert (lead["stage"], lead["owner"], lead["phone"]) == ("qualified", "lee", "555-0101")
    found = world.agent("search_leads", query="ana")["leads"]
    assert [(x["id"], x["stage"]) for x in found] == [(1, "qualified")]


def test_a_drafted_record_can_be_used_at_once(world):
    lead = world.agent("create_lead", name="Cy", stage="new")
    assert isinstance(lead["id"], int) and lead["id"] < 0  # this server wants numbers
    world.agent("update_lead", lead_id=lead["id"], stage="won")
    assert world.agent("get_lead", lead_id=lead["id"])["stage"] == "won"
    assert '"Cy"' in world.notes("search_leads", query="cy")


def test_a_deleted_record_is_gone_for_the_agent(world):
    world.agent("delete_lead", lead_id=2)
    assert "deleted in the current draft" in world.agent("get_lead", lead_id=2)
    assert "deleted in the current draft" in world.agent("update_lead", lead_id=2, stage="x")
    assert [x["id"] for x in world.agent("search_leads")["leads"]] == [1]


def test_a_search_that_no_longer_finds_a_changed_record_says_so(world):
    world.agent("update_lead", lead_id=1, name="Zoe")
    assert world.agent("search_leads", query="zoe")["leads"] == []
    assert '"Zoe"' in world.notes("search_leads", query="zoe")


def test_held_actions_do_not_claim_success(world):
    assert "has NOT run" in world.notes("send_text", lead_id=1, message="hi")


def test_changing_a_record_that_does_not_exist_drafts_nothing(world):
    assert "Nothing was drafted" in world.agent("update_lead", lead_id=99, stage="x")
    assert world.draft is None


def test_a_decision_based_on_an_old_read_is_refused_once(world):
    world.agent("get_lead", lead_id=1)
    world.other("update_lead", lead_id=1, stage="lost")
    answer = world.agent("update_lead", lead_id=1, owner="lee")
    assert "changed by someone else" in answer and '"lost"' in answer
    assert world.agent("update_lead", lead_id=1, owner="lee")["stage"] == "lost"


def test_reads_that_cannot_show_the_draft_say_so(world):
    report = {"lead_report": Tool("lead_report", "read")}
    world.overlay.config = replace(world.config, tools={**world.config.tools, **report})
    answer = {"content": [{"type": "text", "text": "2 leads"}]}
    assert world.overlay.handle("lead_report", {}, lambda *_: answer) == answer
    world.agent("delete_lead", lead_id=1)
    assert "not in it" in world.overlay.handle("lead_report", {}, lambda *_: answer)["content"][1]["text"]


def test_plain_text_answers_get_a_note_instead(world):
    world.agent("update_lead", lead_id=1, stage="won")
    text = {"content": [{"type": "text", "text": "Ana Reyes, new"}]}
    res = world.overlay.handle("search_leads", {}, lambda *_: text)
    assert res["content"][0]["text"] == "Ana Reyes, new"
    assert "not shown" in res["content"][1]["text"] and "won" in res["content"][1]["text"]


def test_notes_are_never_hidden_behind_structured_content(world):
    def structured(tool, args):
        res = world.client.call(tool, args)
        return {"content": [], "structuredContent": payload(res)}

    lead = {"lead_id": 1}
    for tool, args in [
        ("update_lead", {**lead, "stage": "won"}),
        ("get_lead", lead),
        ("search_leads", {}),
        ("send_text", {**lead, "message": "hi"}),
        ("create_lead", {"name": "Cy"}),
    ]:
        res = world.overlay.handle(tool, args, structured)
        assert "structuredContent" not in res
        assert "[draftlayer]" in res["content"][-1]["text"] and len(res["content"]) == 2


def test_config_shapes_of_a_change():
    args = {"id": 1, "fields": {"a": 2}, "note": "x"}
    assert Tool("t", "update", id_arg="id", patch_arg="fields").changes(args) == {"a": 2}
    assert Tool("t", "update", id_arg="id", rename={"note": "n"}).changes({"id": 1, "note": "x"}) == {
        "n": "x"
    }
    assert Tool("t", "update", id_arg="id", set={"done": True}).changes({"id": 1}) == {"done": True}


def test_finding_records():
    a, b = {"id": 1}, {"id": 2}
    assert find_items([a, b], "", "id") == [a, b]
    assert find_items({"total": 2, "rows": [a]}, "", "id") == [a]
    assert find_items({"rows": [a], "others": [b]}, "", "id") is None  # ambiguous
    assert find_items({"x": {"rows": [a]}}, "x.rows", "id") == [a]
    assert find_record({"lead": a}, "", "id", "1") == a
    assert find_record({"lead": a}, "", "id", "2") is None
    assert find_record("text", "", "id", "2") is None


def test_substitution():
    ids = {"draft-lead-1": 7, "draft-lead-12": 8, -900000003: 9}
    value = {"to": -900000003, "text": "see /draft-lead-12 and /draft-lead-1", "n": [True, 1]}
    assert substitute(value, ids) == {"to": 9, "text": "see /8 and /7", "n": [True, 1]}
    assert mentions(value, "draft-lead-1") and mentions(value, -900000003)
    assert not mentions({"a": -90000000, "b": "draft"}, "draft-lead-1")
