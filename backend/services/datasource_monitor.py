"""
数据源健康监控服务

功能：
- 记录腾讯/Yahoo/Demo三个源的成功率
- 自动降级：腾讯财经连续失败3次→切换到demo
- 健康仪表盘：/api/system/health
- 持久化存储：定期保存到SQLite
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from backend.utils.quote import safe_float

logger = logging.getLogger(__name__)

# 延迟导入避免循环依赖
_storage = None
_prometheus_update = None

def _get_storage():
    global _storage
    if _storage is None:
        try:
            from backend.services.monitoring_storage import get_storage
            _storage = get_storage()
        except Exception as e:
            logger.warning("监控存储初始化失败: %s", type(e).__name__)
            _storage = False  # 标记为失败，避免重复尝试
    return _storage if _storage is not False else None


def _get_prometheus_update():
    """懒加载 prometheus_exporter.update_data_source_health。

    monitoring/rules/alerts.yml 的 4 条数据源告警全靠它喂的三个 gauge；
    exporter 不可用时静默降级（监控导出不能反过来弄断数据通路）。
    """
    global _prometheus_update
    if _prometheus_update is None:
        try:
            from backend.monitoring.prometheus_exporter import update_data_source_health
            _prometheus_update = update_data_source_health
        except Exception as e:
            logger.warning("Prometheus exporter 初始化失败: %s", type(e).__name__)
            _prometheus_update = False
    return _prometheus_update if _prometheus_update is not False else None


DataSourceType = Literal["tencent", "yahoo", "demo", "unknown"]

# DataSourceMetrics.status（4 档字符串）→ exporter 文档化的 3 档整型
# （0=down, 1=degraded, 2=healthy）。warning(70-90%) 归 2：功能正常档；
# 其 <80% 段由 LowDataSourceSuccessRate 走 success_rate gauge 单独捕获。
_STATUS_CODE = {"critical": 0, "degraded": 1, "warning": 2, "healthy": 2, "unknown": 2}


@dataclass
class DataSourceMetrics:
    """单个数据源的监控指标"""

    name: DataSourceType
    total_requests: int = 0
    success_count: int = 0
    failure_count: int = 0
    consecutive_failures: int = 0
    last_success_at: str | None = None
    last_failure_at: str | None = None
    avg_response_time_ms: float = 0.0
    response_times: list[float] = field(default_factory=list)

    @property
    def success_rate(self) -> float:
        """成功率百分比"""
        if self.total_requests == 0:
            return 0.0
        return (self.success_count / self.total_requests) * 100

    @property
    def is_healthy(self) -> bool:
        """健康状态：成功率>80% 且连续失败<3次

        零请求不是"健康"。此前 total_requests==0 时 success_rate 为 0.0，
        `0.0 >= 80.0` 本来是 False，但 consecutive_failures<3 会把它翻回来
        ——从未被调用过的源在 /api/system/health 里读作 is_healthy=true，
        和"刚刚还成功过"同形。没有观测就没有结论。
        """
        if self.total_requests == 0:
            return False
        return self.success_rate >= 80.0 and self.consecutive_failures < 3

    @property
    def status(self) -> str:
        """状态标签"""
        if self.total_requests == 0:
            # 从未记录过请求：unknown 而非 critical（没坏，只是没测过），
            # 更不能是 healthy。
            return "unknown"
        if self.consecutive_failures >= 3:
            return "degraded"
        elif self.success_rate >= 90:
            return "healthy"
        elif self.success_rate >= 70:
            return "warning"
        else:
            return "critical"


class DataSourceMonitor:
    """数据源健康监控器"""

    def __init__(self):
        self._metrics: dict[DataSourceType, DataSourceMetrics] = {
            "tencent": DataSourceMetrics("tencent"),
            "yahoo": DataSourceMetrics("yahoo"),
            "demo": DataSourceMetrics("demo"),
            "unknown": DataSourceMetrics("unknown"),
        }
        self._degraded_sources: set[DataSourceType] = set()
        # get_monitor() 返回进程级单例，record_* 在 FastAPI 线程池多线程并发调用，
        # 对计数/列表/降级集合的读改写须持锁（实例锁在真单例下有效）。
        self._lock = threading.RLock()

    def _export_prometheus(self, source: DataSourceType, m: DataSourceMetrics) -> None:
        """把该源最新指标同步到 Prometheus gauge（须在 _lock 内调用）。

        只导出有真实流量的源——零流量源不落盘，否则 success_rate=0 会被
        告警当成"完全不可用"误报。
        """
        update = _get_prometheus_update()
        if update is None:
            return
        try:
            update(source, _STATUS_CODE[m.status], m.success_rate, m.avg_response_time_ms)
        except Exception as e:
            logger.debug("Prometheus 指标更新失败（非致命）: %s", type(e).__name__)

    def record_success(self, source: DataSourceType, response_time_ms: float = 0.0):
        """记录成功请求"""
        if source not in self._metrics:
            return

        with self._lock:
            m = self._metrics[source]
            m.total_requests += 1
            m.success_count += 1
            m.consecutive_failures = 0  # 重置连续失败计数
            m.last_success_at = datetime.now(timezone.utc).isoformat()

            # 记录响应时间
            response_time_ms = safe_float(response_time_ms)
            if response_time_ms is not None and response_time_ms > 0:
                m.response_times.append(response_time_ms)
                # 保留最近100次
                if len(m.response_times) > 100:
                    m.response_times.pop(0)
                count = len(m.response_times)
                m.avg_response_time_ms = sum(value / count for value in m.response_times)

            # 成功后可能恢复健康状态
            if source in self._degraded_sources and m.is_healthy:
                self._degraded_sources.discard(source)
                logger.info("[Monitor] source 已恢复健康状态")

            self._export_prometheus(source, m)

    def record_failure(self, source: DataSourceType, error_msg: str = ""):
        """记录失败请求"""
        if source not in self._metrics:
            return

        with self._lock:
            m = self._metrics[source]
            m.total_requests += 1
            m.failure_count += 1
            m.consecutive_failures += 1
            m.last_failure_at = datetime.now(timezone.utc).isoformat()

            # 连续失败3次触发降级
            if m.consecutive_failures >= 3 and source not in self._degraded_sources:
                self._degraded_sources.add(source)
            logger.warning("[Monitor] source degraded")

            self._export_prometheus(source, m)

    def should_use_source(self, source: DataSourceType) -> bool:
        """判断是否应该使用该数据源"""
        if source == "demo":
            return True  # Demo总是可用
        return source not in self._degraded_sources

    def get_preferred_source(self, symbol: str) -> DataSourceType:
        """获取推荐数据源"""
        from backend.tools.tencent_provider import is_cn_symbol

        # A股优先腾讯
        if is_cn_symbol(symbol):
            if self.should_use_source("tencent"):
                return "tencent"
            else:
                return "demo"

        # 海外股票优先Yahoo
        if self.should_use_source("yahoo"):
            return "yahoo"

        return "demo"

    def get_health_report(self) -> dict[str, Any]:
        """生成健康报告并持久化"""
        with self._lock:
            report = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "overall_status": self._calculate_overall_status(),
                "degraded_sources": list(self._degraded_sources),
                "sources": {
                    name: {
                        "status": m.status,
                        "total_requests": m.total_requests,
                        "success_count": m.success_count,
                        "failure_count": m.failure_count,
                        # 零请求时 success_rate 的 0.0 不是观测结果，别当数字报出去
                        "success_rate": None if m.total_requests == 0 else round(m.success_rate, 2),
                        "consecutive_failures": m.consecutive_failures,
                        "last_success_at": m.last_success_at,
                        "last_failure_at": m.last_failure_at,
                        # 同上：没发过请求时 avg_response_time_ms 的 0.0 会被读成
                        # "0 毫秒响应"（最快），那是没测过而不是测得多快。
                        "avg_response_time_ms": (
                            None if m.total_requests == 0 else round(m.avg_response_time_ms, 2)
                        ),
                        "is_healthy": m.is_healthy,
                    }
                    for name, m in self._metrics.items()
                },
            }

        # 持久化存储（异步，不阻塞主流程）
        try:
            storage = _get_storage()
            if storage:
                storage.save_health_snapshot(report["sources"])
        except Exception as e:
            logger.debug("监控数据持久化失败（非致命）: %s", type(e).__name__)

        return report

    def _calculate_overall_status(self) -> str:
        """计算整体状态"""
        if len(self._degraded_sources) >= 2:
            return "critical"
        elif len(self._degraded_sources) == 1:
            return "degraded"

        # 检查各源成功率：只对有过请求的源取平均——零流量源 success_rate=0，
        # 计入分母会把 healthy(≥90) 压成数学不可达，健康检查永远 warning/degraded
        active = [m for m in self._metrics.values() if m.total_requests > 0]
        avg_success_rate = (
            sum(m.success_rate for m in active) / len(active) if active else 0.0
        )
        if avg_success_rate >= 90:
            return "healthy"
        elif avg_success_rate >= 70:
            return "warning"
        else:
            return "degraded"

    def reset_stats(self):
        """重置统计数据（用于测试）"""
        with self._lock:
            for m in self._metrics.values():
                m.total_requests = 0
                m.success_count = 0
                m.failure_count = 0
                m.consecutive_failures = 0
                m.last_success_at = None
                m.last_failure_at = None
                m.avg_response_time_ms = 0.0
                m.response_times.clear()
            self._degraded_sources.clear()


# 全局单例
_monitor: DataSourceMonitor | None = None


def get_monitor() -> DataSourceMonitor:
    """获取全局监控器实例"""
    global _monitor
    if _monitor is None:
        _monitor = DataSourceMonitor()
    return _monitor


__all__ = ["DataSourceMonitor", "get_monitor", "DataSourceType"]
