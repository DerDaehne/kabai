#!/usr/bin/env python3
"""A query that fails on a healthy connection must never look like "0 rows".

Usage: tests/failed_queries.py <kabai binary> [check ...] (same needs as dead_connection.py)
The two lock checks take a minute: name the others to skip them.
"""
import base64
import contextlib
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import dead_connection
from dead_connection import Database, Server

READING_PREFIXES = ("kabai_list_", "kabai_get_", "kabai_search_", "kabai_docs_list_",
                    "kabai_docs_get_", "kabai_docs_search", "kabai_docs_suggest_")
PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(16)).decode()


def ok(server, tool, **arguments):
    failed, text = server.call(tool, **arguments)
    assert not failed, f"{tool}: {text}"
    return json.loads(text)


def refused(server, tool, **arguments):
    failed, text = server.call(tool, **arguments)
    assert failed, f"{tool} should have failed: {text}"
    return text


@contextlib.contextmanager
def revoked(database, privilege, table):
    database.sql(f"REVOKE {privilege} ON {table} FROM limited")
    try:
        yield
    finally:
        database.sql(f"GRANT ALL ON {table} TO limited")


@contextlib.contextmanager
def locked(database, table):
    blocker = subprocess.Popen(["psql", "-q"], env=database.env, stdin=subprocess.PIPE, text=True)
    try:
        blocker.stdin.write(f"BEGIN; LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE;\n")
        blocker.stdin.flush()
        database.wait_for("SELECT count(*) FROM pg_locks WHERE mode = 'AccessExclusiveLock'"
                          f" AND relation = '{table}'::regclass AND granted", "1")
        yield
    finally:
        blocker.stdin.close()
        blocker.wait(dead_connection.TIMEOUT)


def seed(server):
    project = ok(server, "kabai_create_project", slug="seed", name="Seed")["id"]
    for position, name in enumerate(("backlog", "ready"), 1):
        ok(server, "kabai_create_board_status", project_id=project, name=name, display_name=name,
           position=position)
    columns = {c["name"]: c["id"] for c in ok(server, "kabai_list_board_statuses", project_id=project)}
    status = columns["backlog"]
    ok(server, "kabai_create_status_transition", project_id=project, from_status_id=status,
       to_status_id=columns["ready"])
    ticket = ok(server, "kabai_create_ticket", project_id=project, status_id=status,
                title="alpha ticket", description="about alpha", tasks=["prove it"])["id"]
    other = ok(server, "kabai_create_ticket", project_id=project, status_id=status,
               title="beta ticket", blocked_by=[ticket], docs_required=True)["id"]
    ok(server, "kabai_add_comment", ticket_id=ticket, author="a", text="log")
    note = ok(server, "kabai_docs_create_note", slug="alpha-note", title="alpha note",
              body="alpha", project_ids=[project])["id"]
    linked = ok(server, "kabai_docs_create_note", slug="beta-note", title="beta note", body="beta")["id"]
    ok(server, "kabai_docs_link_notes", from_note_id=note, to_note_id=linked, link_type="references")
    ok(server, "kabai_docs_link_ticket", note_id=note, ticket_id=ticket, relation="documents")
    attachment = ok(server, "kabai_add_attachment", ticket_id=ticket, data_base64=PNG,
                    description="pixel")["attachment_id"]
    canvas = ok(server, "kabai_create_canvas", name="plan", project_ids=[project])["id"]
    first, second = (ok(server, "kabai_add_canvas_element", canvas_id=canvas, type="text",
                        content={"text": text})["id"] for text in ("x", "y"))
    ok(server, "kabai_add_canvas_edge", canvas_id=canvas, from_element_id=first, to_element_id=second)
    return dict(project=project, columns=columns, ticket=ticket, other=other, note=note,
                attachment=attachment, canvas=canvas)


