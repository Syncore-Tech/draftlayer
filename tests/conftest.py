import json
import sys
from pathlib import Path

import pytest

from draftlayer import config as config_module
from draftlayer.commit import check, commit
from draftlayer.mcp import Client
from draftlayer.overlay import Overlay
from draftlayer.store import Store

SERVER = Path(__file__).parent.parent / "examples/crm_server.py"
CONFIG = """
[server]
command = {command}

[resource.lead]
get = {{ tool = "get_lead", id_arg = "lead_id" }}
list = {{ tool = "search_leads" }}
create = {{ tool = "create_lead" }}
update = {{ tool = "update_lead", id_arg = "lead_id" }}
delete = {{ tool = "delete_lead", id_arg = "lead_id" }}
"""


class World:
    """An agent, a person and someone else, all using the same CRM."""

    def __init__(self, folder: Path):
        self.data = folder / "crm.json"
        self.path = folder / "draftlayer.toml"
        command = [sys.executable, str(SERVER), str(self.data)]
        self.path.write_text(CONFIG.format(command=json.dumps(command)))
        self.config = config_module.load(self.path)
        self.store = Store(self.config.state)
        self.client = Client(command)
        self.overlay = Overlay(self.config, self.store)
        self.overlay.integer_ids = {"lead"}

    def agent(self, tool, **args):
        res = self.overlay.handle(tool, args, self.client.call)
        text = res["content"][0]["text"]
        return text if res.get("isError") else json.loads(text)

    def notes(self, tool, **args):
        res = self.overlay.handle(tool, args, self.client.call)
        return "\n".join(b["text"] for b in res["content"][1:])

    def other(self, tool, **args):
        return json.loads(self.client.call(tool, args)["content"][0]["text"])

    @property
    def draft(self):
        return self.store.current()

    def check(self):
        return check(self.config, self.store, self.draft, self.client.call, {"lead"})

    def commit(self, call=None):
        return commit(self.config, self.store, self.draft, call or self.client.call, {"lead"})

    def saved(self):
        return json.loads(self.data.read_text()) if self.data.exists() else None


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.client.__exit__()
