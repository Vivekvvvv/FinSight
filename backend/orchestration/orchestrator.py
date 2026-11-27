# -*- coding: utf-8 -*-
"""
ToolOrchestrator utilities for data source orchestration,
fallback handling, caching, validation, and trace metadata.
"""

import sys
import os
import logging
import math
from typing import Dict, List, Optional, Any, Callable, Union
from dataclasses import dataclass, field
from datetime import datetime, timezone
import time

# 将项目根目录加入 Python 路径
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from backend.orchestration.cache import DataCache
from backend.orchestration.validator import DataValidator, ValidationResult
from backend.orchestration.data_context import DataContextCollector, extract_context_fields
from backend.orchestration.trace_emitter import get_trace_emitter
from backend.services import CircuitBreaker
from backend.utils.quote import safe_int
from backend.metrics import (
    observe_orch_latency,
    increment_cache_hit,
    increment_fallback,
    increment_failure,
)

logger = logging.getLogger(__name__)

_prometheus_module = None


def _get_prometheus_module():
    """懒加载 prometheus_exporter。

    backend.metrics 在 prometheus_client 缺席时能降级成 no-op；直接顶层
    import exporter 反而会让整条取数链路在缺依赖时炸掉，故同样懒加载+禁用。
    """
    global _prometheus_module
    if _prometheus_module is None:
        try:
            from backend.monitoring import prometheus_exporter
            _prometheus_module = prometheus_exporter
        except Exception:
            _prometheus_module = False
    return _prometheus_module if _prometheus_module is not False else None


def _positive_env_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, default))
    except Exception:
        return default
    return value if value > 0 else default


@dataclass
class DataSource:
    """Data source definition."""
    name: str
    fetch_func: Callable
    priority: int  # Smaller value means higher priority
    rate_limit: int  # Maximum calls per minute
    last_success: Optional[datetime] = None
    consecutive_failures: int = 0
    total_calls: int = 0
    total_successes: int = 0
    cooldown_seconds: int = 0
    last_fail: Optional[datetime] = None
    # last_fail 的 datetime 被 get_stats 按 .isoformat() 序列化展示，不能换型；
    # 冷却/健康跳过的区间计时另用单调钟锚点——墙钟后跳会把 elapsed 拉负，
    # 故障源被永久跳过（静默失能）；前跳则瞬间过窗、死源立刻重试。
    last_fail_monotonic: Optional[float] = None


@dataclass
class FetchResult:
    """获取结果"""
    success: bool
    data: Any = None
    source: str = ""
    cached: bool = False
    validation: Optional[ValidationResult] = None
    error: Optional[str] = None
    duration_ms: float = 0
    as_of: Optional[str] = None
    currency: Optional[str] = None
    adjustment: Optional[str] = None
    data_context: Optional[Dict[str, Any]] = None
    # Additional observability fields for fallback and trace metadata
    fallback_used: bool = False
    tried_sources: List[str] = field(default_factory=list)
    trace: Dict[str, Any] = field(default_factory=dict)
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            'success': self.success,
            'data': self.data,
            'source': self.source,
            'cached': self.cached,
            'validation': self.validation.to_dict() if self.validation else None,
            'error': self.error,
            'duration_ms': self.duration_ms,
            'as_of': self.as_of,
            'currency': self.currency,
            'adjustment': self.adjustment,
            'data_context': self.data_context,
            'fallback_used': self.fallback_used,
            'tried_sources': self.tried_sources,
            'trace': self.trace,
        }