def reading_calls(ids):
    project, ticket, other = ids["project"], ids["ticket"], ids["other"]
    return [
        ("kabai_list_projects", {}),
        ("kabai_get_project", {"project_id": project}),
        ("kabai_list_tickets", {"project_id": project}),
        ("kabai_list_tickets", {"project_id": project, "workable": True, "status_id": ids["columns"]["backlog"]}),
        ("kabai_search_tickets", {"query": "alpha"}),
        ("kabai_search_tickets", {"query": "alpha tickez"}),
        ("kabai_get_ticket", {"ticket_id": ticket}),
        ("kabai_get_ticket_detailed", {"ticket_id": ticket}),
        ("kabai_list_comments", {"ticket_id": ticket}),
        ("kabai_list_board_statuses", {"project_id": project}),
        ("kabai_list_status_transitions", {"project_id": project}),
        ("kabai_docs_get_note", {"note_id": ids["note"]}),
        ("kabai_docs_get_note", {"slug": "alpha-note"}),
        ("kabai_docs_list_notes", {}),
        ("kabai_docs_search", {"query": "alpha"}),
        ("kabai_docs_suggest_for_ticket", {"ticket_id": other}),
        ("kabai_get_attachment", {"attachment_id": ids["attachment"]}),
        ("kabai_list_canvases", {}),
        ("kabai_get_canvas", {"canvas_id": ids["canvas"]}),
    ]


def every_reading_tool_reports_a_failed_query(database, server, ids):
    server.send("tools/list")
    reading = {t["name"] for t in server.receive()["tools"] if t["name"].startswith(READING_PREFIXES)}
    calls = reading_calls(ids)
    assert reading == {tool for tool, _ in calls}, f"reading tools without a call here: {reading ^ {t for t, _ in calls}}"
    healthy = [server.call(tool, **arguments) for tool, arguments in calls]
    for (tool, _), (failed, text) in zip(calls, healthy):
        assert not failed and text not in ("[]", "{}"), f"premise, {tool} has data: {text}"
    tables = database.sql("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").split()
    noticed, wrong = set(), []
    for table in tables:
        with revoked(database, "SELECT", table):
            for number, (tool, arguments) in enumerate(calls):
                failed, text = server.call(tool, **arguments)
                if failed and "SQLSTATE 42501" in text and "permission denied" in text:
                    noticed.add(number)
                elif (failed, text) != healthy[number]:
                    wrong.append(f"{tool} without {table}: {text[:80]}")
    assert not wrong, f"{len(wrong)} answers hide the failure: {wrong}"
    assert len(noticed) == len(calls), "some call never read a revoked table"


def a_schema_mismatch_names_the_migrations(database, server, ids):
    database.sql("ALTER TABLE ticket_comments RENAME comment_text TO renamed")
    try:
        text = refused(server, "kabai_list_comments", ticket_id=ids["ticket"])
    finally:
        database.sql("ALTER TABLE ticket_comments RENAME renamed TO comment_text")
    assert "SQLSTATE 42703" in text and "migrations" in text and "SELECT" not in text, text


def empty_stays_empty(database, server, ids):
    project = ok(server, "kabai_create_project", slug="empty", name="Empty")["id"]
    assert ok(server, "kabai_list_tickets", project_id=project) == []
    assert ok(server, "kabai_list_comments", ticket_id=ids["other"]) == []
    assert refused(server, "kabai_get_ticket", ticket_id=999999) == "Ticket not found"


def a_bad_value_is_not_an_empty_list(database, server, ids):
    text = refused(server, "kabai_list_tickets", project_id=ids["project"], limit=5, offset=-1)
    assert "SQLSTATE 2201X" in text, text
    text = refused(server, "kabai_update_project", project_id=ids["project"], name="x" * 500)
    assert "SQLSTATE 22001" in text and "change it" in text and "Project not found" not in text, text


