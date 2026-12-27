"""Local read-only tool adapter sharing the exact H3 contract with HTTP routes.

Tools never accept `owner`, `account`, SQL, paths, or URLs; owner identity is
always injected from the active context (`require_active_owner()`).
"""
from __future__ import annotations

from typing import Any, Callable

from ..research_profiles import require_active_owner
from .lookthrough import query_lookthrough
from .queries import (
    query_attribution,
    query_behavior,
    query_coverage,
    query_performance,
    query_review,
)
from .scenario_vol import compute_volatility_context
from .schemas import (
    AnalyticsQueryParams,
    AttributionQueryParams,
    LookthroughQueryParams,
    PerformanceQueryParams,
    ReviewQueryParams,
    VolatilityQueryParams,
)


def get_coverage(arguments: dict[str, Any]) -> dict[str, Any]:
    """Local tool `get_coverage`: validate strict params and return serialized contract."""
    owner = require_active_owner()
    params = AnalyticsQueryParams.model_validate(arguments)
    return query_coverage(owner, params).model_dump(by_alias=True)


def get_attribution(arguments: dict[str, Any]) -> dict[str, Any]:
    """Local tool `get_attribution`: validate strict params and return serialized contract."""
    owner = require_active_owner()
    params = AttributionQueryParams.model_validate(arguments)
    return query_attribution(owner, params).model_dump(by_alias=True)


def get_performance(arguments: dict[str, Any]) -> dict[str, Any]:
    """Local tool `get_performance`: validate strict params and return serialized contract."""
    owner = require_active_owner()
    params = PerformanceQueryParams.model_validate(arguments)
    return query_performance(owner, params).model_dump(by_alias=True)


def get_review(arguments: dict[str, Any]) -> dict[str, Any]:
    """Local tool `get_review`: validate strict multi-day review params and return summary projection."""
    owner = require_active_owner()
    params = ReviewQueryParams.model_validate(arguments)
    return query_review(owner, params).model_dump(by_alias=True)


def get_behavior(arguments: dict[str, Any]) -> dict[str, Any]:
    """Local tool `get_behavior`: validate strict params and return aggregated FIFO behavior summary."""
    owner = require_active_owner()
    params = AnalyticsQueryParams.model_validate(arguments)
    return query_behavior(owner, params).model_dump(by_alias=True)


def get_lookthrough(arguments: dict[str, Any]) -> dict[str, Any]:
    """Local tool `get_lookthrough`: validate strict params and return point-in-time look-through projection."""
    owner = require_active_owner()
    params = LookthroughQueryParams.model_validate(arguments)
    return query_lookthrough(
        owner,
        currency=params.currency,
        as_of=params.as_of,
        max_depth=params.max_depth,
    ).model_dump(by_alias=True)


def get_volatility(arguments: dict[str, Any]) -> dict[str, Any]:
    """Local tool `get_volatility`: validate strict params and return 250-day factual volatility context."""
    owner = require_active_owner()
    params = VolatilityQueryParams.model_validate(arguments)
    return compute_volatility_context(
        owner,
        currency=params.currency,
        as_of=params.as_of,
        window_days=params.window_days,
    ).model_dump(by_alias=True)


LOCAL_ANALYTICS_TOOLS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    'get_coverage': get_coverage,
    'get_attribution': get_attribution,
    'get_performance': get_performance,
    'get_review': get_review,
    'get_behavior': get_behavior,
    'get_lookthrough': get_lookthrough,
    'get_volatility': get_volatility,
}


def invoke_local_tool(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Dispatch an allowed read-only local analytics tool by name."""
    handler = LOCAL_ANALYTICS_TOOLS.get(tool_name)
    if handler is None:
        raise ValueError(f'不允许或未注册的只读分析工具：{tool_name}')
    return handler(arguments)
