from __future__ import annotations

import json
import re
import time
import urllib.request
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime

from pilot.config.mariadb import MariaDBConfig
from pilot.config.monitor import db_host_log_path
from pilot.core.server.monitoring_proc import (
    CPU_STAT_FIELDS,
    DISK_DEVICE_PATTERN,
    NET_IFACE_EXCLUDE,
    get_byte_rates,
    get_cpu_breakdown,
)

LINE_PATTERN = re.compile(r"^(?P<name>[a-zA-Z_:][\w:]*)(?:\{(?P<labels>.*)\})?\s+(?P<value>\S+)")
LABEL_PATTERN = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


class NodeExporterSample:
    """One scrape of a node_exporter text page, read in the shapes ProcMetricsReader returns."""

    def __init__(self, text: str) -> None:
        self.metrics: dict[str, list[tuple[dict[str, str], float]]] = defaultdict(list)
        for line in text.splitlines():
            match = LINE_PATTERN.match(line)
            if not match:
                continue
            labels = dict(LABEL_PATTERN.findall(match["labels"] or ""))
            self.metrics[match["name"]].append((labels, float(match["value"])))

    def get_value(self, name: str, **labels: str) -> float:
        """The first value of a metric whose labels match, or 0."""
        for metric_labels, value in self.metrics.get(name, []):
            if all(metric_labels.get(key) == wanted for key, wanted in labels.items()):
                return value
        return 0.0

    def get_sum(self, name: str, label: str, keep: Callable[[str], bool]) -> float:
        """The sum of a metric over the label values that `keep` accepts."""
        return sum(value for labels, value in self.metrics.get(name, []) if keep(labels.get(label, "")))

    @property
    def cpu_count(self) -> int:
        return len({labels.get("cpu") for labels, _ in self.metrics.get("node_cpu_seconds_total", [])})

    def cpu_fields(self) -> dict[str, float]:
        """Cumulative CPU seconds per state, over all CPUs."""
        totals = dict.fromkeys(CPU_STAT_FIELDS, 0.0)
        for labels, value in self.metrics.get("node_cpu_seconds_total", []):
            if labels.get("mode") in totals:
                totals[labels["mode"]] += value
        return totals

    def net_fields(self) -> dict[str, int]:
        """The network counters, without loopback."""
        keep = lambda device: device not in NET_IFACE_EXCLUDE  # noqa: E731
        return {
            "rx_bytes": int(self.get_sum("node_network_receive_bytes_total", "device", keep)),
            "tx_bytes": int(self.get_sum("node_network_transmit_bytes_total", "device", keep)),
        }

    def disk_io_fields(self) -> dict[str, int]:
        """Whole disks only, as on this host."""
        keep = lambda device: bool(DISK_DEVICE_PATTERN.match(device))  # noqa: E731
        return {
            "read_bytes": int(self.get_sum("node_disk_read_bytes_total", "device", keep)),
            "write_bytes": int(self.get_sum("node_disk_written_bytes_total", "device", keep)),
        }

    def load_average(self) -> tuple[float, float, float]:
        return self.get_value("node_load1"), self.get_value("node_load5"), self.get_value("node_load15")

    def memory_usage(self) -> dict:
        """The memory and swap usage, counted as psutil counts it."""
        total_bytes = int(self.get_value("node_memory_MemTotal_bytes"))
        free_bytes = int(self.get_value("node_memory_MemFree_bytes"))
        cached_bytes = int(
            self.get_value("node_memory_Cached_bytes")
            + self.get_value("node_memory_SReclaimable_bytes")
            + self.get_value("node_memory_Buffers_bytes")
        )
        used_bytes = max(total_bytes - free_bytes - cached_bytes, 0)
        swap_total_bytes = int(self.get_value("node_memory_SwapTotal_bytes"))
        return {
            "total_bytes": total_bytes,
            "used_bytes": used_bytes,
            "cached_bytes": cached_bytes,
            "free_bytes": free_bytes,
            "swap_used_bytes": swap_total_bytes - int(self.get_value("node_memory_SwapFree_bytes")),
            "swap_total_bytes": swap_total_bytes,
            "percent": round(used_bytes / total_bytes * 100, 2) if total_bytes else 0.0,
        }

    def storage_usage(self) -> dict:
        """The usage of the root filesystem."""
        total_bytes = int(self.get_value("node_filesystem_size_bytes", mountpoint="/"))
        free_bytes = int(self.get_value("node_filesystem_free_bytes", mountpoint="/"))
        used_bytes = total_bytes - free_bytes
        return {
            "disk": {
                "total_bytes": total_bytes,
                "used_bytes": used_bytes,
                "free_bytes": free_bytes,
                "percent": round(used_bytes / total_bytes * 100, 2) if total_bytes else 0.0,
            }
        }


class DatabaseHostMonitor:
    """System metrics of a separate database host, read from its node_exporter. An unreachable
    exporter skips the sample, so the daemon keeps monitoring this host."""

    timeout_seconds = 3.0

    def __init__(self, url: str) -> None:
        self.url = url
        self._before: tuple[float, NodeExporterSample] | None = None

    @classmethod
    def for_config(cls, config: MariaDBConfig) -> DatabaseHostMonitor | None:
        return cls(config.metrics_url) if config.metrics_url else None

    def get_sample(self) -> NodeExporterSample:
        with urllib.request.urlopen(self.url, timeout=self.timeout_seconds) as response:
            return NodeExporterSample(response.read().decode())

    def sample(self) -> None:
        """Read the counters before the sample window."""
        try:
            self._before = (time.monotonic(), self.get_sample())
        except (OSError, ValueError):
            self._before = None

    def collect(self) -> dict | None:
        """Write and return the system metrics record of the database host."""
        if self._before is None:
            return None
        started, before = self._before
        try:
            after = self.get_sample()
        except (OSError, ValueError):
            return None

        seconds = max(time.monotonic() - started, 0.001)
        breakdown = get_cpu_breakdown(before.cpu_fields(), after.cpu_fields())
        record = {
            "time": datetime.now(UTC).isoformat(),
            "cpu_count": after.cpu_count,
            "load_avg": after.load_average(),
            "cpu_percent": round(100 - breakdown["idle"], 2),
            "cpu_breakdown": breakdown,
            "memory": after.memory_usage(),
            "storage": after.storage_usage(),
            "network": get_byte_rates(before.net_fields(), after.net_fields(), seconds),
            "disk_io": get_byte_rates(before.disk_io_fields(), after.disk_io_fields(), seconds),
        }
        with db_host_log_path().open("a") as log_file:
            log_file.write(json.dumps(record) + "\n")
        return record
