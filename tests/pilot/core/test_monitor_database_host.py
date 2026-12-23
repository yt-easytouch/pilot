import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from pilot.config import BenchConfig, MariaDBConfig, RedisConfig, WorkerConfig
from pilot.config.monitor import db_host_log_path
from pilot.core.bench import Bench
from pilot.core.database.engines import MariaDB
from pilot.core.server.monitoring import Monitor, MonitorConfigurator
from pilot.core.server.monitoring_database_host import DatabaseHostMonitor, NodeExporterSample
from pilot.exceptions import ConfigError

GIB = 1024**3


@pytest.fixture(autouse=True)
def _confine_monitor_logs_to_tmp_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("pilot.core.server.Server.root", tmp_path)
    db_host_log_path().parent.mkdir(parents=True)


def _page(cpu_idle: float = 100.0, cpu_user: float = 10.0, rx: int = 1000, read: int = 4096) -> str:
    return f"""# HELP node_cpu_seconds_total Seconds the CPUs spent in each mode.
# TYPE node_cpu_seconds_total counter
node_cpu_seconds_total{{cpu="0",mode="idle"}} {cpu_idle}
node_cpu_seconds_total{{cpu="0",mode="user"}} {cpu_user}
node_cpu_seconds_total{{cpu="1",mode="idle"}} {cpu_idle}
node_cpu_seconds_total{{cpu="1",mode="user"}} {cpu_user}
node_load1 0.5
node_load5 0.25
node_load15 0.125
node_memory_MemTotal_bytes {4 * GIB}
node_memory_MemFree_bytes {1 * GIB}
node_memory_Cached_bytes {1 * GIB}
node_memory_SReclaimable_bytes 0
node_memory_Buffers_bytes 0
node_memory_SwapTotal_bytes {2 * GIB}
node_memory_SwapFree_bytes {2 * GIB - 1024}
node_filesystem_size_bytes{{device="/dev/sda1",fstype="ext4",mountpoint="/"}} {40 * GIB}
node_filesystem_free_bytes{{device="/dev/sda1",fstype="ext4",mountpoint="/"}} {30 * GIB}
node_filesystem_size_bytes{{device="tmpfs",fstype="tmpfs",mountpoint="/run"}} {1 * GIB}
node_network_receive_bytes_total{{device="lo"}} 999999
node_network_receive_bytes_total{{device="enp7s0"}} {rx}
node_network_transmit_bytes_total{{device="enp7s0"}} {rx}
node_disk_read_bytes_total{{device="sda"}} {read}
node_disk_read_bytes_total{{device="sda1"}} 999999
node_disk_written_bytes_total{{device="sda"}} {read}
"""


def test_sample_reads_cpu_count_load_and_cpu_seconds() -> None:
    sample = NodeExporterSample(_page())

    assert sample.cpu_count == 2
    assert sample.load_average() == (0.5, 0.25, 0.125)
    assert sample.cpu_fields()["idle"] == 200.0
    assert sample.cpu_fields()["steal"] == 0.0


def test_sample_memory_counts_cache_as_not_used() -> None:
    memory = NodeExporterSample(_page()).memory_usage()

    assert memory["total_bytes"] == 4 * GIB
    assert memory["used_bytes"] == 2 * GIB
    assert memory["percent"] == 50.0
    assert memory["swap_total_bytes"] == 2 * GIB
    assert memory["swap_used_bytes"] == 1024


def test_sample_storage_reads_the_root_filesystem_only() -> None:
    disk = NodeExporterSample(_page()).storage_usage()["disk"]

    assert disk["total_bytes"] == 40 * GIB
    assert disk["used_bytes"] == 10 * GIB
    assert disk["percent"] == 25.0


def test_sample_io_skips_loopback_and_partitions() -> None:
    sample = NodeExporterSample(_page(rx=1000, read=4096))

    assert sample.net_fields() == {"rx_bytes": 1000, "tx_bytes": 1000}
    assert sample.disk_io_fields() == {"read_bytes": 4096, "write_bytes": 4096}


def test_collect_writes_a_system_record_for_the_database_host() -> None:
    monitor = DatabaseHostMonitor("http://10.0.0.3:9100/metrics")
    pages = iter([_page(cpu_idle=100, cpu_user=10), _page(cpu_idle=130, cpu_user=20)])
    with patch.object(monitor, "get_sample", side_effect=lambda: NodeExporterSample(next(pages))):
        monitor.sample()
        record = monitor.collect()

    assert record is not None
    assert record["cpu_count"] == 2
    assert record["cpu_percent"] == 25.0
    assert record["memory"]["total_bytes"] == 4 * GIB
    assert json.loads(db_host_log_path().read_text().splitlines()[-1])["cpu_percent"] == 25.0


def test_unreachable_exporter_skips_the_record() -> None:
    monitor = DatabaseHostMonitor("http://10.0.0.3:9100/metrics")
    with patch.object(monitor, "get_sample", side_effect=OSError("connection refused")):
        monitor.sample()
        assert monitor.collect() is None

    assert not db_host_log_path().exists()


def test_database_sample_uses_the_database_host_memory(tmp_path: Path) -> None:
    config = BenchConfig(
        name="biti",
        python_version="3.14",
        mariadb=MariaDBConfig(),
        redis=RedisConfig(),
        workers=WorkerConfig(),
    )
    with patch.object(MonitorConfigurator, "setup"):
        monitor = Monitor(Bench(config, tmp_path))
    database = MagicMock(spec=MariaDB)
    database.get_global_status.return_value = {"Threads_connected": "2"}
    database.get_global_variables.return_value = {"max_connections": "150"}

    with patch("pilot.core.database.make_database", return_value=database):
        record = monitor.collect_database_metrics(total_ram_bytes=4 * GIB)

    assert record is not None
    assert record["total_ram_bytes"] == 4 * GIB
    assert record["Threads_connected"] == 2


def test_for_config_needs_a_metrics_url() -> None:
    assert DatabaseHostMonitor.for_config(MariaDBConfig()) is None
    assert DatabaseHostMonitor.for_config(MariaDBConfig(metrics_url="http://10.0.0.3:9100/metrics"))


def test_metrics_url_must_be_http() -> None:
    MariaDBConfig(metrics_url="https://db.internal/metrics").validate()
    with pytest.raises(ConfigError, match="metrics_url"):
        MariaDBConfig(metrics_url="file:///etc/passwd").validate()
