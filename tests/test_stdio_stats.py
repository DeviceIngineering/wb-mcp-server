"""Регрессия: статистика вызовов и wb_degradations в stdio-режиме.

init_db и set_stats_callback вызывались только из lifespan в app.py (web-режим),
поэтому в stdio база stats.db не создавалась, а wb_degradations отвечал
«деградаций нет», даже когда падал каждый вызов.

Тесты поднимают настоящий сервер по stdio MCP-клиентом. Сеть и ключи не нужны:
вызовы падают на несуществующем магазине.
"""

import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO_ROOT = Path(__file__).resolve().parents[1]
FAILING_TOOL = "wb_prices_list"


def _probe(data_dir: Path, calls: int) -> dict:
    """Сделать `calls` падающих вызовов по stdio и вернуть ответ wb_degradations."""
    env = {k: v for k, v in os.environ.items() if k not in ("WB_API_TOKEN", "WB_TOOLSETS")}
    env |= {"DATA_DIR": str(data_dir), "PYTHONPATH": str(REPO_ROOT)}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from wb_mcp.server import main; main()"],
        env=env,
    )

    async def run():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                for _ in range(calls):
                    await session.call_tool(FAILING_TOOL, {"shop_id": "no-such-shop"})
                result = await session.call_tool("wb_degradations", {})
                return json.loads(result.content[0].text)

    return asyncio.run(asyncio.wait_for(run(), 60))


def _recorded(data_dir: Path) -> list[tuple]:
    conn = sqlite3.connect(data_dir / "stats.db")
    try:
        return conn.execute(
            "SELECT success, shop_id FROM tool_calls WHERE tool_name = ?", (FAILING_TOOL,)
        ).fetchall()
    finally:
        conn.close()


def test_stdio_records_failed_calls(tmp_path):
    verdict = _probe(tmp_path, calls=3)

    assert (tmp_path / "stats.db").exists(), "stdio-режим не создал базу статистики"
    assert _recorded(tmp_path) == [(0, "no-such-shop")] * 3
    # Без прежних успехов это ещё не деградация, но вердикт опирается на данные.
    assert verdict["status"] == "ok"
    assert "учтено вызовов: 3" in verdict["message"]


def test_stdio_detects_degradation(tmp_path):
    """Инструмент раньше работал, а теперь падает: wb_degradations его называет."""
    _probe(tmp_path, calls=0)  # создаёт базу со схемой
    conn = sqlite3.connect(tmp_path / "stats.db")
    conn.execute("INSERT INTO tool_calls (tool_name, duration_ms, success) VALUES (?, 1, 1)", (FAILING_TOOL,))
    conn.commit()
    conn.close()

    verdict = _probe(tmp_path, calls=3)

    assert verdict["status"] == "degraded", verdict
    assert [t["tool"] for t in verdict["tools"]] == [FAILING_TOOL]


def test_no_calls_is_no_data(tmp_path):
    assert _probe(tmp_path, calls=0)["status"] == "no_data"


def test_unwritable_data_dir_does_not_kill_server(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    assert _probe(blocker / "data", calls=1)["status"] == "no_data"


def test_corrupt_stats_db_does_not_kill_server(tmp_path):
    (tmp_path / "stats.db").write_bytes(b"not a database" * 100)
    assert _probe(tmp_path, calls=1)["status"] == "no_data"
