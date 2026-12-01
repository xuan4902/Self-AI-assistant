from app.core.metrics import MetricsRegistry


def test_render_declares_each_metric_once_and_buckets_are_cumulative():
    """Prometheus 文本每个指标只能有一个 TYPE，累计桶必须包含所有较小观察值。"""
    registry = MetricsRegistry(histogram_buckets=(5, 10))
    registry.inc("demo_total", route="/a")
    registry.inc("demo_total", route="/b")
    registry.observe("demo_duration", 3, route="/a")
    registry.observe("demo_duration", 8, route="/a")

    text = registry.render()

    assert text.count("# TYPE demo_total counter") == 1
    assert text.count("# TYPE demo_duration_ms histogram") == 1
    assert 'demo_duration_ms_bucket{le="5",route="/a"} 1' in text
    assert 'demo_duration_ms_bucket{le="10",route="/a"} 2' in text
    assert 'demo_duration_ms_bucket{le="+Inf",route="/a"} 2' in text