def last_escalation_edge_survives_a_failed_check(database, server, ids):
    project = ids["project"]
    source, target = (ids["columns"][name] for name in ("human_intervention", "human_answered"))
    edges = (f"SELECT count(*) FROM status_transitions WHERE project_id = {project}"
             f" AND from_status_id = {source}")
    database.sql(f"DELETE FROM status_transitions WHERE project_id = {project} AND from_status_id = {source}")
    ok(server, "kabai_create_status_transition", project_id=project, from_status_id=source,
       to_status_id=target)
    with revoked(database, "SELECT", "board_statuses"):
        text = refused(server, "kabai_delete_status_transition", project_id=project,
                       from_status_id=source, to_status_id=target)
    assert database.sql(edges) == "1", f"the edge was deleted: {text}"
    assert "Nothing was changed" in text, text


def a_partial_write_is_not_called_nothing(database, server, ids):
    ticket = ok(server, "kabai_create_ticket", project_id=ids["project"],
                status_id=ids["columns"]["backlog"], title="partial")["id"]

    database.sql("REVOKE UPDATE ON tickets FROM limited")
    database.sql("GRANT UPDATE (title, updated_at) ON tickets TO limited")
    try:
        text = refused(server, "kabai_update_ticket", ticket_id=ticket, title="new", description="d")
    finally:
        database.sql("GRANT ALL ON tickets TO limited")
    assert "may already have been saved" in text, text


def no_ticket_is_saved_when_its_column_cannot_be_named(database, server, ids):
    place = dict(project_id=ids["project"], status_id=ids["columns"]["backlog"])
    database.sql("REVOKE SELECT ON board_statuses FROM limited")
    database.sql("GRANT SELECT (id, project_id, special_type) ON board_statuses TO limited")
    try:
        texts = [refused(server, "kabai_create_ticket", title="unnamed", **place),
                 refused(server, "kabai_create_tickets", items=[{"title": "unnamed"}], **place)]
    finally:
        database.sql("REVOKE SELECT (id, project_id, special_type) ON board_statuses FROM limited")
        database.sql("GRANT ALL ON board_statuses TO limited")
    assert all("SQLSTATE 42501" in text for text in texts), texts
    assert database.sql("SELECT count(*) FROM tickets WHERE title = 'unnamed'") == "0", texts


def a_refusal_after_a_partial_write_says_so(database, server, ids):
    text = refused(server, "kabai_create_canvas", name="half", project_ids=[999999])
    assert "may already have been saved" in text and "refused" in text, text
    assert database.sql("SELECT count(*) FROM canvases WHERE name = 'half'") == "1"

    epic = ok(server, "kabai_create_ticket", project_id=ids["project"], type="epic",
              status_id=ids["columns"]["backlog"], title="epic")["id"]
    text = refused(server, "kabai_update_ticket", ticket_id=epic, title="renamed", docs_required=False)
    assert "may already have been saved" in text, text
    assert database.sql(f"SELECT title FROM tickets WHERE id = {epic}") == "renamed"

    text = refused(server, "kabai_update_ticket", ticket_id=epic, docs_required=False)
    assert "docs_required cannot be unset" in text and "SQLSTATE" not in text, text


def deleting_a_task_and_logging_the_reason_is_one_step(database, server, ids):
    task = ok(server, "kabai_add_task", ticket_id=ids["other"], title="gone")["id"]
    remaining = f"SELECT count(*) FROM ticket_tasks WHERE id = {task}"
    with revoked(database, "INSERT", "ticket_comments"):
        text = refused(server, "kabai_delete_task", task_id=task, reason="r")
    assert "Nothing was changed" in text and database.sql(remaining) == "1", text
    reason = "ü" * 2000
    ok(server, "kabai_delete_task", task_id=task, reason=reason)
    assert database.sql(remaining) == "0"
    log = ok(server, "kabai_list_comments", ticket_id=ids["other"])
    assert log[-1]["text"] == f'Acceptance criterion deleted: "gone" — reason: {reason}', log
    database.sql(f"DELETE FROM ticket_comments WHERE ticket_id = {ids['other']}")


