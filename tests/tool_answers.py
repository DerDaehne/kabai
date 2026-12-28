#!/usr/bin/env python3
"""What the board tools answer when a call is refused or asks for less.

Usage: tests/tool_answers.py <kabai binary> (same needs as dead_connection.py)
"""
import json
import sys
import tempfile
from pathlib import Path

from dead_connection import Database, Server

COLUMNS = [("backlog", None), ("todo", None), ("review", None), ("done", None),
           ("asking", "human_intervention"), ("answered", "human_answered"), ("island", None)]
EDGES = [("backlog", "todo"), ("todo", "review"), ("review", "todo"), ("review", "done"),
         ("asking", "answered")]


def ok(server, tool, **arguments):
    failed, text = server.call(tool, **arguments)
    assert not failed, f"{tool}: {text}"
    return json.loads(text)


def refused(server, tool, **arguments):
    failed, text = server.call(tool, **arguments)
    assert failed, f"{tool} should have been refused: {text}"
    return text


def make_board(server, database):
    project = ok(server, "kabai_create_project", slug="board", name="Board")["id"]
    database.sql(f"DELETE FROM status_transitions WHERE project_id = {project}")
    database.sql(f"DELETE FROM board_statuses WHERE project_id = {project}")
    ids = {}
    for position, (name, special) in enumerate(COLUMNS, 1):
        special = f"'{special}'" if special else "NULL"
        ids[name] = int(database.sql(
            "INSERT INTO board_statuses (project_id, name, display_name, position, special_type)"
            f" VALUES ({project}, '{name}', '{name}', {position}, {special}) RETURNING id"))
    for source, target in EDGES:
        database.sql("INSERT INTO status_transitions (project_id, from_status_id, to_status_id)"
                     f" VALUES ({project}, {ids[source]}, {ids[target]})")
    return project, ids


def new_ticket(server, project, status):
    return ok(server, "kabai_create_ticket", project_id=project, status_id=status, title="t")["id"]


def refused_move_names_targets_and_path(server, database, project, ids):
    label = {name: f"{name} ({number})" for name, number in ids.items()}
    ticket = new_ticket(server, project, ids["backlog"])
    text = refused(server, "kabai_move_ticket", ticket_id=ticket, new_status_id=ids["done"])
    assert f"{label['backlog']} -> {label['done']} is not allowed" in text, text
    assert f"Allowed from {label['backlog']}: {label['todo']}, {label['asking']}." in text, text
    assert text.endswith(f"Shortest path: {label['todo']} -> {label['review']} -> {label['done']}"), text

    batch = ok(server, "kabai_move_tickets", ticket_ids=[ticket], new_status_id=ids["done"])
    assert batch["results"][0]["error"] == text, batch

    text = refused(server, "kabai_move_ticket", ticket_id=ticket, new_status_id=ids["island"])
    assert "Shortest path" not in text and label["todo"] in text, text

    foreign = ok(server, "kabai_create_project", slug="other", name="Other")["id"]
    database.sql(f"DELETE FROM status_transitions WHERE project_id = {foreign}")
    database.sql(f"DELETE FROM board_statuses WHERE project_id = {foreign}")
    for special in ("human_intervention", None):
        special = f"'{special}'" if special else "NULL"
        column = int(database.sql(
            "INSERT INTO board_statuses (project_id, name, display_name, position, special_type)"
            f" VALUES ({foreign}, 'c-' || coalesce({special}, 'plain'), 'c', 90, {special}) RETURNING id"))
        text = refused(server, "kabai_move_ticket", ticket_id=ticket, new_status_id=column)
        assert f"status {column} is not a column of this ticket's project" in text, text

    ok(server, "kabai_move_ticket", ticket_id=ticket, new_status_id=ids["asking"])
    text = refused(server, "kabai_move_ticket", ticket_id=ticket, new_status_id=ids["done"])
    assert text.endswith(f"Shortest path: {label['answered']} -> {label['done']}"), text


