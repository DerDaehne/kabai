---
name: kabai
description: Binding usage rules for the kabai MCP server (kabai_* tools). Use whenever working with kabai tickets, kanban boards, projects, the kabai knowledge base (notes/zettelkasten), or the kabai planning canvas — creating or picking up tickets, moving them through the workflow, writing or searching notes, linking notes to tickets, planning on or reading a canvas. Ensures conventions (assignment, tasks, work log, note links, canvas alt-text) are followed without project-specific instructions.
---

# kabai — how to use the kabai MCP server correctly

kabai is a kanban board plus a knowledge base ("zettelkasten") plus a
cross-project planning canvas, all in PostgreSQL, exposed as MCP tools.
Three tool families:

- `kabai_*` — projects, board columns, workflow transitions, tickets,
  tasks (acceptance criteria), comments (work log), ticket relations.
- `kabai_docs_*` — atomic knowledge notes with typed links, connected to
  tickets.
- `kabai_add_attachment` / `kabai_delete_attachment` / `kabai_get_attachment` —
  image attachments on tickets (see "Golden rules — tickets").
- `kabai_canvas_*` / `kabai_*_canvas_element` / `kabai_*_canvas_edge` —
  a whiteboard-like planning surface above epics (frames replace
  milestones), co-edited by humans and agents.

Mental model: **canvases are the record of planning; tickets are the
record of work; notes are the record of knowledge.** Everything below is
binding. Full rules with examples:
[references/ticket-workflow.md](references/ticket-workflow.md),
[references/docs-zettelkasten.md](references/docs-zettelkasten.md), and
[references/canvas-planung.md](references/canvas-planung.md) — read the
relevant one before your first kabai action in a session. (If those
relative links do not resolve in your environment, the files live next to
this one; they also work concatenated as plain instructions.)

## Rule zero — the MCP tools are the ONLY interface

The connected kabai MCP server provides every operation you need. You MUST
do all board and knowledge-base work through its tools. NEVER bypass them:

- NEVER query or modify the PostgreSQL database directly (no psql, no SQL,
  no inspecting the schema to "help yourself").
- NEVER search the filesystem, repo, or neighbouring directories for
  tickets, board state, or knowledge notes — that data lives only in the
  database behind the MCP server.
- If a tool call fails or a tool seems missing, the correct reaction is to
  resolve the tool name (next section) or report the MCP setup problem —
  not to fall back to another access path.
- "Database unreachable", "connection lost" or "Database query failed" is
  such a failure, never an empty board: do what the message says, and after
  "connection lost" or "may already have been saved" read before you repeat
  a write.

## Tool names vary by client

This document writes tool names as `kabai_*`, exactly as the server
registers them. Some MCP clients expose them with a server-alias prefix
(e.g. `kabai__kabai_list_projects` or `mcp__kabai__kabai_list_projects`,
depending on how the server is named in the client config). Resolve names
by suffix: look through YOUR available tool list for the tool whose name
ends in the name used here. If no tool matches, the MCP server is not
connected — say so and stop; do not conclude the capability is missing
and improvise.

## Session start (always)

1. `kabai_list_projects` → find your project id. Archived projects are
   excluded by default (`include_archived: true` to see them) — their
   tickets are read-only; a human reactivates them in kbai-ui, never you.
2. `kabai_list_board_statuses(project_id)` → column ids are **per
   project**, never reuse them across projects. Read each column's
   `agent_role_instruction` and follow it.
3. `kabai_list_status_transitions(project_id)` → moves are only legal
   along this graph (incl. `implicit: true` edges). Find pickup-ready
   tickets with `kabai_list_tickets(project_id, workable: true)`.

## Golden rules — tickets

1. **Search before create.** `kabai_search_tickets` first (all projects unless
   `project_id` is given; lean ranked hits, `full: true` for descriptions); comment on a
   near-duplicate instead of creating a twin.
2. **Full descriptions.** Scope, references, effort estimate (XS–XL),
   observable acceptance criteria. Title-only tickets are not workable —
   and when you pick up a rough ticket, refining its description via
   `kabai_update_ticket` is your first work step.
3. **Assign immediately.** `kabai_assign_ticket` right after creating or
   picking up a ticket. Never work unassigned tickets.
4. **One task per acceptance criterion** (`kabai_add_task`);
   `kabai_complete_task` immediately when met, never batched at the end
   (`kabai_complete_tasks` only for criteria that were met at the same time).
   `kabai_reopen_task(task_id, reason)` takes a wrong tick back.
5. **Comment the work log** (`kabai_add_comment`): pickup, decisions,
   blockers, and a completion comment with real verification output.
6. **Move only along the transition graph** (`kabai_move_ticket`). The DB
   rejects illegal moves (the error names the allowed targets), open tasks at done, and missing note links when
   `docs_required` is set.
7. **Blocked on a human decision?** Write the question as a comment, move
   the ticket to the `human_intervention` column, stop. Resume from
   `human_answered`.
8. **Epics** group children via `kabai_link_tickets(parent_of)`; `blocks`
   expresses ordering (`from` done before `to` starts); duplicates get
   merged, not abandoned.
9. **docs_required is mandatory** for architecture, design-decision, and
   schema work — and for EVERY epic. An epic MUST NOT close without a
   note created or substantially updated and linked during its lifetime.
