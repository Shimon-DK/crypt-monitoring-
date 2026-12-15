"""Метрики HTTP и логических чтений кеша в web-процессе."""

from django_prometheus.middleware import (  # type: ignore[import-untyped]
    PrometheusAfterMiddleware as BaseAfterMiddleware,
)
from prometheus_client import Counter

cache_lookups = Counter(
    "crypto_cache_total",
    "Cache lookups",
    labelnames=["key_prefix", "result"],
)
for prefix in ("analytics", "snapshot-detail:v1"):
    for result in ("hit", "miss"):
        cache_lookups.labels(prefix, result)


class PrometheusAfterMiddleware(BaseAfterMiddleware):
    def process_exception(self, request, exception):
        # В 2.5.0 обе ветви observe() учитывают одну ошибку. Длительность
        # измеряет process_response после формирования итогового ответа.
        self.metrics.exceptions_by_type.labels(type=type(exception).__name__).inc()
        if request.resolver_match is not None:
            self.metrics.exceptions_by_view.labels(
                view=self._get_view_name(request)
            ).inc()

    def label_metric(self, metric, request, response=None, **labels):
        # Для latency библиотека передаёт исходный, неограниченный HTTP-метод.
        if metric is self.metrics.requests_latency_by_view_method:
            labels["method"] = self._method(request)
        return super().label_metric(metric, request, response, **labels)