def long_paths_and_names_stay_complete(server, database, project, ids):
    long_board = ok(server, "kabai_create_project", slug="long", name="Long")["id"]
    database.sql(f"DELETE FROM status_transitions WHERE project_id = {long_board}")
    database.sql(f"DELETE FROM board_statuses WHERE project_id = {long_board}")
    names = [f"{'ü' * 45}{number:02}" for number in range(20)]
    columns = [int(database.sql(
        "INSERT INTO board_statuses (project_id, name, display_name, position)"
        f" VALUES ({long_board}, '{name}', 'c', {position}) RETURNING id"))
        for position, name in enumerate(names)]
    for source, target in zip(columns, columns[1:]):
        database.sql("INSERT INTO status_transitions (project_id, from_status_id, to_status_id)"
                     f" VALUES ({long_board}, {source}, {target}), ({long_board}, {target}, {source})")
    ticket = new_ticket(server, long_board, columns[0])
    text = refused(server, "kabai_move_ticket", ticket_id=ticket, new_status_id=columns[-1])
    path = " -> ".join(f"{name} ({column})" for name, column in zip(names[1:], columns[1:]))
    assert text.endswith(f"Shortest path: {path}"), text


def reopened_task_blocks_done_and_logs_the_reason(server, database, project, ids):
    ticket = new_ticket(server, project, ids["review"])
    task = ok(server, "kabai_add_task", ticket_id=ticket, title="proof")["id"]
    assert "already open" in refused(server, "kabai_reopen_task", task_id=task, reason="x")
    assert "hint" not in ok(server, "kabai_update_task", task_id=task, title="proof 2")
    ok(server, "kabai_complete_task", task_id=task)
    assert "kabai_reopen_task" in ok(server, "kabai_update_task", task_id=task, title="proof 3")["hint"]

    assert "reason" in refused(server, "kabai_reopen_task", task_id=task)
    long_reason = "never verified " * 100
    assert ok(server, "kabai_reopen_task", task_id=task, reason=long_reason)["is_completed"] is False
    comments = ok(server, "kabai_list_comments", ticket_id=ticket)
    assert len(comments) == 1 and "proof 3" in comments[0]["text"] and long_reason in comments[0]["text"], comments
    refused(server, "kabai_move_ticket", ticket_id=ticket, new_status_id=ids["done"])
    assert "not found" in refused(server, "kabai_reopen_task", task_id=999999, reason="x")

    ok(server, "kabai_complete_task", task_id=task)
    ok(server, "kabai_move_ticket", ticket_id=ticket, new_status_id=ids["done"])


def comments_limit_zero_returns_none(server, database, project, ids):
    ticket = new_ticket(server, project, ids["backlog"])

    def read(**limit):
        answer = ok(server, "kabai_get_ticket_detailed", ticket_id=ticket, **limit)
        return [c["text"] for c in answer["comments"]], answer.get("comments_total")

    assert read(comments_limit=0) == ([], 0)
    for text in ("a", "b", "c"):
        ok(server, "kabai_add_comment", ticket_id=ticket, author="x", text=text)
    assert read(comments_limit=0) == ([], 3)
    assert read(comments_limit=-1) == ([], 3)
    assert read(comments_limit=2) == (["b", "c"], 3)
    assert read(comments_limit=3) == (["a", "b", "c"], None)


def older_comments_are_left_out_unless_asked_for(server, database, project, ids):
    ticket = new_ticket(server, project, ids["backlog"])

    def read(**limit):
        answer = ok(server, "kabai_get_ticket_detailed", ticket_id=ticket, **limit)
        return [c["text"] for c in answer["comments"]], answer

    for text in ("a", "b", "c"):
        ok(server, "kabai_add_comment", ticket_id=ticket, author="x", text=text)
    texts, answer = read()
    assert texts == ["a", "b", "c"] and "comments_total" not in answer, answer
    assert "comments_hint" not in answer, answer

    for text in ("d", "e"):
        ok(server, "kabai_add_comment", ticket_id=ticket, author="x", text=text)
    texts, answer = read()
    assert texts == ["c", "d", "e"] and answer["comments_total"] == 5, answer
    assert answer["comments_hint"].startswith("2 older comments"), answer
    assert "comments_limit:5" in answer["comments_hint"], answer
    texts, answer = read(comments_limit=5)
    assert texts == ["a", "b", "c", "d", "e"] and "comments_hint" not in answer, answer


def written_comment_is_confirmed_without_its_text(server, database, project, ids):
    ticket = new_ticket(server, project, ids["backlog"])
    said = dict(ticket_id=ticket, author="x", text="Größe geprüft")
    slim = ok(server, "kabai_add_comment", **said)
    assert set(slim) == {"id", "ticket_id", "chars", "created_at"}, slim
    assert slim["chars"] == len(said["text"]), slim
    full = ok(server, "kabai_add_comment", verbose=True, **said)
    assert full.items() >= said.items() and "chars" not in full, full


