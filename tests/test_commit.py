import random

import pytest

from draftlayer.commit import dependents
from draftlayer.store import digest


def test_commit_makes_the_draft_real_with_real_ids(world):
    lead = world.agent("create_lead", name="Cy", phone="555-0103")
    world.agent("update_lead", lead_id=lead["id"], stage="won")
    world.agent("send_text", lead_id=lead["id"], message=f"Your number is {lead['id']}")
    world.agent("delete_lead", lead_id=2)
    out = world.commit()
    assert (len(out.done), out.stopped, out.surprises) == (4, None, [])
    saved = world.saved()
    assert [(x["id"], x["name"], x["stage"]) for x in saved["leads"]] == [
        (1, "Ana Reyes", "new"),
        (3, "Cy", "won"),
    ]
    assert saved["sent"] == [{"to": "555-0103", "message": "Your number is 3"}]


def test_the_agent_can_keep_using_old_ids_after_the_commit(world):
    lead = world.agent("create_lead", name="Cy")
    world.commit()
    assert world.agent("get_lead", lead_id=lead["id"])["id"] == 3
    world.agent("update_lead", lead_id=lead["id"], stage="won")
    assert world.commit().stopped is None
    assert world.saved()["leads"][-1]["stage"] == "won"


def test_same_field_changed_by_someone_else_is_a_conflict(world):
    world.agent("update_lead", lead_id=1, stage="won")
    world.other("update_lead", lead_id=1, stage="lost")
    (conflict,) = world.check().conflicts
    assert "'new'" in conflict.what and "'lost'" in conflict.what


def test_other_fields_and_equal_changes_are_not_conflicts(world):
    world.agent("update_lead", lead_id=1, stage="won")
    world.other("update_lead", lead_id=1, stage="won", owner="lee")
    found = world.check()
    assert not found.conflicts and found.moved == ["lead 1: stage, owner"]


def test_deleting_something_that_changed_is_a_conflict(world):
    world.agent("delete_lead", lead_id=1)
    world.other("update_lead", lead_id=1, owner="lee")
    assert world.check().conflicts


def test_a_record_that_vanished_is_a_conflict(world):
    world.agent("update_lead", lead_id=1, stage="won")
    world.other("delete_lead", lead_id=1)
    assert world.check().conflicts[0].live is None


def test_records_read_but_not_written_are_reported_when_stale(world):
    world.agent("search_leads")
    world.agent("update_lead", lead_id=1, stage="won")
    world.other("update_lead", lead_id=2, stage="lost")
    found = world.check()
    assert not found.conflicts and found.stale == ["lead 2: stage"]


def test_dropping_takes_dependents_along(world):
    lead = world.agent("create_lead", name="Cy")
    world.agent("update_lead", lead_id=lead["id"], stage="won")
    world.agent("send_text", lead_id=lead["id"], message="hi")
    world.agent("update_lead", lead_id=1, stage="won")
    assert [o.id for o in dependents(world.store, world.store.ops()[0])] == [1, 2, 3]


def test_an_id_of_a_dropped_record_is_never_sent(world):
    lead = world.agent("create_lead", name="Cy")
    world.store.update(1, status="dropped")
    world.agent("send_text", lead_id=lead["id"], message="hi")
    assert "never created" in world.commit().reason
    assert world.saved() is None


def test_a_refusal_stops_and_can_be_continued(world):
    world.agent("update_lead", lead_id=1, stage="a")
    world.agent("send_text", lead_id=99, message="hi")
    world.agent("update_lead", lead_id=1, stage="b")
    out = world.commit()
    assert (len(out.done), out.stopped.id) == (1, 2)
    assert "no lead 99" in out.reason
    world.store.update(2, status="dropped")
    assert not world.check().conflicts  # our own first change is not someone else's
    assert world.commit().stopped is None
    assert world.saved()["leads"][0]["stage"] == "b"


def test_an_unclear_outcome_is_never_retried_by_itself(world):
    world.agent("send_text", lead_id=1, message="hi")

    def dies_after_sending(tool, args):
        world.client.call(tool, args)
        raise ConnectionError("gone")

    assert "may or may not have run" in world.commit(dies_after_sending).reason
    assert "may or may not have run" in world.commit().reason
    assert len(world.saved()["sent"]) == 1


def test_changes_made_during_a_commit_go_to_a_new_draft(world):
    lead = world.agent("create_lead", name="Cy")

    def slow(tool, args):
        if tool == "create_lead":
            world.agent("update_lead", lead_id=lead["id"], stage="won")
        return world.client.call(tool, args)

    assert len(world.commit(slow).done) == 1
    assert world.saved()["leads"][-1]["stage"] == "new"
    assert world.agent("get_lead", lead_id=lead["id"])["stage"] == "won"
    assert world.commit().stopped is None
    assert world.saved()["leads"][-1]["stage"] == "won"


def test_what_did_not_turn_out_as_drafted_is_reported(world):
    world.agent("update_lead", lead_id=1, stage="won")
    out = world.commit(
        lambda t, a: world.client.call("get_lead", a) if t == "update_lead" else world.client.call(t, a)
    )
    assert out.surprises == ["lead 1: stage is 'new', the draft said 'won'"]


def test_the_plan_code_covers_every_change(world):
    world.agent("update_lead", lead_id=1, stage="won")
    before = digest(world.store.ops())
    world.agent("update_lead", lead_id=1, owner="lee")
    assert digest(world.store.ops()) != before


@pytest.mark.parametrize("seed", range(15))
def test_the_draft_predicts_the_world(world, seed):
    """Whatever the agent does, what it sees in the draft is what a commit produces."""
    rng = random.Random(seed)
    ids = [1, 2]
    for n in range(20):
        do = rng.choice(["create", "update", "update", "delete", "send"])
        if do == "create" or not ids:
            # All fields, since the ones a server fills in cannot be predicted.
            lead = world.agent("create_lead", name=f"L{n}", stage="s", phone=str(n), owner="o")
            ids.append(lead["id"])
        elif do == "update":
            world.agent("update_lead", lead_id=rng.choice(ids), **{rng.choice(["stage", "owner"]): f"v{n}"})
        elif do == "delete":
            world.agent("delete_lead", lead_id=ids.pop(rng.randrange(len(ids))))
        else:
            world.agent("send_text", lead_id=rng.choice(ids), message=f"m{n}")
        if rng.random() < 0.15 and world.draft:
            assert world.commit().stopped is None
    seen = [world.agent("get_lead", lead_id=i) for i in ids]
    if world.draft:
        assert world.commit().stopped is None
    real = world.other("search_leads")["leads"]
    strip = [{k: v for k, v in x.items() if k != "id"} for x in seen]
    assert strip == [{k: v for k, v in x.items() if k != "id"} for x in real]
