#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <libpq-events.h>
#include "db/connection.h"

static void copy_field(char *dst, size_t dst_size, const char *src) {
    if (!src) { dst[0] = '\0'; return; }
    snprintf(dst, dst_size, "%s", src);
}

static void record_result(DatabaseConnection *db, PGresult *res) {
    ExecStatusType status = PQresultStatus(res);
    if (status == PGRES_COMMAND_OK || status == PGRES_TUPLES_OK) {
        const char *command = PQcmdStatus(res);
        if (strcmp(command, "ROLLBACK") == 0)
            db->wrote = false;
        else if ((strncmp(command, "INSERT", 6) == 0 || strncmp(command, "UPDATE", 6) == 0 ||
                  strncmp(command, "DELETE", 6) == 0) && atoi(PQcmdTuples(res)) > 0)
            db->wrote = true;
        return;
    }
    if (db->query_failed) return;
    db->query_failed = true;
    copy_field(db->failed_sqlstate, sizeof(db->failed_sqlstate),
               PQresultErrorField(res, PG_DIAG_SQLSTATE));
    copy_field(db->failed_primary, sizeof(db->failed_primary),
               PQresultErrorField(res, PG_DIAG_MESSAGE_PRIMARY));
}

/* Every handler reads a failed result as "no rows". Recording it here, where
 * libpq creates results, covers all queries, present and future. */
static int on_libpq_event(PGEventId event, void *info, void *db) {
    if (event == PGEVT_RESULTCREATE)
        record_result(db, ((PGEventResultCreate *)info)->result);
    return 1;
}

/* A lock must not hold a tool forever; no query here comes near a minute. Any
 * configured value stays in charge, an explicit 0 (no limit) included. */
static void limit_statement_time(PGconn *conn) {
    PGresult *res = PQexec(conn,
        "SELECT set_config('statement_timeout', '60s', false) "
        "FROM pg_settings WHERE name = 'statement_timeout' AND source = 'default'");
    if (PQresultStatus(res) != PGRES_TUPLES_OK)
        fprintf(stderr, "kabai: cannot set statement_timeout: %s", PQerrorMessage(conn));
    PQclear(res);
}

DatabaseConnection* db_connect(
    const char *host,
    const char *port,
    const char *dbname,
    const char *user,
    const char *password
) {
    /* Without the timeouts a hanging (not closed) connection blocks a tool forever. */
    const char *keywords[] = {
        "host", "port", "dbname", "user", "password",
        "connect_timeout", "keepalives_idle", "keepalives_interval",
        "keepalives_count", "tcp_user_timeout", NULL
    };
    const char *values[] = {
        host ? host : "localhost",
        port ? port : "5432",
        dbname ? dbname : "kabai",
        user ? user : "postgres",
        password ? password : "",
        "5", "30", "10", "3", "30000", NULL
    };

    PGconn *conn = PQconnectdbParams(keywords, values, 0);

    if (PQstatus(conn) != CONNECTION_OK) {
        fprintf(stderr, "Connection to database failed: %s\n", PQerrorMessage(conn));
        PQfinish(conn);
        return NULL;
    }
    
    DatabaseConnection *db = malloc(sizeof(DatabaseConnection));
    if (!db) {
        PQfinish(conn);
        return NULL;
    }
    
    db->conn = conn;
    db_clear_error(db);
    if (!PQregisterEventProc(conn, on_libpq_event, "kabai", db)) {
        fprintf(stderr, "kabai: cannot watch for failed queries\n");
        db_disconnect(db);
        return NULL;
    }
    limit_statement_time(conn);
    db_clear_failure(db);
    return db;
}

/* A socket closed by the server only shows once libpq has read it: the first
 * read gets the server's goodbye message, the second the end of stream. */
static int connection_alive(PGconn *conn) {
    return PQconsumeInput(conn) && PQconsumeInput(conn)
        && PQstatus(conn) == CONNECTION_OK;
}

int db_ensure_connected(DatabaseConnection *db) {
    if (connection_alive(db->conn)) return 1;
    PQreset(db->conn);
    if (PQstatus(db->conn) != CONNECTION_OK) return 0;
    limit_statement_time(db->conn);
    return 1;
}

void db_clear_failure(DatabaseConnection *db) {
    db->query_failed       = false;
    db->wrote              = false;
    db->failed_sqlstate[0] = '\0';
    db->failed_primary[0]  = '\0';
}

void db_clear_error(DatabaseConnection *db) {
    if (!db) return;
    db->last_sqlstate[0]   = '\0';
    db->last_constraint[0] = '\0';
    db->last_primary[0]    = '\0';
}

void db_capture_error(DatabaseConnection *db, PGresult *res) {
    if (!db) return;
    if (res) {
        copy_field(db->last_sqlstate,   sizeof(db->last_sqlstate),
                   PQresultErrorField(res, PG_DIAG_SQLSTATE));
        copy_field(db->last_constraint, sizeof(db->last_constraint),
                   PQresultErrorField(res, PG_DIAG_CONSTRAINT_NAME));
        copy_field(db->last_primary,    sizeof(db->last_primary),
                   PQresultErrorField(res, PG_DIAG_MESSAGE_PRIMARY));
    } else {
        db->last_sqlstate[0]   = '\0';
        db->last_constraint[0] = '\0';
        copy_field(db->last_primary, sizeof(db->last_primary),
                   db->conn ? PQerrorMessage(db->conn) : NULL);
    }
}

void db_disconnect(DatabaseConnection *db) {
    if (db && db->conn) {
        PQfinish(db->conn);
        db->conn = NULL;
    }
    if (db) {
        free(db);
    }
}
