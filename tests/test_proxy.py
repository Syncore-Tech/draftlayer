"""The proxy as a client sees it, driven by the official MCP SDK."""

import json
import subprocess
import sys

import anyio
import pytest
from mcp import Client, StdioServerParameters


def drive(world, steps, mode="auto"):
    async def main():
        args = ["-m", "draftlayer", "proxy", "--config", str(world.path)]
        with anyio.fail_after(30):
            async with Client(StdioServerParameters(command=sys.executable, args=args), mode=mode) as client:
                return await steps(client)

    return anyio.run(main)


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_an_sdk_client_works_in_the_draft(world, mode):
    async def steps(client):
        tools = {t.name: t for t in (await client.list_tools()).tools}
        made = await client.call_tool("create_lead", {"name": "Cy"})
        lead = json.loads(made.content[0].text)["id"]
        await client.call_tool("update_lead", {"lead_id": lead, "stage": "won"})
        read = await client.call_tool("get_lead", {"lead_id": lead})
        await client.call_tool("send_text", {"lead_id": lead, "message": "hi"})
        status = await client.call_tool("draftlayer_status", {})
        return tools, lead, json.loads(read.content[0].text), json.loads(status.content[0].text)

    tools, lead, read, status = drive(world, steps, mode)
    assert "until a person approves" in tools["send_text"].description
    assert "Draft mode" not in tools["get_lead"].description
    assert lead < 0 and read["stage"] == "won"
    assert [w["tool"] for w in status["waiting"]] == ["create_lead", "update_lead", "send_text"]
    assert world.saved() is None


def test_calls_at_the_same_time_all_land_in_the_draft(world):
    async def steps(client):
        async with anyio.create_task_group() as group:
            for n in range(20):
                group.start_soon(client.call_tool, "create_lead", {"name": f"L{n}"})

    drive(world, steps)
    ops = world.store.ops()
    assert len(ops) == 20 and len({o.placeholder for o in ops}) == 20


def test_nothing_slips_past_as_a_batch_or_a_notification(world):
    call = {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {"name": "delete_lead", "arguments": {"lead_id": 1}},
    }
    lines = "\n".join([json.dumps([{**call, "id": 1}]), json.dumps(call), "not json"]) + "\n"
    args = [sys.executable, "-m", "draftlayer", "proxy", "--config", str(world.path)]
    done = subprocess.run(args, input=lines, capture_output=True, text=True, timeout=30)
    assert "batches are not supported" in done.stdout
    assert world.saved() is None


def test_a_trusted_change_runs_through_the_proxy(world):
    world.store.set_trust("update_lead", "stage", True)

    async def steps(client):
        first = await client.call_tool("update_lead", {"lead_id": 1, "stage": "won"})
        await client.call_tool("update_lead", {"lead_id": 1, "stage": "lost"})
        await client.call_tool("update_lead", {"lead_id": 1, "owner": "lee"})
        return first

    assert "Saved for real" in drive(world, steps).content[-1].text
    lead = world.saved()["leads"][0]
    assert (lead["stage"], lead["owner"]) == ("lost", "kim")