def a_canvas_refusal_keeps_its_text(database, server, ids):
    text_element = ok(server, "kabai_add_canvas_element", canvas_id=ids["canvas"], type="text",
                      content={"text": "no frame"})["id"]
    text = refused(server, "kabai_add_canvas_element", canvas_id=ids["canvas"], type="text",
                   content={"text": "child"}, parent_frame_id=text_element)
    assert text.startswith("Canvas integrity:"), text


def a_batch_stops_at_the_first_timeout(database, server, ids):
    status = ids["columns"]["backlog"]
    ticket = ok(server, "kabai_create_ticket", project_id=ids["project"], status_id=status,
                title="slow", tasks=["a", "b", "c"])["id"]
    tasks = [t["id"] for t in ok(server, "kabai_get_ticket_detailed", ticket_id=ticket)["tasks"]]
    database.sql("ALTER ROLE limited SET statement_timeout = '1s'")
    try:
        configured = Server(server.binary, database, KABAI_DB_USER="limited")
        ok(configured, "kabai_list_projects")
        for table, tool, arguments, entries in (
                ("ticket_tasks", "kabai_complete_tasks", {"task_ids": tasks}, "failed"),
                ("tickets", "kabai_move_tickets",
                 {"ticket_ids": [ticket] * 3, "new_status_id": ids["columns"]["ready"]}, "results")):
            with locked(database, table):
                started = time.monotonic()
                answer = ok(configured, tool, **arguments)
                assert time.monotonic() - started < 2, f"{tool} waited for every item"
            errors = [entry["error"] for entry in answer[entries]]
            assert "statement timeout" in errors[0] and all("Not tried" in e for e in errors[1:]), errors
            assert len(errors) == 3, errors
        configured.close()
    finally:
        database.sql("ALTER ROLE limited RESET statement_timeout")


def an_explicit_zero_means_no_limit(database, server, ids):
    database.sql("CREATE FUNCTION tell_limit() RETURNS trigger LANGUAGE plpgsql AS "
                 "$$BEGIN RAISE EXCEPTION 'limit is %', current_setting('statement_timeout'); END$$")
    database.sql("CREATE TRIGGER tell_limit BEFORE INSERT ON projects FOR EACH ROW EXECUTE FUNCTION tell_limit()")
    try:
        for options, limit in (("", "1min"), ("-c statement_timeout=0", "0"), ("-c statement_timeout=7s", "7s")):
            configured = Server(server.binary, database, KABAI_DB_USER="limited", PGOPTIONS=options)
            text = refused(configured, "kabai_create_project", slug="limit", name="x")
            configured.close()
            assert f"limit is {limit}" in text, f"{options}: {text}"
    finally:
        database.sql("DROP TRIGGER tell_limit ON projects")
        database.sql("DROP FUNCTION tell_limit")


def a_rolled_back_write_changed_nothing(database, server, ids):
    count = "SELECT count(*) FROM tickets"
    before = database.sql(count)
    with revoked(database, "INSERT", "ticket_tasks"):
        text = refused(server, "kabai_create_ticket", project_id=ids["project"],
                       status_id=ids["columns"]["backlog"], title="rolled back", tasks=["t"])
    assert "SQLSTATE 42501" in text and "Nothing was changed" in text, text
    assert database.sql(count) == before


def batch_tools_keep_their_partial_answers(database, server, ids):
    status = ids["columns"]["backlog"]
    ticket = ok(server, "kabai_create_ticket", project_id=ids["project"], status_id=status,
                title="batch", tasks=["t"])["id"]
    task = ok(server, "kabai_get_ticket_detailed", ticket_id=ticket)["tasks"][0]["id"]
    with revoked(database, "UPDATE", "ticket_tasks"):
        answer = ok(server, "kabai_complete_tasks", task_ids=[task, task])
    assert [f["task_id"] for f in answer["failed"]] == [task, task], answer
    with revoked(database, "UPDATE", "tickets"):
        answer = ok(server, "kabai_move_tickets", ticket_ids=[ticket],
                    new_status_id=ids["columns"]["ready"])
    assert answer["results"] == [{"ticket_id": ticket, "success": False, "error": "Failed"}], answer


