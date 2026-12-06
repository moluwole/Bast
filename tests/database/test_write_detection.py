"""Raw SQL write detection (17tnw2bpq0n): what counts as a write, and where it is noticed.

A read-only context (an action with `mutates = False`) cannot write through its session by any
route: the ORM, `session.execute`, the session's connection (`execute`, `exec_driver_sql`), a write
hidden in a `WITH`. Textual SQL is classified fail-safe: only what is recognisably a read is one."""

import pytest

from bast.database._writes import is_write_sql

READS = [
    "SELECT 1",
    "  select * from t where id = 1",
    "with x as (select 1) select * from x",
    "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT n FROM r",
    "SELECT 'insert into t values (1)' AS s",
    "SELECT 'it''s; delete' AS s",
    "SELECT E'\\'update' AS s",
    'SELECT "update", "delete" FROM t',
    "SELECT `insert` FROM t",
    "SELECT [drop] FROM t",
    "SELECT 1 -- delete from t",
    "SELECT /* drop table t */ 1",
    "SELECT $$drop table t$$",
    "SELECT $q$ insert $q$",
    "SELECT replace(name, 'a', 'b'), copy, share, lock FROM t",
    "SELECT updated_at, deleted, inserted_by, into_x FROM t",
    "VALUES (1), (2)",
    "TABLE t",
    "SHOW transaction_read_only",
    "EXPLAIN SELECT * FROM t",
    "PRAGMA table_info(t)",
    "SAVEPOINT sa_savepoint_1",
    "RELEASE SAVEPOINT sa_savepoint_1",
    "ROLLBACK TO SAVEPOINT sa_savepoint_1",
    "SAVE TRANSACTION sa_savepoint_1",
    "BEGIN",
    "(SELECT 1) UNION (SELECT 2)",
    "SELECT prénom FROM clients",
]

WRITES = [
    "",
    "   ",
    "-- just a comment",
    "INSERT INTO t VALUES (1)",
    "update t set a = 1",
    "DELETE FROM t",
    "MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN DELETE",
    "REPLACE INTO t VALUES (1)",
    "CREATE TABLE t (id INTEGER)",
    "DROP TABLE t",
    "TRUNCATE t",
    "SET search_path = evil",
    "CALL p()",
    "DO $$ BEGIN DELETE FROM t; END $$",
    "COPY t FROM '/tmp/x'",
    "WITH x AS (INSERT INTO t VALUES (1) RETURNING id) SELECT * FROM x",
    "with x as (update t set a = 1 returning id) select * from x",
    "WITH x AS (DELETE FROM t RETURNING *) SELECT count(*) FROM x",
    "WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x",
    "EXPLAIN ANALYZE DELETE FROM t",
    "SELECT * INTO t2 FROM t",
    "SELECT * FROM t FOR UPDATE",
    "SELECT * FROM t FOR NO KEY UPDATE",
    "SELECT * FROM t FOR SHARE",
    "SELECT * FROM t FOR KEY SHARE",
    "SELECT * FROM t LOCK IN SHARE MODE",
    "PRAGMA user_version = 3",
    "SELECT 1; DELETE FROM t",
    "SELECT 'unterminated; DELETE FROM t",
    "SELECT /* unterminated DELETE FROM t",
    # Hidden from one database's reading, live SQL to another's (MySQL):
    "SELECT 1 /*! ; DELETE FROM t */",
    "SELECT 'x\\'; DELETE FROM t; -- '",
    "SELECT 1--1; DELETE FROM t",
]


@pytest.mark.parametrize("sql", READS)
def test_a_read_is_a_read(sql: str) -> None:
    assert is_write_sql(sql) is False


@pytest.mark.parametrize("sql", WRITES)
def test_anything_not_recognisably_a_read_is_a_write(sql: str) -> None:
    assert is_write_sql(sql) is True
