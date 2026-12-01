"""进程内低基数指标：按 Prometheus 文本格式导出请求、运行、工具和 RAG 统计。"""

from __future__ import annotations

from threading import RLock
from typing import Iterable


_BUCKETS = (5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000)


def _labels_text(labels: dict[str, str]) -> str:
    """把标签字典渲染为 Prometheus 的 label 片段。"""
    if not labels:
        return ""
    body = ",".join(f'{key}="{str(value).replace(chr(34), chr(92) + chr(34))}"' for key, value in sorted(labels.items()))
    return "{" + body + "}"


class MetricsRegistry:
    """保存计数器与直方图；只允许低基数标签进入指标。"""

    def __init__(self, histogram_buckets: Iterable[int] = _BUCKETS) -> None:
        """初始化计数器、直方图和并发锁。"""
        self._buckets = tuple(sorted({int(value) for value in histogram_buckets if value > 0}))
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._histograms: dict[tuple[str, tuple[tuple[str, str], ...]], dict] = {}
        self._lock = RLock()

    def inc(self, name: str, value: float = 1.0, **labels: str) -> None:
        """递增计数器，标签值按字符串归一化。"""
        if not name:
            raise ValueError("metric name is required")
        key = (name, tuple(sorted((str(k), str(v)) for k, v in labels.items())))
        with self._lock:
            self._counters[key] = self._counters.get(key, 0.0) + float(value)

    def observe(self, name: str, value: float, **labels: str) -> None:
        """记录一次耗时观察值，用于生成直方图。"""
        if not name:
            raise ValueError("metric name is required")
        key = (name, tuple(sorted((str(k), str(v)) for k, v in labels.items())))
        with self._lock:
            histogram = self._histograms.setdefault(
                key, {"count": 0, "sum": 0.0, "buckets": {bound: 0 for bound in self._buckets}},
            )
            histogram["count"] += 1
            histogram["sum"] += float(value)
            for bound in self._buckets:
                # Prometheus 的桶是累计计数：值 <= 上界时该桶及之后所有桶都加一。
                if value <= bound:
                    histogram["buckets"][bound] += 1

    def snapshot(self) -> dict[str, float]:
        """返回计数器快照，便于测试和调试接口使用。"""
        with self._lock:
            return {f"{name}{_labels_text(dict(labels))}": value for (name, labels), value in self._counters.items()}

    def render(self) -> str:
        """生成 Prometheus 0.0.4 文本格式；每个指标名只声明一次 TYPE。"""
        lines: list[str] = []
        with self._lock:
            counter_groups: dict[str, list] = {}
            for (name, labels), value in self._counters.items():
                counter_groups.setdefault(name, []).append((labels, value))
            for name in sorted(counter_groups):
                lines.append(f"# TYPE {name} counter")
                for labels, value in sorted(counter_groups[name]):
                    lines.append(f"{name}{_labels_text(dict(labels))} {value}")

            histogram_groups: dict[str, list] = {}
            for (name, labels), histogram in self._histograms.items():
                base_name = name if name.endswith("_ms") else f"{name}_ms"
                histogram_groups.setdefault(base_name, []).append((labels, histogram))
            for base_name in sorted(histogram_groups):
                lines.append(f"# TYPE {base_name} histogram")
                for labels, histogram in sorted(histogram_groups[base_name]):
                    label_dict = dict(labels)
                    for bound in self._buckets:
                        bucket_labels = dict(label_dict, le=str(bound))
                        lines.append(f"{base_name}_bucket{_labels_text(bucket_labels)} {histogram['buckets'].get(bound, 0)}")
                    inf_labels = dict(label_dict, le="+Inf")
                    lines.append(f"{base_name}_bucket{_labels_text(inf_labels)} {histogram['count']}")
                    lines.append(f"{base_name}_sum{_labels_text(label_dict)} {round(histogram['sum'], 3)}")
                    lines.append(f"{base_name}_count{_labels_text(label_dict)} {histogram['count']}")
        return "\n".join(lines) + "\n"

    def reset(self) -> None:
        """清空指标，仅用于测试隔离。"""
        with self._lock:
            self._counters.clear()
            self._histograms.clear()


METRICS = MetricsRegistry()
