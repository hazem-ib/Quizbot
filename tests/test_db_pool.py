import unittest
from unittest.mock import patch

import psycopg2
from fastapi import HTTPException

from api.index import PooledConn


class _FakeCursor:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, query):
        if self.connection.fail_ping:
            raise psycopg2.OperationalError("stale connection")


class _FakeConnection:
    def __init__(self, fail_ping=False):
        self.fail_ping = fail_ping
        self.closed = 0
        self.autocommit = False

    def cursor(self):
        return _FakeCursor(self)


class _FakePool:
    def __init__(self, connections):
        self.connections = list(connections)
        self.closed_connections = []

    def getconn(self):
        return self.connections.pop(0)

    def putconn(self, connection, close=False):
        if close:
            connection.closed = 1
            self.closed_connections.append(connection)


class _ExhaustedPool:
    def getconn(self):
        raise psycopg2.pool.PoolError("connection pool exhausted")


class PooledConnectionTests(unittest.TestCase):
    def test_discards_stale_connection_and_retries_with_a_healthy_one(self):
        stale = _FakeConnection(fail_ping=True)
        healthy = _FakeConnection()
        pool = _FakePool([stale, healthy])

        with patch("api.index.get_pool", return_value=pool):
            with PooledConn(readonly=True) as connection:
                self.assertIs(connection, healthy)
                self.assertTrue(connection.autocommit)

        self.assertEqual(stale.closed, 1)
        self.assertFalse(healthy.autocommit)

    def test_returns_service_unavailable_after_both_connection_attempts_fail(self):
        stale_connections = [_FakeConnection(fail_ping=True) for _ in range(2)]
        pool = _FakePool(stale_connections)

        with patch("api.index.get_pool", return_value=pool):
            with self.assertRaises(HTTPException) as raised:
                PooledConn().__enter__()

        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(len(pool.closed_connections), 2)

    def test_reports_service_unavailable_when_pool_is_exhausted(self):
        with patch("api.index.get_pool", return_value=_ExhaustedPool()), \
                patch("api.index._POOL_WAIT_SECONDS", 0.1):
            with self.assertRaises(HTTPException) as raised:
                PooledConn().__enter__()

        self.assertEqual(raised.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