def created_tickets_name_their_column(server, database, project, ids):
    one = ok(server, "kabai_create_ticket", project_id=project, status_id=ids["todo"], title="t")
    assert one.get("status_name") == "todo", one
    many = ok(server, "kabai_create_tickets", project_id=project, status_id=ids["todo"],
              items=[{"title": "a"}, {"title": "b", "status_id": ids["review"]}])
    assert [row.get("status_name") for row in many] == ["todo", "review"], many


def lists_leave_descriptions_out_and_say_so(server, database, project, ids):
    ok(server, "kabai_create_ticket", project_id=project, status_id=ids["island"], title="plain")

    def read(**arguments):
        failed, texts = server.call_texts("kabai_list_tickets", project_id=project,
                                          status_id=ids["island"], **arguments)
        assert not failed, texts
        return {row["title"]: row for row in json.loads(texts[0])}, texts[1:]

    rows, notes = read()
    assert "description_chars" not in rows["plain"] and not notes, (rows, notes)

    ok(server, "kabai_create_ticket", project_id=project, status_id=ids["island"], title="told",
       description="für später")
    rows, notes = read()
    assert "description" not in rows["told"], rows
    assert rows["told"]["description_chars"] == len("für später"), rows
    assert len(notes) == 1 and "summary:false" in notes[0], notes
    assert read(summary=True) == (rows, [])
    assert read(summary="false") == (rows, notes), "a value that is no boolean must not hide the note"
    rows, notes = read(summary=False)
    assert rows["told"]["description"] == "für später" and not notes, (rows, notes)
    assert "description_chars" not in rows["told"], rows


def lists_only_the_tickets_asked_for(server, database, project, ids):
    first, _, third = (new_ticket(server, project, ids["backlog"]) for _ in range(3))
    unknown = 999999

    def read(wanted, **arguments):
        failed, texts = server.call_texts("kabai_list_tickets", project_id=project, ids=wanted,
                                          **arguments)
        assert not failed, texts
        return [row["id"] for row in json.loads(texts[0])], texts[1:]

    assert read([third, first]) == ([first, third], [])
    listed, notes = read([first, unknown])
    assert listed == [first] and notes[0].endswith(f": {unknown}"), (listed, notes)
    listed, notes = read([first, third], status_id=ids["todo"])
    assert listed == [] and notes[0].endswith(f": {first}, {third}"), (listed, notes)
    listed, notes = read([first, third], limit=1)
    assert listed == [first] and "beyond limit" in notes[0], (listed, notes)
    assert read(list(range(2000000001, 2000000101)))[1][0].endswith(", 2000000100")
    for wrong in ([], [1.5], ["1"], 7, list(range(1, 102))):
        assert "ids" in refused(server, "kabai_list_tickets", project_id=project, ids=wrong)


def description_can_be_left_out_of_the_details(server, database, project, ids):
    ticket = ok(server, "kabai_create_ticket", project_id=project, status_id=ids["backlog"],
                title="t", description="für später", tasks=["a"])["id"]
    full = ok(server, "kabai_get_ticket_detailed", ticket_id=ticket)
    slim = ok(server, "kabai_get_ticket_detailed", ticket_id=ticket, include_description=False)
    assert full["ticket"].pop("description") == "für später", full
    assert slim["ticket"].pop("description_chars") == len("für später"), slim
    assert slim == full, slim


def main():
    failures = 0
    with tempfile.TemporaryDirectory(prefix="kabai-test-") as root:
        database = Database(root)
        try:
            database.create()
            server = Server(str(Path(sys.argv[1]).resolve()), database)
            project, ids = make_board(server, database)
            for check in (refused_move_names_targets_and_path, long_paths_and_names_stay_complete,
                          reopened_task_blocks_done_and_logs_the_reason,
                          comments_limit_zero_returns_none,
                          older_comments_are_left_out_unless_asked_for,
                          written_comment_is_confirmed_without_its_text,
                          created_tickets_name_their_column,
                          lists_leave_descriptions_out_and_say_so,
                          lists_only_the_tickets_asked_for,
                          description_can_be_left_out_of_the_details):
                try:
                    check(server, database, project, ids)
                    print(f"PASS {check.__name__}")
                except AssertionError as error:
                    failures += 1
                    print(f"FAIL {check.__name__}: {str(error)[:600]}")
            server.close()
        finally:
            database.stop()
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