class ToolOrchestrator:
    """
    Orchestrates multi-source data retrieval with:
    - priority-aware source selection
    - fallback when primary sources fail
    - caching and validation
    - source statistics and trace metadata
    """
    
    def __init__(self, tools_module=None, circuit_breaker: Optional[CircuitBreaker] = None):
        """Initialize orchestrator and optional tool module."""
        self.cache = DataCache()
        self.validator = DataValidator()
        self.sources: Dict[str, List[DataSource]] = {}
        self.tools_module = tools_module
        self.circuit_breaker = circuit_breaker or CircuitBreaker(
            failure_threshold=_positive_env_int("CB_FAILURE_THRESHOLD", 3),
            recovery_timeout=_positive_env_int("CB_RECOVERY_TIMEOUT", 120),
            half_open_success_threshold=_positive_env_int("CB_HALF_OPEN_SUCCESS", 1),
        )
        self._stats = {
            'total_requests': 0,
            'cache_hits': 0,
            'cache_misses': 0,
            'fallback_used': 0,
            'total_failures': 0,
            'sources': {},  # name -> {'calls': int, 'success': int, 'fail': int}
        }
        self.health_fail_rate_threshold = 0.6
        self.health_min_calls = 3
        self.health_skip_seconds = 300
        self.health_latency_threshold_ms = _positive_env_int("PRICE_HEALTH_LATENCY_MS", 5000)
        
        # 如果提供了工具模块，立即初始化数据源
        if tools_module:
            self._init_sources()
    
    def _init_sources(self):
        """Initialize source priority mappings."""
        if not self.tools_module:
            return
        
        try:
            fail_rate_threshold = float(os.getenv("PRICE_HEALTH_FAIL_RATE", "0.6"))
        except Exception:
            fail_rate_threshold = 0.6
        self.health_fail_rate_threshold = (
            fail_rate_threshold
            if math.isfinite(fail_rate_threshold) and 0.0 <= fail_rate_threshold <= 1.0
            else 0.6
        )
        self.health_min_calls = _positive_env_int("PRICE_HEALTH_MIN_CALLS", 3)
        self.health_skip_seconds = _positive_env_int("PRICE_HEALTH_SKIP_SECONDS", 300)
        
        def _cfg_int(name: str, default: int) -> int:
            try:
                return int(os.getenv(name, default))
            except Exception:
                return default

        def _is_configured(source_name: str) -> bool:
            key_map = {
                'tiingo': 'TIINGO_API_KEY',
                'iex_cloud': 'IEX_CLOUD_API_KEY',
                'twelve_data': 'TWELVE_DATA_API_KEY',
                'alpha_vantage': 'ALPHA_VANTAGE_API_KEY',
                'finnhub': 'FINNHUB_API_KEY',
            }
            key_attr = key_map.get(source_name)
            if not key_attr:
                return True
            val = getattr(self.tools_module, key_attr, "") if self.tools_module else ""
            return bool(val)
        
        
        self.sources['price'] = []
        price_funcs = [
            ('index_price', getattr(self.tools_module, '_fetch_index_price', None), _cfg_int('PRICE_PRIORITY_INDEX', 1), _cfg_int('PRICE_RATE_INDEX', 10), _cfg_int('PRICE_COOLDOWN_INDEX', 0)),
            ('alpha_vantage', getattr(self.tools_module, '_fetch_with_alpha_vantage', None), _cfg_int('PRICE_PRIORITY_ALPHA', 1), _cfg_int('PRICE_RATE_ALPHA', 5), _cfg_int('PRICE_COOLDOWN_ALPHA', 0)),
            ('finnhub', getattr(self.tools_module, '_fetch_with_finnhub', None), _cfg_int('PRICE_PRIORITY_FINNHUB', 2), _cfg_int('PRICE_RATE_FINNHUB', 60), _cfg_int('PRICE_COOLDOWN_FINNHUB', 0)),
            ('yfinance', getattr(self.tools_module, '_fetch_with_yfinance', None), _cfg_int('PRICE_PRIORITY_YFIN', 3), _cfg_int('PRICE_RATE_YFIN', 30), _cfg_int('PRICE_COOLDOWN_YFIN', 0)),
            ('twelve_data', getattr(self.tools_module, '_fetch_with_twelve_data_price', None), _cfg_int('PRICE_PRIORITY_TWELVEDATA', 4), _cfg_int('PRICE_RATE_TWELVEDATA', 30), _cfg_int('PRICE_COOLDOWN_TWELVEDATA', 0)),
            ('yahoo_scrape', getattr(self.tools_module, '_scrape_yahoo_finance', None), _cfg_int('PRICE_PRIORITY_YAHOO', 5), _cfg_int('PRICE_RATE_YAHOO', 10), _cfg_int('PRICE_COOLDOWN_YAHOO', 0)),
            ('search', getattr(self.tools_module, '_search_for_price', None), _cfg_int('PRICE_PRIORITY_SEARCH', 6), _cfg_int('PRICE_RATE_SEARCH', 30), _cfg_int('PRICE_COOLDOWN_SEARCH', 0)),
        ]
        for name, func, priority, rate_limit, cooldown in price_funcs:
            if func:
                if not _is_configured(name):
                    continue
                self.sources['price'].append(DataSource(name, func, priority, rate_limit, cooldown_seconds=cooldown))
    
    def set_tools_module(self, tools_module):
        """Set tools module and reinitialize sources."""
        self.tools_module = tools_module
        self._init_sources()

    def _export_cache_metrics(self, data_type: str, *, hit: bool) -> None:
        """把缓存命中/未命中同步到 Prometheus（调用方须先更新 _stats）。

        finsight_cache_hits_total/misses_total 计数 + finsight_cache_hit_rate
        gauge——alerts.yml 的 LowCacheHitRate 全靠后者，此前没有任何调用方。
        命中率用进程单例的 _stats 累计值算，避免按单次写 0/100 抖动。
        """
        pe = _get_prometheus_module()
        if pe is None:
            return
        try:
            if hit:
                pe.record_cache_hit(data_type)
            else:
                pe.record_cache_miss(data_type)
            hits = self._stats['cache_hits']
            misses = self._stats['cache_misses']
            total = hits + misses
            if total > 0:
                pe.update_cache_hit_rate(data_type, hits / total * 100.0)
        except Exception as exc:
            logger.debug("prometheus cache metric export failed: %s", type(exc).__name__)
    
    def _build_data_context(
        self,
        source: str,
        data: Any,
        as_of: Optional[str],
        ticker: Optional[str] = None,
    ) -> tuple[Optional[str], Optional[str], Optional[str], Dict[str, Any]]:
        resolved_as_of, currency, adjustment = extract_context_fields(data, ticker=ticker)
        if not resolved_as_of:
            resolved_as_of = as_of
        collector = DataContextCollector()
        collector.add(
            source,
            data=data,
            as_of=resolved_as_of,
            currency=currency,
            adjustment=adjustment,
            ticker=ticker,
        )
        return resolved_as_of, currency, adjustment, collector.summarize().to_dict()

    def fetch(
        self, 
        data_type: str, 
        ticker: str, 
        force_refresh: bool = False,
        **kwargs
    ) -> FetchResult:
        """
        Fetch data with intelligent fallback across configured sources.
        
        Args:
            data_type: Data category (price, company_info, news, etc.)
            ticker: Ticker symbol
            force_refresh: Whether to bypass cache and force fresh fetch
            **kwargs: Extra arguments forwarded to source fetch functions
            
        Returns:
            FetchResult object containing data, source, validation, and trace
        """
        self._stats['total_requests'] += 1
        # 时延是区间计时，必须用单调钟：time.time() 随系统时钟跳变——
        # 源调用途中后跳会把 (now-start) 拉成负值，负 duration_ms 写进
        # FetchResult/trace 并进 observe_orch_latency（Histogram _sum
        # 变负、rate() 失真）；前跳则一次请求记成数小时。duration_ms 是
        # 纯进程内/上报指标，无 epoch 语义消费者。本文件所有 start_time/
        # source_start_time 锚点及差值点同此（_fallback_direct_call 等
        # 内部路径共享同一锚点）。
        start_time = time.monotonic()
        now_iso = datetime.now(timezone.utc).isoformat()
        trace_emitter = get_trace_emitter()

        if not force_refresh:
            cache_key = f"{data_type}:{ticker}"
            cached_data = self.cache.get(cache_key)
            if isinstance(cached_data, dict) and cached_data.get("_negative_cache"):
                # 负缓存命中：本意是短期内避免重复打已失败的上游，
                # 不能把错误载荷当成功数据返回（否则下游渲染出 "N/A" 还标记 success）。
                duration = (time.monotonic() - start_time) * 1000
                observe_orch_latency(data_type, duration)
                return FetchResult(
                    success=False,
                    error=str(cached_data.get("error") or "negative cache hit"),
                    source="negative_cache",
                    cached=True,
                    duration_ms=duration,
                    # 负缓存里没有数据，只有一条失败记录；没有可报的数据时间
                    # （as_of=None，风格同 agent_adapter 的降级分支）。下游
                    # execute_plan_stub 会把 as_of 当 evidence.published_date 渲染，
                    # 填请求时刻等于把一次失败标成"此刻的数据"（项目规则 2）。
                    as_of=None,
                    tried_sources=['cache'],
                    trace={'tried_sources': ['cache'], 'duration_ms': duration, 'cached': True, 'negative': True},
                )
            if cached_data is not None:
                self._stats['cache_hits'] += 1
                increment_cache_hit(data_type)
                self._export_cache_metrics(data_type, hit=True)
                trace_emitter.emit_cache_hit(cache_key, source="orchestrator")
                # cache created_at not stored directly; approximate with current time
                cached_as_of = now_iso
                cached_as_of, currency, adjustment, data_context = self._build_data_context(
                    "cache",
                    cached_data,
                    cached_as_of,
                    ticker=ticker,
                )
                duration = (time.monotonic() - start_time) * 1000
                observe_orch_latency(data_type, duration)
                return FetchResult(
                    success=True,
                    data=cached_data,
                    source="cache",
                    cached=True,
                    duration_ms=duration,
                    as_of=cached_as_of,
                    currency=currency,
                    adjustment=adjustment,
                    data_context=data_context,
                    fallback_used=False,
                    tried_sources=['cache'],
                    trace={
                        'tried_sources': ['cache'],
                        'duration_ms': duration,
                        'cached': True,
                    },
                )
        
        sources = self.sources.get(data_type, [])
        if not sources:
            # force_refresh 是绕缓存不是真 miss——health_probe 周期任务若计入，
            # 会持续把命中率拉低造成 LowCacheHitRate 误报。
            if not force_refresh:
                self._stats['cache_misses'] += 1
                self._export_cache_metrics(data_type, hit=False)
            trace_emitter.emit_cache_miss(f"{data_type}:{ticker}", source="orchestrator")
            return self._fallback_direct_call(data_type, ticker, start_time)
        
        def _fail_rate(src: DataSource) -> float:
            if src.total_calls == 0:
                return 0.0
            return 1.0 - (src.total_successes / src.total_calls)
        
        def _latency_penalty(src: DataSource) -> float:
            return 0.0
        
        sorted_sources = []
        for src in sources:
            # Health-aware skip: temporarily skip unstable sources during cooldown window
            fr = _fail_rate(src)
            if (
                src.total_calls >= self.health_min_calls
                and fr >= self.health_fail_rate_threshold
                and src.last_fail_monotonic is not None
                and (time.monotonic() - src.last_fail_monotonic) < self.health_skip_seconds
            ):
                continue
            sorted_sources.append((fr, src.consecutive_failures, src.priority, src))
        
        # 若全部源都被健康策略跳过，则回退为原始候选源
        if not sorted_sources:
            sorted_sources = [( _fail_rate(s), s.consecutive_failures, s.priority, s) for s in sources]
        
        sources = [item[3] for item in sorted(sorted_sources, key=lambda x: (x[0], x[1], x[2]))]
        
        tried_sources = []
        last_error = None

        # Emit cache miss trace before iterating through live sources
        if not force_refresh:
            self._stats['cache_misses'] += 1
            self._export_cache_metrics(data_type, hit=False)
        trace_emitter.emit_cache_miss(f"{data_type}:{ticker}", source="orchestrator")

        for i, source in enumerate(sources):
            if source.cooldown_seconds > 0 and source.last_fail_monotonic is not None:
                elapsed = time.monotonic() - source.last_fail_monotonic
                if elapsed < source.cooldown_seconds:
                    continue

            breaker = self.circuit_breaker
            call = breaker.acquire_call(source.name) if breaker else None
            if breaker and call is None:
                tried_sources.append(f"{source.name}(circuit_open)")
                continue

            source_start_time = time.monotonic()
            try:
                tried_sources.append(source.name)
                self._stats['sources'].setdefault(source.name, {'calls': 0, 'success': 0, 'fail': 0})
                self._stats['sources'][source.name]['calls'] += 1
                trace_emitter.emit_data_source_query(
                    source.name, data_type, ticker=ticker,
                    success=True, fallback=(i > 0), tried_sources=list(tried_sources)
                )

                result = self._try_source(source, ticker, **kwargs)
                source_duration_ms = int((time.monotonic() - source_start_time) * 1000)

                if result is None:
                    source.consecutive_failures += 1
                    source.last_fail = datetime.now()
                    source.last_fail_monotonic = time.monotonic()
                    # 空结果即"未找到"：须写入 last_error，否则全部源空响应时
                    # last_error=None → _should_negative_cache 恒 False，
                    # 负缓存机制对最常见的失效路径（无效代码）完全失效，
                    # 每个请求都重打全部上游；错误消息也会落成 "failed: None"。
                    # "no data" 命中 _should_negative_cache 的词表。
                    last_error = "no data"
                    self._stats['total_failures'] += 1
                    self._stats['sources'][source.name]['fail'] += 1
                    if call is not None:
                        call.finish(False)
                    increment_failure(data_type, source.name)
                    trace_emitter.emit_data_source_query(
                        source.name, data_type, ticker=ticker,
                        success=False, duration_ms=source_duration_ms,
                        error="empty_result", fallback=(i > 0), tried_sources=list(tried_sources)
                    )
                    continue

                # 3. 验证数据
                validation = self.validator.validate(data_type, result)
                
                if validation.is_valid:
                    # 4. 写入缓存
                    cache_key = f"{data_type}:{ticker}"
                    self.cache.set(cache_key, result, data_type=data_type)
                    trace_emitter.emit_cache_set(cache_key)

                    # 更新统计
                    source.last_success = datetime.now()
                    source.consecutive_failures = 0
                    source.total_successes += 1
                    self._stats['sources'][source.name]['success'] += 1
                    if call is not None:
                        call.finish(True)

                    if i > 0:
                        self._stats['fallback_used'] += 1
                        increment_fallback(data_type)

                    resolved_as_of, currency, adjustment, data_context = self._build_data_context(
                        source.name,
                        result,
                        now_iso,
                        ticker=ticker,
                    )
                    duration = (time.monotonic() - start_time) * 1000

                    trace_emitter.emit_data_source_query(
                        source.name, data_type, ticker=ticker,
                        success=True, duration_ms=source_duration_ms,
                        fallback=(i > 0), tried_sources=list(tried_sources)
                    )

                    observe_orch_latency(data_type, duration)
                    return FetchResult(
                        success=True,
                        data=result,
                        source=source.name,
                        cached=False,
                        validation=validation,
                        duration_ms=duration,
                        as_of=resolved_as_of,
                        currency=currency,
                        adjustment=adjustment,
                        data_context=data_context,
                        fallback_used=(i > 0),
                        tried_sources=list(tried_sources),
                        trace={
                            'tried_sources': list(tried_sources),
                            'duration_ms': duration,
                            'validation': validation.to_dict() if validation else None,
                        },
                    )
                else:
                    logger.info(
                        "[Orchestrator] data validation failed: issue_count=%d",
                        len(validation.issues),
                    )
                    last_error = f"Validation failed: {validation.issues}"
                    source.consecutive_failures += 1
                    source.last_fail = datetime.now()
                    source.last_fail_monotonic = time.monotonic()
                    self._stats['total_failures'] += 1
                    self._stats['sources'][source.name]['fail'] += 1
                    if call is not None:
                        call.finish(False)
                    increment_failure(data_type, source.name)
                    trace_emitter.emit_data_source_query(
                        source.name, data_type, ticker=ticker,
                        success=False, duration_ms=source_duration_ms,
                        error=f"验证失败: {validation.issues}", fallback=(i > 0), tried_sources=list(tried_sources)
                    )

            except Exception as e:
                source_duration_ms = int((time.monotonic() - source_start_time) * 1000)
                source.consecutive_failures += 1
                source.last_fail = datetime.now()
                source.last_fail_monotonic = time.monotonic()
                last_error = type(e).__name__
                self._stats['total_failures'] += 1
                self._stats['sources'][source.name]['fail'] += 1
                if call is not None:
                    call.finish(False)
                increment_failure(data_type, source.name)
                trace_emitter.emit_data_source_query(
                    source.name, data_type, ticker=ticker,
                    success=False, duration_ms=source_duration_ms,
                    error=type(e).__name__, fallback=(i > 0), tried_sources=list(tried_sources)
                )
                logger.info("[Orchestrator] source failed: %s", type(e).__name__)
                continue
            finally:
                if call is not None:
                    call.finish()
            
            time.sleep(0.3)
        duration = (time.monotonic() - start_time) * 1000
        observe_orch_latency(data_type, duration)
        
        cache_key = f"{data_type}:{ticker}"
        if self._should_negative_cache(last_error):
            negative_ttl = safe_int(os.getenv("CACHE_NEGATIVE_TTL"), 60)
            self.cache.set_negative(
                cache_key,
                reason=f"{data_type} not found: {last_error}",
                ttl=negative_ttl,
            )

        return FetchResult(
            success=False,
            error=f"All data sources failed: {last_error}",
            source=f"tried: {', '.join(tried_sources)}",
            duration_ms=duration,
            # 所有源都失败 = 一条数据都没取到，没有数据时间可报。旧的 now_iso 是
            # 请求时刻，会让 execute_plan_stub 把它当 evidence.published_date
            # 渲染进证据池（项目规则 2、finsight-silent-success-forbidden）。
            as_of=None,
            currency=None,
            adjustment=None,
            data_context=None,
            fallback_used=(len(tried_sources) > 1),
            tried_sources=list(tried_sources),
            trace={
                'tried_sources': list(tried_sources),
                'duration_ms': duration,
                'error': last_error,
            },
        )

    def _should_negative_cache(self, error: Optional[str]) -> bool:
        if not error:
            return False
        lower = error.lower()
        tokens = [
            "not found",
            "invalid",
            "unknown",
            "no data",
            "no results",
            "symbol",
            "404",
        ]
        return any(token in lower for token in tokens)

    def _try_source(self, source: DataSource, ticker: str, **kwargs) -> Optional[Any]:
        """Try fetching from a single source."""
        source.total_calls += 1
        
        try:
            result = source.fetch_func(ticker, **kwargs) if kwargs else source.fetch_func(ticker)
            
            # Check whether the returned payload is valid.
            if result is None:
                return None
            
            if isinstance(result, str):
                if "Error" in result or "error" in result.lower():
                    if "rate limit" in result.lower() or "too many requests" in result.lower():
                        logger.info("[Orchestrator] source rate limited")
                    return None
            
            return result
            
        except Exception as e:
            raise e
    
    def _fallback_direct_call(
        self,
        data_type: str,
        ticker: str,
        start_time: float
    ) -> FetchResult:
        """
        Direct tool fallback when no data sources are configured.
        """
        # 不是"数据时间"：没有配置任何数据源时下面拿不到任何真实
        # as_of，_build_data_context 会用它兜底。命名保留旧名是为减少本刀
        # diff，语义已改为"无数据时的空值"。
        fallback_as_of = None
        if not self.tools_module:
            duration = (time.monotonic() - start_time) * 1000
            observe_orch_latency(data_type, duration)
            return FetchResult(
                success=False,
                error="tools_module_not_loaded",
                duration_ms=duration,
                as_of=fallback_as_of,
                currency=None,
                adjustment=None,
                data_context=None,
                fallback_used=False,
                tried_sources=[],
                trace={'error': 'tools_module_not_loaded'},
            )

        func_map = {
            'price': 'get_stock_price',
            'company_info': 'get_company_info',
            'news': 'get_company_news',
            'sentiment': 'get_market_sentiment',
            'news_sentiment': 'get_news_sentiment',
            'economic_events': 'get_economic_events',
        }

        func_name = func_map.get(data_type)
        if not func_name:
            duration = (time.monotonic() - start_time) * 1000
            observe_orch_latency(data_type, duration)
            return FetchResult(
                success=False,
                error=f"unknown_data_type:{data_type}",
                duration_ms=duration,
                as_of=fallback_as_of,
                currency=None,
                adjustment=None,
                data_context=None,
                fallback_used=False,
                tried_sources=[],
                trace={'error': 'unknown_data_type', 'data_type': data_type},
            )

        func = getattr(self.tools_module, func_name, None)
        if not func:
            duration = (time.monotonic() - start_time) * 1000
            observe_orch_latency(data_type, duration)
            return FetchResult(
                success=False,
                error=f"tool_function_not_found:{func_name}",
                duration_ms=duration,
                as_of=fallback_as_of,
                currency=None,
                adjustment=None,
                data_context=None,
                fallback_used=False,
                tried_sources=[],
                trace={'error': 'func_not_found', 'func_name': func_name},
            )

        try:
            if data_type in ['sentiment', 'economic_events']:
                result = func()
            else:
                result = func(ticker)

            validation = self.validator.validate(data_type, result)

            if validation.is_valid:
                cache_key = f"{data_type}:{ticker}"
                self.cache.set(cache_key, result, data_type=data_type)

            resolved_as_of, currency, adjustment, data_context = self._build_data_context(
                f"direct:{func_name}",
                result,
                fallback_as_of,
                ticker=ticker,
            )
            duration = (time.monotonic() - start_time) * 1000
            observe_orch_latency(data_type, duration)
            return FetchResult(
                success=validation.is_valid,
                data=result,
                source=f"direct:{func_name}",
                cached=False,
                validation=validation,
                duration_ms=duration,
                as_of=resolved_as_of,
                currency=currency,
                adjustment=adjustment,
                data_context=data_context,
                fallback_used=False,
                tried_sources=[f"direct:{func_name}"],
                trace={
                    'tried_sources': [f"direct:{func_name}"],
                    'duration_ms': duration,
                    'validation': validation.to_dict() if validation else None,
                },
            )

        except Exception as e:
            duration = (time.monotonic() - start_time) * 1000
            observe_orch_latency(data_type, duration)
            return FetchResult(
                success=False,
                error="direct_tool_error",
                source=f"direct:{func_name}",
                duration_ms=duration,
                as_of=fallback_as_of,
                currency=None,
                adjustment=None,
                data_context=None,
                fallback_used=False,
                tried_sources=[f"direct:{func_name}"],
                trace={'error': 'direct_tool_error', 'tried_sources': [f"direct:{func_name}"]},
            )

    def get_stats(self) -> Dict[str, Any]:
        """获取统计信息"""
        cache_stats = self.cache.get_stats()
        now_mono = time.monotonic()
        
        source_stats = {}
        for data_type, sources in self.sources.items():
            entries = []
            for s in sources:
                cb_state = self.circuit_breaker.get_state(s.name) if self.circuit_breaker else {}
                skip_reason = None

                if cb_state.get("state") == "OPEN":
                    cooldown = safe_int(cb_state.get("cooldown_remaining"), 0)
                    skip_reason = f"circuit_open:{cooldown}s"
                elif cb_state.get("state") == "HALF_OPEN":
                    skip_reason = "circuit_half_open"
                elif s.total_calls >= self.health_min_calls and s.last_fail_monotonic is not None:
                    fail_rate = 1.0 - (s.total_successes / s.total_calls) if s.total_calls > 0 else 0.0
                    if fail_rate >= self.health_fail_rate_threshold:
                        elapsed = now_mono - s.last_fail_monotonic
                        if elapsed < self.health_skip_seconds:
                            skip_reason = f"high_fail_rate:{fail_rate:.2f};cooldown:{int(self.health_skip_seconds - elapsed)}s"

                entries.append({
                    'name': s.name,
                    'priority': s.priority,
                    'total_calls': s.total_calls,
                    'total_successes': s.total_successes,
                    'consecutive_failures': s.consecutive_failures,
                    'success_rate': f"{s.total_successes / s.total_calls:.1%}" if s.total_calls > 0 else "N/A",
                    'fail_rate': 1.0 - (s.total_successes / s.total_calls) if s.total_calls > 0 else 0.0,
                    'cooldown_remaining': max(0, s.cooldown_seconds - ((now_mono - s.last_fail_monotonic) if s.last_fail_monotonic is not None else 0)),
                    'last_fail': s.last_fail.isoformat() if s.last_fail else None,
                    'last_success': s.last_success.isoformat() if s.last_success else None,
                    'skip_reason': skip_reason,
                    'health_score': max(0.0, 1.0 - (1.0 - (s.total_successes / s.total_calls) if s.total_calls > 0 else 0.0)),
                    'circuit_state': cb_state.get("state"),
                    'circuit_cooldown': cb_state.get("cooldown_remaining"),
                    'circuit_can_call': cb_state.get("can_call"),
                })

            source_stats[data_type] = entries
        
        return {
            'orchestrator': self._stats,
            'cache': cache_stats,
            'sources': source_stats,
        }
    
    def reset_stats(self):
        """重置统计"""
        self._stats = {
            'total_requests': 0,
            'cache_hits': 0,
            # 'cache_misses' 必须与 __init__ 同构：fetch 的 cache-miss 路径在
            # per-source try 块之外做 += 1，缺键时 reset 后首个未命中请求
            # KeyError 炸穿整个 fetch（hit 路径只在 _export_cache_metrics
            # 的 try 内丢指标，miss 路径无保护）。
            'cache_misses': 0,
            'fallback_used': 0,
            'total_failures': 0,
            'sources': {},
        }
        for sources in self.sources.values():
            for source in sources:
                source.total_calls = 0
                source.total_successes = 0
                source.consecutive_failures = 0
