# draftlayer

Let an AI agent work in a **draft** of your business apps, and approve the result once.

Asking a person to approve every tool call does not scale, and letting an agent write to
your CRM unattended is a gamble. Code solved this long ago: work on a branch, review the
diff, merge. draftlayer does the same for anything behind an MCP server.

It is a proxy between the agent and the real server:

- **Writes go to a draft.** Nothing reaches the real server.
- **The agent sees its own changes.** Reads are the live data with the draft on top, so it can
  create a contact, update it and read it back, all before anything is real.
- **You review one diff**, drop what you do not want, and commit the rest.
- **Conflicts are caught.** If someone changed a record in the meantime, the commit stops
  before sending anything.

```
$ draftlayer commit
Draft 1: 3 changes, plan de49136daee7

   1  update  lead 1  via update_lead
      ~ stage: "new" -> "qualified"

   2  create  lead -900000002  via create_lead
      + id: -900000002
      + name: "Cy Tran"
      + phone: "555-0199"

   3  action    via send_text   (needs 2)
        lead_id: -900000002
        message: "Welcome Cy"

CONFLICT in 1: lead 1 was changed by someone else. stage: was 'new', is now 'lost'

Nothing was sent. Settle each conflict with `drop N` (theirs wins) or `overwrite N`.
```

At commit the temporary id becomes the real one everywhere it was used, so the text goes to
the contact that was just created.

## Try it

Python 3.11 or newer, no other dependencies.

```bash
pip install git+https://github.com/Syncore-Tech/draftlayer
git clone https://github.com/Syncore-Tech/draftlayer && cd draftlayer/examples

draftlayer init -- python crm_server.py crm.json      # writes draftlayer.toml
claude mcp add crm -- draftlayer proxy --config "$PWD/draftlayer.toml"
```

Ask the agent to change some leads. Then:

```bash
draftlayer show              # the diff
draftlayer drop 3            # leave out a change, and everything that depends on it
draftlayer commit --check    # look for conflicts only
draftlayer commit            # check, ask, and make it real
draftlayer discard           # throw it all away
```

`commit --plan CODE` approves without a prompt, and only if the draft is still exactly the one
that `show` printed that code for.

## Describe your server

`init` guesses from tool names. **Check the result:** a tool listed as `get`, `list` or
in `reads` goes to the real server without review. Anything not listed is held.

```toml
reads = ["pipeline_report"]          # passed through

[server]
command = ["npx", "-y", "some-crm-mcp"]

[resource.deal]
id_field = "id"
get    = { tool = "get_deal", id_arg = "deal_id" }
list   = { tool = "search_deals", items = "data.results" }     # where the records are, if not obvious
create = { tool = "create_deal" }
update = [
  { tool = "update_deal", id_arg = "deal_id", patch_arg = "properties" },
  { tool = "close_deal", id_arg = "deal_id", set = { stage = "closed" } },
]
delete = { tool = "delete_deal", id_arg = "deal_id" }
```

`rename = { new_owner = "owner" }` maps an argument to a differently named field, and
`record = "data.deal"` says where a single result keeps its record.

## Put the agent on trial

How do you know which changes no longer need your approval? Let the agent draft while people do the
same work as usual, without looking at the draft. draftlayer kept each record as it was when the agent
changed it, so reading it again later shows whether people did the same. Nobody labels anything.

```bash
draftlayer grade                                  # run it daily, for example from cron
draftlayer trust                                  # the scores
draftlayer trust --grant update_lead.stage        # stop asking for this one
draftlayer trust --revoke update_lead.stage       # ask again, from zero
```

```
update_lead.stage
  people did the same 46 of 48 times; at least 86% can be relied on
  otherwise: 1 done differently, 1 not done in 7 days, 0 dropped in review
  ready: draftlayer trust --grant update_lead.stage
```

- Scores are **per tool and field**. An update runs only if every field it changes is trusted.
- The bar applies to the lower end of a 95% interval: it takes at least 22 right out of 22 to reach 85%.
- Approvals are shown but not counted. Someone who saw the draft is not an independent opinion.
- **You** grant trust; draftlayer never does. It does take trust away, when people keep changing a
  field back after the agent (more than 3 of the last 20, at the default bar). This happens when `grade` runs.
- Only updates can earn trust. Creating, deleting and actions such as sending a message always wait
  for you.

```toml
[trust]
days = 7         # how long people have to make the change the agent drafted
bar = 0.85
per_day = 50     # trusted changes per tool in 24 hours; the rest go to the draft
```

Mind what the score means: the agent agrees with your people, not that either is right. When the
agent, its model or its instructions change, `--revoke` and start again. Once a field is trusted, only a
change back to the old value counts against it; a correction to a third value shows up as "moved on".

## What it cannot do

- **Undo.** A commit runs changes in order and stops at the first failure; what already ran
  stays. Run `commit` again to continue. If a connection dies mid-call, draftlayer does not
  guess: it asks you whether that change ran (`settle`).
- **Lock anything.** Conflicts are checked just before sending. Someone can still change a
  record in the moment between the check and the write.
- **Know what the server would do.** Fields the server computes, validation errors and
  side effects show up only at commit. Afterwards it reads the records back and
  reports what differs from the draft.
- **Show the draft in every read.** This needs records as JSON, and searches still run on saved data.
  Where the draft cannot be merged in, the agent is told so.
- **Contain an agent that has another way in.** If it can run a shell, it can approve its own
  draft, grant itself trust, or call the API directly. Give it only the proxy, and keep the
  credentials and the `draftlayer` command out of its reach.
- HTTP servers are not supported yet, only stdio. One draft is shared by everything that uses the same config.

The draft file `.draftlayer.db` holds business data in plain text. Do not commit it to git.

## Related work

[sagagate](https://github.com/ravizikrillah/sagagate) and
[recourse](https://github.com/KolliKoteswararao/recourse) let most writes happen and compensate
for them later; [shadowrun-mcp](https://github.com/pranavgawasproject/shadowrun-mcp) holds each write until
you decide. The research systems [Atomix](https://arxiv.org/abs/2602.14849) and
[Cordon](https://arxiv.org/abs/2606.17573) study transactions for agents in depth. draftlayer's
focus is letting the agent keep working on top of its own unapproved changes.

Earned autonomy is not a new idea either: see [understudy](https://github.com/praveerbn12/understudy),
[autonomy-gate](https://github.com/woodbeary/autonomy-gate) and
[patchwork-os](https://github.com/Oolab-labs/patchwork-os). They learn from recorded human decisions or
approvals; draftlayer reads the outcome from the records themselves.

## Development

```bash
pip install -e . pytest ruff mcp
pytest && ruff check . && ruff format --check .
```

MIT license.
