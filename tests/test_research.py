import json
import sqlite3
import sys
from contextlib import closing

import pytest
from test_harness import call
from test_harness import harness as harness

from webcodex.research import export_research


async def test_research_export_tracks_metadata_and_real_exit_without_payloads(harness, tmp_path):
    async with harness.mcp() as client:
        task = await call(
            client, "task_create", {"project": "local/project", "title": "測試命令退出狀態"}
        )
        await call(client, "task_create", {"project": "local/project", "title": "其他任務"})
        args = {"task_id": task["id"]}
        await call(
            client,
            "task_update",
            {**args, "research": {"strategy": "parallel", "ping_stack_version": "test-v1"}},
        )
        assert (await call(client, "task_get", args))["updated"] == task["updated"]
        await call(client, "task_update", {**args, "research": {"unsupported": "test"}}, error=True)
        job = await call(
            client,
            "exec_command",
            {
                **args,
                "argv": [sys.executable, "-c", "print('private output'); exit(4)"],
                "yield_time_ms": 2000,
            },
        )
        assert job["result"]["exit_code"] == 4
        await call(
            client,
            "task_update",
            {
                **args,
                "status": "completed",
                "summary": "驗證完成",
                "research": {"validation": "exit code 4"},
            },
        )
        db = harness.config.state_dir / "state.sqlite3"
        out = tmp_path / "research.sqlite3"
        stats = export_research(db, out, **args)
        assert stats["tasks"] == 1 and stats["research"] == 2
        with closing(sqlite3.connect(out)) as c:
            assert c.execute(
                "SELECT strategy,model,validation FROM research ORDER BY created"
            ).fetchall() == [("parallel", None, None), (None, None, "exit code 4")]
            assert c.execute("SELECT arguments FROM jobs").fetchone() == (None,)
            row = c.execute(
                "SELECT t.status, p.exit_code, t.execution_seconds FROM timings t JOIN processes p USING(task_id, process_id)"
            ).fetchone()
            assert row[:2] == ("succeeded", 4) and row[2] >= 0
        assert b"private output" not in out.read_bytes()
        with pytest.raises(FileExistsError):
            export_research(db, out)
        second = tmp_path / "full.sqlite3"
        assert export_research(db, second, include_arguments=True)["tasks"] == 2
        with closing(sqlite3.connect(second)) as c:
            assert (
                json.loads(c.execute("SELECT arguments FROM jobs").fetchone()[0])["argv"][0]
                == sys.executable
            )
