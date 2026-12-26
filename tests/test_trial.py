import random
import time
from dataclasses import replace

import pytest

from draftlayer.cli import main
from draftlayer.config import Tool
from draftlayer.trial import grade, scores, wilson

LATER = 8 * 86400


def look(world, later=0):
    return grade(world.config, world.store, world.client.call, {"lead"}, time.time() + later)


def counts(world, field="stage"):
    return next((s.counts for s in scores(world.store) if s.field == field), {})


def earn(world, field="stage", times=30):
    """People keep doing what the agent drafted."""
    for n in range(times):
        world.agent("update_lead", lead_id=1, **{field: f"v{n}"})
        world.other("update_lead", lead_id=1, **{field: f"v{n}"})
        look(world)
        world.agent("get_lead", lead_id=1)


def cli(world, *args):
    return main([args[0], "--config", str(world.path), *args[1:]])


def test_people_doing_the_same_is_a_point_at_once(world):
    world.agent("update_lead", lead_id=1, stage="won")
    look(world)
    assert counts(world) == {}
    world.other("update_lead", lead_id=1, stage="won")
    look(world)
    assert counts(world) == {"same": 1}
    assert world.draft is None  # the agent sees the real record again


def test_anything_else_counts_against_it_once_time_is_up(world):
    world.agent("update_lead", lead_id=1, stage="won")
    world.agent("update_lead", lead_id=2, stage="won")
    world.other("update_lead", lead_id=1, stage="lost")
    look(world)
    assert counts(world) == {}
    look(world, LATER)
    assert counts(world) == {"different": 1, "untouched": 1}


def test_fields_are_graded_one_by_one(world):
    world.agent("update_lead", lead_id=1, stage="won", owner="lee")
    world.other("update_lead", lead_id=1, stage="won")
    look(world)
    assert (counts(world), counts(world, "owner")) == ({"same": 1}, {})
    look(world, LATER)
    assert (counts(world), counts(world, "owner")) == ({"same": 1}, {"untouched": 1})


def test_what_proves_nothing_gives_no_points(world):
    world.agent("update_lead", lead_id=1, stage="new")  # as it was
    world.agent("update_lead", lead_id=2, stage="a")
    world.agent("update_lead", lead_id=2, stage="b")  # the agent changed its mind
    lead = world.agent("create_lead", name="Cy")
    world.agent("update_lead", lead_id=lead["id"], stage="won")
    world.other("update_lead", lead_id=2, stage="b")
    look(world, LATER)
    assert counts(world) == {"no change": 1, "superseded": 1, "same": 1}
    (score,) = scores(world.store)
    assert (score.right, score.total) == (1, 1)


def test_an_unreadable_record_is_not_graded(world):
    world.agent("update_lead", lead_id=1, stage="won")
    world.other("delete_lead", lead_id=1)
    assert "could not read" in look(world, LATER)[0]
    assert counts(world) == {}


def test_approval_is_shown_but_not_counted_and_dropping_counts(world):
    world.agent("update_lead", lead_id=1, stage="won")
    world.commit()
    world.agent("update_lead", lead_id=2, stage="won")
    cli(world, "drop", "2")
    (score,) = scores(world.store)
    assert score.counts == {"approved": 1, "rejected": 1} and (score.right, score.total) == (0, 1)


def test_the_floor_needs_evidence():
    assert wilson(0, 0) == 0
    assert wilson(21, 21) < 0.85 < wilson(22, 22)
    assert wilson(9, 10) < 0.6 < 0.82 < wilson(90, 100)


def test_trust_is_refused_below_the_bar(world, capsys):
    earn(world, times=5)
    assert cli(world, "trust", "--grant", "update_lead.stage") == 2
    assert "the bar is 85%" in capsys.readouterr().err


def test_only_what_was_earned_runs(world):
    earn(world)
    assert cli(world, "trust", "--grant", "update_lead.stage") == 0
    assert "Saved for real" in world.notes("update_lead", lead_id=1, stage="won")
    assert world.saved()["leads"][0]["stage"] == "won"
    world.agent("update_lead", lead_id=1, stage="lost")  # its own change does not get in its way
    assert world.saved()["leads"][0]["stage"] == "lost"
    world.agent("update_lead", lead_id=1, stage="x", owner="lee")
    world.agent("delete_lead", lead_id=2)
    assert world.saved()["leads"][0]["stage"] == "lost" and len(world.saved()["leads"]) == 2


def test_a_trusted_change_waits_behind_a_draft_on_the_same_record(world):
    earn(world)
    cli(world, "trust", "--grant", "update_lead.stage")
    world.agent("update_lead", lead_id=1, owner="lee")
    world.agent("update_lead", lead_id=1, stage="won")
    assert world.saved()["leads"][0]["stage"] == "v29"


def test_arguments_beside_the_changes_are_not_trusted(world):
    earn(world)
    cli(world, "trust", "--grant", "update_lead.stage")
    patch = Tool("update_lead", "update", "lead", id_arg="lead_id", patch_arg="fields")
    world.overlay.config = replace(world.config, tools={**world.config.tools, "update_lead": patch})
    world.agent("update_lead", lead_id=1, fields={"stage": "won"}, notify=True)
    assert world.draft and world.saved()["leads"][0]["stage"] == "v29"


def test_there_is_a_daily_limit(world):
    earn(world)
    cli(world, "trust", "--grant", "update_lead.stage")
    world.overlay.config = replace(world.config, per_day=2)
    for n in range(4):
        world.agent("update_lead", lead_id=2, stage=f"w{n}")
    assert world.saved()["leads"][1]["stage"] == "w1" and world.draft


def test_an_unclear_outcome_is_left_to_a_person(world):
    earn(world)
    cli(world, "trust", "--grant", "update_lead.stage")

    def dies(tool, args):
        if tool == "update_lead":
            raise ConnectionError("gone")
        return world.client.call(tool, args)

    res = world.overlay.handle("update_lead", {"lead_id": 1, "stage": "won"}, dies)
    assert res["isError"] and "may or may not" in res["content"][0]["text"]
    assert [o.status for o in world.store.ops(world.draft, ("sending",))] == ["sending"]


def test_trust_is_lost_when_people_undo_it(world):
    earn(world)
    cli(world, "trust", "--grant", "update_lead.stage")
    for n in range(4):
        before = world.agent("get_lead", lead_id=2)["stage"]
        world.agent("update_lead", lead_id=2, stage=f"w{n}")
        world.other("update_lead", lead_id=2, stage=before)
        problems = look(world, LATER)
    assert "lost its trust" in problems[0]
    assert not world.store.trusted()
    assert cli(world, "trust", "--grant", "update_lead.stage") == 2  # from zero


@pytest.mark.parametrize("skill, expected", [(0.97, True), (0.7, False)])
def test_scores_tell_a_good_agent_from_a_bad_one(world, skill, expected):
    rng = random.Random(1)
    for n in range(80):
        lead = 1 + n % 2
        guess = f"v{n}" if rng.random() < skill else "wrong"
        world.agent("get_lead", lead_id=lead)
        world.agent("update_lead", lead_id=lead, stage=guess)
        world.other("update_lead", lead_id=lead, stage=f"v{n}")
        look(world, LATER)
    (score,) = scores(world.store)
    assert score.total >= 75 and (score.floor >= world.config.bar) == expected
