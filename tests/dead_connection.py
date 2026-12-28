#!/usr/bin/env python3
"""A lost database connection must never look like an empty board.

Usage: tests/dead_connection.py <kabai binary>
Needs initdb, pg_ctl and psql on PATH (nix develop). Runs a throwaway
PostgreSQL on a Unix socket in a temp directory and touches nothing else.
"""
import json
import os
import re
import select
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
ODD_PASSWORD = "with space, 'quote' and \\ backslash"
TIMEOUT = 30


class Database:
    def __init__(self, root):
        self.root = Path(root)
        self.data = self.root / "data"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("PG", "KABAI_"))}
        self.env.update(PGHOST=str(self.root), PGPORT="5432", PGUSER="kabai_test", PGDATABASE="postgres")

    def run(self, *command):
        return subprocess.run(command, env=self.env, check=True, capture_output=True, text=True).stdout

    def create(self):
        self.run("initdb", "-D", str(self.data), "-U", "kabai_test", "--auth=trust")
        (self.data / "pg_hba.conf").write_text("local all quoted scram-sha-256\nlocal all all trust\n")
        self.start()
        assert self.sql("SHOW data_directory") == str(self.data), "refusing: not the throwaway server"
        for migration in sorted(MIGRATIONS.glob("V*.sql"), key=lambda p: int(re.match(r"V(\d+)", p.name)[1])):
            self.run("psql", "-q", "-v", "ON_ERROR_STOP=1", "-f", str(migration))
        literal = ODD_PASSWORD.replace("'", "''")
        self.sql(f"CREATE ROLE quoted LOGIN PASSWORD '{literal}'")

    def start(self):
        subprocess.run(["pg_ctl", "-D", str(self.data), "-l", str(self.root / "log"), "-w",
                        "-o", f"-k {self.root} -c listen_addresses=''", "start"],
                       env=self.env, check=True, stdout=subprocess.DEVNULL)

    def stop(self):
        subprocess.run(["pg_ctl", "-D", str(self.data), "-m", "fast", "-w", "stop"],
                       env=self.env, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def sql(self, statement):
        return self.run("psql", "-qtAc", statement).strip()

    def wait_for(self, query, expected):
        deadline = time.monotonic() + TIMEOUT
        while (result := self.sql(query)) != expected:
            assert time.monotonic() < deadline, f"timeout: {query} -> {result}"
            time.sleep(0.05)

    def terminate_clients(self):
        others = ("FROM pg_stat_activity WHERE backend_type = 'client backend'"
                  " AND pid <> pg_backend_pid()")
        self.sql(f"SELECT pg_terminate_backend(pid) {others}")
        self.wait_for(f"SELECT count(*) {others}", "0")


class Server:
    def __init__(self, binary, database, **overrides):
        env = dict(database.env, KABAI_DB_HOST=str(database.root), KABAI_DB_PORT="5432",
                   KABAI_DB_NAME="postgres", KABAI_DB_USER="kabai_test", KABAI_DB_PASSWORD="unused")
        env.update(overrides)
        assert env["KABAI_DB_HOST"] == str(database.root), "refusing: not the throwaway server"
        self.process = subprocess.Popen([binary], env=env, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def send(self, method, params=None):
        request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        self.process.stdin.write((json.dumps(request) + "\n").encode())
        self.process.stdin.flush()

    def receive(self):
        assert select.select([self.process.stdout], [], [], TIMEOUT)[0], "no answer from kabai"
        line = self.process.stdout.readline()
        assert line, "kabai exited"
        return json.loads(line)["result"]

    def call(self, tool, **arguments):
        failed, texts = self.call_texts(tool, **arguments)
        return failed, texts[0]

    def call_texts(self, tool, **arguments):
        self.send("tools/call", {"name": tool, "arguments": arguments})
        result = self.receive()
        return result["isError"], [b["text"] for b in result["content"] if b["type"] == "text"]

    def close(self):
        self.process.stdin.close()
        self.process.wait(TIMEOUT)


def project_count(database, slug):
    return database.sql(f"SELECT count(*) FROM projects WHERE slug = '{slug}'")


def assert_lists_project(server, slug):
    failed, text = server.call("kabai_list_projects")
    assert not failed and slug in text, f"expected project {slug}, got {text}"


def terminated_backend_reconnects(database, server):
    database.terminate_clients()
    assert_lists_project(server, "seed")

    database.terminate_clients()
    failed, text = server.call("kabai_create_project", slug="after-terminate", name="x")
    assert not failed, text
    assert project_count(database, "after-terminate") == "1"


def stopped_database_is_an_error(database, server):
    server.send("tools/list")
    tools = server.receive()["tools"]
    dummy = {"integer": 1, "number": 1, "boolean": False, "array": [1], "object": {}, "string": "x"}
    database.stop()
    try:
        for tool in tools:
            schema = tool["inputSchema"]
            arguments = {name: dummy.get(schema["properties"][name].get("type"), "x")
                         for name in schema.get("required", [])}
            failed, text = server.call(tool["name"], **arguments)
            assert failed and "nothing was changed" in text and "retry" in text, f"{tool['name']}: {text}"
    finally:
        database.start()
    assert_lists_project(server, "seed")


def loss_during_write_is_not_repeated(database, server):
    blocker = subprocess.Popen(["psql", "-q"], env=database.env, stdin=subprocess.PIPE, text=True)
    try:
        blocker.stdin.write("BEGIN; LOCK TABLE projects IN EXCLUSIVE MODE;\n")
        blocker.stdin.flush()
        database.wait_for("SELECT count(*) FROM pg_locks WHERE mode = 'ExclusiveLock'"
                          " AND relation = 'projects'::regclass AND granted", "1")
        server.send("tools/call", {"name": "kabai_create_project",
                                   "arguments": {"slug": "interrupted", "name": "x"}})
        waiting = "FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
        database.wait_for(f"SELECT count(*) {waiting}", "1")
        database.sql(f"SELECT pg_terminate_backend(pid) {waiting}")
        result = server.receive()
    finally:
        blocker.stdin.close()
        blocker.wait(TIMEOUT)
    text = result["content"][0]["text"]
    assert result["isError"] and "may or may not" in text, text
    assert_lists_project(server, "seed")
    assert project_count(database, "interrupted") in ("0", "1")


def password_with_spaces_and_quotes_connects(database, server):
    quoted = Server(server.process.args[0], database,
                    KABAI_DB_USER="quoted", KABAI_DB_PASSWORD=ODD_PASSWORD)
    try:
        quoted.send("initialize")
        quoted.receive()
    finally:
        quoted.close()


def main():
    binary = str(Path(sys.argv[1]).resolve())
    failures = 0
    with tempfile.TemporaryDirectory(prefix="kabai-test-") as root:
        database = Database(root)
        try:
            database.create()
            for check in (terminated_backend_reconnects, stopped_database_is_an_error,
                          loss_during_write_is_not_repeated, password_with_spaces_and_quotes_connects):
                server = Server(binary, database)
                try:
                    server.call("kabai_create_project", slug="seed", name="seed")
                    check(database, server)
                    print(f"PASS {check.__name__}")
                except (AssertionError, BrokenPipeError) as error:
                    failures += 1
                    print(f"FAIL {check.__name__}: {str(error)[:300]}")
                finally:
                    server.close()
        finally:
            database.stop()
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