def assert_gives_up(server, after_at_least, after_at_most, started):
    result = server.receive()
    waited = time.monotonic() - started
    text = result["content"][0]["text"]
    assert result["isError"] and "SQLSTATE 57014" in text and "lock" in text, text
    assert after_at_least <= waited <= after_at_most, f"gave up after {waited:.1f} s"


def a_lock_ends_in_an_error_after_a_minute(database, server, ids):
    reconnected = Server(server.binary, database)
    ok(reconnected, "kabai_list_projects")
    database.terminate_clients()
    ok(reconnected, "kabai_list_projects")
    fresh = Server(server.binary, database)
    ok(fresh, "kabai_list_projects")
    with locked(database, "projects"):
        started = time.monotonic()
        fresh.send("tools/call", {"name": "kabai_create_project", "arguments": {"slug": "late", "name": "x"}})
        reconnected.send("tools/call", {"name": "kabai_list_projects", "arguments": {}})
        for waiting in (fresh, reconnected):
            assert_gives_up(waiting, 55, 90, started)
    assert database.sql("SELECT count(*) FROM projects WHERE slug = 'late'") == "0"
    for extra in (fresh, reconnected):
        extra.close()


def a_configured_statement_timeout_stays(database, server, ids):
    database.sql("ALTER ROLE limited SET statement_timeout = '1s'")
    try:
        configured = Server(server.binary, database, KABAI_DB_USER="limited")
        ok(configured, "kabai_list_projects")
        with locked(database, "projects"):
            started = time.monotonic()
            configured.send("tools/call", {"name": "kabai_list_projects", "arguments": {}})
            assert_gives_up(configured, 0.5, 20, started)
        configured.close()
    finally:
        database.sql("ALTER ROLE limited RESET statement_timeout")


CHECKS = [every_reading_tool_reports_a_failed_query, a_schema_mismatch_names_the_migrations,
          empty_stays_empty, a_bad_value_is_not_an_empty_list, last_escalation_edge_survives_a_failed_check,
          a_partial_write_is_not_called_nothing, no_ticket_is_saved_when_its_column_cannot_be_named,
          a_refusal_after_a_partial_write_says_so,
          deleting_a_task_and_logging_the_reason_is_one_step, a_canvas_refusal_keeps_its_text,
          a_batch_stops_at_the_first_timeout, an_explicit_zero_means_no_limit, a_rolled_back_write_changed_nothing,
          batch_tools_keep_their_partial_answers, a_configured_statement_timeout_stays,
          a_lock_ends_in_an_error_after_a_minute]


def main():
    binary = str(Path(sys.argv[1]).resolve())
    selected = [check for check in CHECKS if check.__name__ in sys.argv[2:]] or CHECKS
    dead_connection.TIMEOUT = 100
    failures = 0
    with tempfile.TemporaryDirectory(prefix="kabai-test-") as root:
        database = Database(root)
        try:
            database.create()
            database.sql("CREATE ROLE limited LOGIN")
            database.sql("GRANT ALL ON ALL TABLES IN SCHEMA public TO limited")
            database.sql("GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO limited")
            server = Server(binary, database, KABAI_DB_USER="limited")
            server.binary = binary
            ids = seed(server)
            for check in selected:
                try:
                    check(database, server, ids)
                    print(f"PASS {check.__name__}", flush=True)
                except AssertionError as error:
                    failures += 1
                    print(f"FAIL {check.__name__}: {str(error)[:900]}", flush=True)
            server.close()
        finally:
            database.stop()
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
