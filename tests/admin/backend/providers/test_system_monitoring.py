from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from admin.backend.providers.server.monitoring import SystemMonitoringProvider
from pilot.config.monitor import db_host_log_path


@pytest.fixture(autouse=True)
def _confine_monitor_logs_to_tmp_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("pilot.core.server.Server.root", tmp_path)
    db_host_log_path().parent.mkdir(parents=True)


def test_database_host_history_reads_its_own_log() -> None:
    record = {
        "time": datetime.now(UTC).isoformat(),
        "cpu_count": 2,
        "load_avg": [0.5, 0.25, 0.125],
        "cpu_breakdown": {"user": 20.0, "system": 5.0, "iowait": 0.0, "irq": 0.0, "other": 0.0},
        "memory": {"total_bytes": 4096, "used_bytes": 2048, "swap_used_bytes": 0, "swap_total_bytes": 1024},
        "storage": {"disk": {"used_bytes": 10, "total_bytes": 40, "percent": 25.0}},
    }
    db_host_log_path().write_text(json.dumps(record) + "\n")

    history = SystemMonitoringProvider(bench_root=None, window="1h", host="database").get_history()  # type: ignore[arg-type]

    system = history["system"]
    assert [point["Busy User"] for point in system["points"]] == [20.0]
    assert system["cpu_count"] == 2
    assert system["memory_total_bytes"] == 4096
    assert system["swap_total_bytes"] == 1024
    assert system["storage"]["disk"]["percent"] == 25.0
    assert history["application"]["services"] == []
