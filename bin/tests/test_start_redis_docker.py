#!/usr/bin/env python3
"""Guard: bin/start-redis-docker.sh runs a bounded, fork-free Redis (plan 8261684).

The keyspace is a ~2 MB PG-backed cache that shares a host with primary
PostgreSQL, so the launcher must cap memory with LRU eviction and must not
enable AOF or RDB persistence on the container's overlay filesystem.
"""
from __future__ import annotations

import os
import re
import unittest

_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "start-redis-docker.sh")


def _docker_run_command(text: str) -> str:
    joined = text.replace("\\\n", " ")
    for line in joined.splitlines():
        if "docker run" in line and "redis" in line:
            return line
    raise AssertionError("no `docker run ... redis` line in start-redis-docker.sh")


class StartRedisDockerTests(unittest.TestCase):
    def setUp(self):
        with open(_SCRIPT, encoding="utf-8") as fh:
            self.text = fh.read()
        self.cmd = _docker_run_command(self.text)

    def test_memory_is_bounded_with_lru_eviction(self):
        self.assertIn("--maxmemory", self.cmd)
        self.assertIn("--maxmemory-policy allkeys-lru", self.cmd)
        self.assertRegex(self.text, r'REDIS_MAXMEMORY="\$\{REDIS_MAXMEMORY:-256mb\}"')

    def test_rdb_snapshots_disabled(self):
        self.assertRegex(self.cmd, r'--save ""')

    def test_aof_not_enabled(self):
        self.assertNotIn("--appendonly yes", self.cmd)
        self.assertIsNone(re.search(r"appendonly\s+yes", self.cmd))

    def test_no_volume_pretending_to_be_durable(self):
        self.assertNotIn(" -v ", self.cmd)


if __name__ == "__main__":
    unittest.main()