10. **Effort fields** (`effort_estimate`/`effort_actual`, numeric,
    `effort_unit` free text) are separate from the XS–XL estimate in the
    description — fill in real numbers via `kabai_update_ticket` when you
    have them, never invent one just to fill the field.
11. **A write rejected because the project is archived is not a bug.**
    Do not retry or work around it — tell the human; only they reactivate.

**Attachments (screenshots, prototype images).** Do not leave decision
images in a scratch directory: attach them with
`kabai_add_attachment(ticket_id, file_path, description)`. Prefer
`file_path` (the server runs on your host; no base64 through your
context); `data_base64` is the alternative. `description` is mandatory —
it is the alt-text other agents read instead of fetching the image. Only
PNG/JPEG/WebP/GIF up to 10 MiB are accepted, detected from the file's
bytes (never the extension); convert or shrink anything else first. Do not
attach files that are not meant to be shared. `kabai_delete_attachment`
with `ticket_id` unlinks it from that ticket (the image is deleted too if that
was its last reference); without it the attachment
is deleted unless a canvas element uses it.

## Golden rules — knowledge base

1. **Search first** (`kabai_docs_search`) — update existing notes instead
   of creating duplicates.
2. **Atomic notes**: one concept per note; split big topics into linked
   notes. Slugs are permanent, kebab-case; recommended prefixes
   `adr-*`, `arch-*`, `concept-*`, `*-hub`.
3. **Link everything**: new notes get a `contains` link from the matching
   hub, `references` to related notes, and `kabai_docs_link_ticket` to the
   ticket that produced them (`created_by`/`documents`). Orphan notes are
   invisible.
4. **Never rewrite decision history**: a replaced decision gets a new note
   plus a `supersedes` link. Conflicts you cannot resolve get
   `contradicts`.
5. **Verify what you read** — at fixed workflow points, not as a favor:
   on pickup, verify each linked note you read and confirmed
   (`kabai_docs_verify_note(note_id, ticket_id)`); in review, check and
   verify the ticket's linked notes.
6. **Archive, don't delete** (`kabai_docs_archive_note` with reason) —
   and only for wrong/irrelevant content, not for old age.
7. **On ticket pickup**: read `linked_notes` from
   `kabai_get_ticket_detailed` and call `kabai_docs_suggest_for_ticket`.
8. **Document early, update often.** On docs_required tickets, create or
   update the note at pickup or at the first design decision and link it
   immediately — never as a closing chore right before done.

## Golden rules — canvas

1. **Canvas is the planning record, not a ticket substitute.** Rough,
   cross-project sketching goes on a canvas; committed, scoped work is a
   ticket. Stable, reusable insight becomes a note. See
   [references/canvas-planung.md](references/canvas-planung.md) §1/§7.
2. **Search before creating a canvas** (`kabai_list_canvases`) — add to an
   existing one instead of starting an orphan duplicate.
3. **description (alt-text) is MANDATORY for `image`/`sketch` elements** —
   `kabai_add_canvas_element`/`kabai_update_canvas_element` reject a
   missing or cleared one. Multimodal agents that spot a missing/thin
   description on read MUST fix it, not skip past it.
4. **Frames replace milestones; no dedicated derivation tool.** Turn a
   frame into an epic via `kabai_create_ticket(type:"epic")` plus a `ref`
   element pointing back at the new epic — the frame stays as context.
5. **Edges have free-text labels, no fixed taxonomy** — do not invent one.

## Efficiency

- `kabai_list_tickets` leaves descriptions out by itself (`summary: false`
  returns them). For notes pass `summary: true`; `body_chars` tells you a
  note's retrieval cost before `get_note`. Use `limit`/`offset` everywhere.
- `kabai_get_ticket_detailed` returns only the newest 3 comments. **On
  pickup read the older ones too** when `comments_hint` names some: decisions
  often stand there. Pass `include_role_instruction: false` on repeat calls
  and `include_description: false` when you only need tasks and comments.
- **Older connection?** The shorter answers need kabai 0.8.0. If your
  `kabai_list_tickets` has no `ids` parameter, you still talk to an older
  server: it ignores unknown parameters silently, so pass `summary: true`
  for lists, do not use `ids`, and expect all comments.
- Discover knowledge entry points via
  `kabai_docs_list_notes(kind: "hub", summary: true)`.
- `kabai_list_canvases` is the cheap overview; call `kabai_get_canvas`
  only once you actually need the elements/edges.

## Anti-patterns (reviewers reject these)

Bypassing the MCP tools (direct SQL, grepping the filesystem for board
data) · unassigned work · empty task lists · batch-completing tasks ·
skipping columns · stale descriptions · questions to humans without the
human_intervention move · knowledge only in comments · duplicate
tickets/notes · orphan notes · editing ADRs instead of superseding them ·
epics closed without new/updated linked docs · notes written only as a
closing chore before done · notes nobody ever verifies · orphan duplicate
canvases · image/sketch elements without a real description · committed
work left sitting as canvas text blocks instead of becoming tickets ·
frames derived into epics without a `ref` element linking back · retrying
or routing around an archived-project write rejection instead of asking
the human.
