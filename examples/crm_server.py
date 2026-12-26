"""A small make-believe CRM as an MCP server. Its data lives in one JSON file.

Usage: python crm_server.py crm.json
"""

import json
import sys
from pathlib import Path

FILE = Path(sys.argv[1])
START = {
    "next": 3,
    "leads": [
        {"id": 1, "name": "Ana Reyes", "stage": "new", "phone": "555-0101", "owner": "kim"},
        {"id": 2, "name": "Bo Lind", "stage": "contacted", "phone": "555-0102", "owner": "kim"},
    ],
    "sent": [],
}
TEXT, NUMBER = {"type": "string"}, {"type": "integer"}


def tool(tool_name, description, required, **properties):
    schema = {"type": "object", "properties": properties, "required": required}
    return {"name": tool_name, "description": description, "inputSchema": schema}


FIELDS = {"name": TEXT, "stage": TEXT, "phone": TEXT, "owner": TEXT}
TOOLS = [
    tool("search_leads", "Find leads by name", [], query=TEXT),
    tool("get_lead", "Read one lead", ["lead_id"], lead_id=NUMBER),
    tool("create_lead", "Add a lead", ["name"], **FIELDS),
    tool("update_lead", "Change a lead", ["lead_id"], lead_id=NUMBER, **FIELDS),
    tool("delete_lead", "Delete a lead", ["lead_id"], lead_id=NUMBER),
    tool("send_text", "Text a lead", ["lead_id", "message"], lead_id=NUMBER, message=TEXT),
]


def call(name, args):
    data = json.loads(FILE.read_text()) if FILE.exists() else START
    leads = data["leads"]
    lead = next((x for x in leads if x["id"] == args.get("lead_id")), None)
    if "lead_id" in args and lead is None:
        raise LookupError(f"no lead {args['lead_id']}")
    if name == "search_leads":
        return {"leads": [x for x in leads if args.get("query", "").lower() in x["name"].lower()]}
    if name == "get_lead":
        return lead
    if name == "create_lead":
        lead = {"id": data["next"], "stage": "new", "phone": "", "owner": "", **args}
        data["next"] += 1
        leads.append(lead)
        answer = lead
    elif name == "update_lead":
        lead.update({k: v for k, v in args.items() if k != "lead_id"})
        answer = lead
    elif name == "delete_lead":
        leads.remove(lead)
        answer = {"deleted": lead["id"]}
    elif name == "send_text":
        data["sent"].append({"to": lead["phone"], "message": args["message"]})
        answer = {"sent": True}
    else:
        raise LookupError(f"no tool {name}")
    FILE.write_text(json.dumps(data, indent=2))
    return answer


for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method, params = request["method"], request.get("params", {})
    reply = {}
    if method == "initialize":
        info = {"name": "crm", "version": "1"}
        reply["result"] = {
            "protocolVersion": params["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": info,
        }
    elif method == "tools/list":
        reply["result"] = {"tools": TOOLS}
    elif method == "tools/call":
        try:
            answer, failed = json.dumps(call(params["name"], params.get("arguments", {}))), False
        except LookupError as e:
            answer, failed = str(e), True
        reply["result"] = {"content": [{"type": "text", "text": answer}], "isError": failed}
    else:
        reply["error"] = {"code": -32601, "message": f"no method {method}"}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], **reply}), flush=True)
