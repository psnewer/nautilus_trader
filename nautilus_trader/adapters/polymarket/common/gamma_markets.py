# -------------------------------------------------------------------------------------------------
#  Copyright (C) 2015-2026 Nautech Systems Pty Ltd. All rights reserved.
#  https://nautechsystems.io
#
#  Licensed under the GNU Lesser General Public License Version 3.0 (the "License");
#  You may not use this file except in compliance with the License.
#  You may obtain a copy of the License at https://www.gnu.org/licenses/lgpl-3.0.en.html
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
# -------------------------------------------------------------------------------------------------
"""
Thin Gamma Markets API client utilities for Polymarket.

Provides functions to fetch markets using server-side filters, returning
raw market dictionaries ready for further client-side filtering.

References
----------
- Gamma Get Markets docs: https://docs.polymarket.com/developers/gamma-markets-api/get-markets

"""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator
from math import ceil
from typing import Any

import msgspec

from nautilus_trader.core.nautilus_pyo3 import HttpClient
from nautilus_trader.core.nautilus_pyo3 import HttpResponse


DEFAULT_GAMMA_BASE_URL = os.getenv("GAMMA_API_URL", "https://gamma-api.polymarket.com")
DEFAULT_EVENTS_KEYSET_PAGE_LIMIT = 20


def sports_routing_id(event: dict[str, Any]) -> int | None:
    """以相同规则解析 Gamma 赛事和 PMS 比分帧的内部路由键。"""
    game_id = event.get("gameId")
    if game_id is not None:
        return int(game_id)
    if not str(event.get("slug") or "").startswith("itf-"):
        return None
    event_id = str(event.get("id") or "")
    if not event_id.isascii() or not event_id.isdecimal():
        return None
    numeric_id = int(event_id)
    # 为 ITF 赛事 ID 保留独立的正整数范围，并保持 JSON 整数可精确表示。
    namespace = 1 << 52
    if 0 < numeric_id < namespace:
        return namespace + numeric_id
    return None


def _normalize_base_url(base_url: str | None) -> str:
    url = base_url or DEFAULT_GAMMA_BASE_URL
    return url.removesuffix("/")


def build_markets_query(filters: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    Build query params for Gamma Get Markets from a generic filter dict.

    Supported keys (passed through if present):
    - active, archived, closed, limit, offset, order, ascending, id, slug,
      clob_token_ids, condition_ids,
      liquidity_num_min, liquidity_num_max,
      volume_num_min, volume_num_max,
      start_date_min, start_date_max,
      end_date_min, end_date_max,
      tag_id, related_tags

    Special handling:
    - is_active=True implies active=true, archived=false, closed=false
    - next_cursor: will be added separately by the fetch function

    """
    params: dict[str, Any] = {}

    if not filters:
        return params

    if filters.get("is_active") is True:
        params["active"] = "true"
        params["archived"] = "false"
        params["closed"] = "false"

    passthrough_keys = (
        "active",
        "archived",
        "closed",
        "limit",
        "offset",
        "order",
        "ascending",
        "id",
        "slug",
        "clob_token_ids",
        "condition_ids",
        "liquidity_num_min",
        "liquidity_num_max",
        "volume_num_min",
        "volume_num_max",
        "start_date_min",
        "start_date_max",
        "end_date_min",
        "end_date_max",
        "tag_id",
        "related_tags",
    )

    for key in passthrough_keys:
        if key in filters and filters[key] is not None:
            params[key] = filters[key]

    return params


async def fetch_gamma_json(
    http_client: HttpClient,
    url: str,
    params: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> Any:
    """
    Single Gamma GET returning decoded JSON.

    Discovery(arb_provider / sports)与 CLOB 主链共用同一 NT ``HttpClient``
    (proxy/timeout 由构造方注入);非 2xx 抛 ``RuntimeError``,fail-soft 由调用方决定。

    """
    effective_params = {k: str(v) for k, v in (params or {}).items()}
    resp: HttpResponse = await http_client.get(
        url,
        params=effective_params,
        timeout_secs=max(1, ceil(timeout)),
    )
    if resp.status >= 400:
        body = resp.body.decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Gamma request failed: {resp.status} for url {url} with params {params} and body {body}",
        )
    return msgspec.json.decode(resp.body)


async def fetch_gamma_events_keyset(
    http_client: HttpClient,
    filters: dict[str, Any],
    *,
    base_url: str | None = None,
    page_limit: int = DEFAULT_EVENTS_KEYSET_PAGE_LIMIT,
    timeout: float = 30.0,
) -> list[dict[str, Any]]:
    """
    通过 Gamma events keyset 接口完整读取一组 events。

    每页先完整解码后才加入结果；任意页失败直接抛错，由 Provider 保留 last-good，
    不向下游暴露半截 discovery 快照。
    """
    if page_limit <= 0:
        raise ValueError("page_limit must be positive")

    endpoint = f"{_normalize_base_url(base_url)}/events/keyset"
    base_params = {
        key: value
        for key, value in filters.items()
        if key not in {"limit", "offset", "after_cursor"}
    }
    base_params["limit"] = page_limit

    events: list[dict[str, Any]] = []
    after_cursor: str | None = None
    seen_cursors: set[str] = set()

    while True:
        params = dict(base_params)
        if after_cursor is not None:
            params["after_cursor"] = after_cursor
        payload = await fetch_gamma_json(
            http_client,
            endpoint,
            params,
            timeout=timeout,
        )
        if not isinstance(payload, dict):
            raise RuntimeError("Gamma events keyset returned a non-object response")

        page = payload.get("events")
        if not isinstance(page, list):
            raise RuntimeError("Gamma events keyset response missing events list")
        if not all(isinstance(event, dict) for event in page):
            raise RuntimeError("Gamma events keyset response contains a non-object event")
        events.extend(page)

        cursor = payload.get("next_cursor")
        if cursor in (None, ""):
            return events
        if not isinstance(cursor, str):
            raise RuntimeError("Gamma events keyset returned an invalid next_cursor")
        if cursor in seen_cursors:
            raise RuntimeError("Gamma events keyset repeated next_cursor")
        seen_cursors.add(cursor)
        after_cursor = cursor


async def _request_markets_page(
    http_client: HttpClient,
    base_url: str,
    params: dict[str, Any],
    offset: int,
    limit: int,
    timeout: float,
) -> list[dict[str, Any]]:
    """
    Fetch a single page of markets using limit/offset pagination.

    Returns a list of market dicts.

    """
    base_endpoint = f"{base_url}/markets"
    effective_params = dict(params)
    effective_params["limit"] = limit
    effective_params["offset"] = offset

    resp: HttpResponse = await http_client.get(
        base_endpoint,
        params=effective_params,
        timeout_secs=max(1, ceil(timeout)),
    )

    if resp.status != 200:
        body = resp.body.decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Gamma Get Markets failed: {resp.status} for url {base_endpoint} with params {effective_params} and body {body}",
        )

    data = msgspec.json.decode(resp.body)
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and "data" in data:
        return data.get("data", []) or []

    raise RuntimeError("Unrecognized response schema from Gamma Get Markets")


async def iter_markets(
    http_client: HttpClient,
    filters: dict[str, Any] | None = None,
    base_url: str | None = None,
    timeout: float = 10.0,
) -> AsyncGenerator[dict[str, Any]]:
    """
    Iterate markets that pass server-side filters, yielding raw market dicts.
    """
    base = _normalize_base_url(base_url)
    params = build_markets_query(filters)
    limit = int(filters.get("limit", 500)) if filters else 500
    offset = int(filters.get("offset", 0)) if filters else 0

    while True:
        markets = await _request_markets_page(
            http_client=http_client,
            base_url=base,
            params=params,
            offset=offset,
            limit=limit,
            timeout=timeout,
        )

        if not markets:
            break
        for market in markets:
            yield market
        if len(markets) < limit:
            break
        offset += limit


def normalize_gamma_market_to_clob_format(gamma_market: dict[str, Any]) -> dict[str, Any]:
    """
    Normalize Gamma API market format to CLOB API format.

    Gamma API uses camelCase field names, while the CLOB API and parsing code
    expects snake_case field names.

    Parameters
    ----------
    gamma_market : dict[str, Any]
        Market data from Gamma API in camelCase format.

    Returns
    -------
    dict[str, Any]
        Market data normalized to CLOB API format with snake_case fields.

    """
    rewards = gamma_market.get("clobRewards", [])
    rewards_dict = None

    if rewards and len(rewards) > 0:
        reward = rewards[0]
        rewards_dict = {
            "rates": reward.get("rewardsDailyRate"),
            "min_size": gamma_market.get("rewardsMinSize"),
            "max_spread": gamma_market.get("rewardsMaxSpread"),
        }

    tokens = []
    # 兼容尚无版本字段的旧 Gamma 数据。当同时出现新字段时要求显式版本。
    version = gamma_market.get("version", None if "positionIds" in gamma_market else "v1")
    if version not in ("v1", "v2"):
        raise ValueError(f"不支持的 Polymarket 市场版本: {version!r}")
    asset_field = "positionIds" if version == "v2" else "clobTokenIds"
    clob_token_ids = gamma_market.get(asset_field, [])
    outcomes = gamma_market.get("outcomes", [])
    outcome_prices = gamma_market.get("outcomePrices", [])

    if isinstance(clob_token_ids, str):
        clob_token_ids = msgspec.json.decode(clob_token_ids)
    if isinstance(outcomes, str):
        outcomes = msgspec.json.decode(outcomes)
    if isinstance(outcome_prices, str):
        outcome_prices = msgspec.json.decode(outcome_prices)

    if version == "v2" and (
        not isinstance(clob_token_ids, list)
        or not isinstance(outcomes, list)
        or not outcomes
        or len(clob_token_ids) != len(outcomes)
        or any(
            not isinstance(value, str) or not value.isascii() or not value.isdecimal()
            for value in clob_token_ids
        )
    ):
        raise ValueError(f"Polymarket V2 positionIds 无效: {gamma_market.get('conditionId')}")

    for i, (token_id, outcome) in enumerate(zip(clob_token_ids, outcomes, strict=False)):
        token_entry = {
            "token_id": token_id,
            "outcome": outcome,
            "price": float(outcome_prices[i]) if i < len(outcome_prices) else 0.5,
            "winner": False,
        }
        tokens.append(token_entry)

    normalized = {
        # Core identifiers
        "condition_id": gamma_market.get("conditionId"),
        "version": version,
        "question_id": gamma_market.get("questionID"),
        "question": gamma_market.get("question"),
        "description": gamma_market.get("description"),
        "market_slug": gamma_market.get("slug"),
        # Order book and trading settings
        "enable_order_book": gamma_market.get("enableOrderBook", True),
        "minimum_tick_size": gamma_market.get("orderPriceMinTickSize", 0.001),
        "minimum_order_size": gamma_market.get("orderMinSize", 5),
        "accepting_orders": gamma_market.get("acceptingOrders", True),
        "accepting_order_timestamp": gamma_market.get("acceptingOrdersTimestamp"),
        "seconds_delay": gamma_market.get("secondsDelay", 0),
        # Market status flags
        "active": gamma_market.get("active", False),
        "closed": gamma_market.get("closed", False),
        "archived": gamma_market.get("archived", False),
        # Dates
        "end_date_iso": gamma_market.get("endDateIso"),
        "game_start_time": gamma_market.get("startDateIso"),
        # Fee structure
        "maker_base_fee": 0,
        "taker_base_fee": 0,
        "fpmm": gamma_market.get("marketMakerAddress", ""),
        # Negative risk settings
        "neg_risk": gamma_market.get("negRisk", False),
        "neg_risk_market_id": gamma_market.get("negRiskMarketID"),
        "neg_risk_request_id": gamma_market.get("negRiskRequestID"),
        # Media
        "icon": gamma_market.get("icon"),
        "image": gamma_market.get("image"),
        # Rewards and notifications
        "rewards": rewards_dict,
        "notifications_enabled": True,
        # Tokens array (CLOB API format)
        "tokens": tokens,
        # Preserve original data for reference
        "_gamma_original": gamma_market,
    }
    return normalized


async def list_markets(
    http_client: HttpClient,
    filters: dict[str, Any] | None = None,
    base_url: str | None = None,
    timeout: float = 10.0,
    max_results: int | None = None,
) -> list[dict[str, Any]]:
    """
    Collect markets into a list.

    Use `max_results` to cap total items fetched.

    """
    results: list[dict[str, Any]] = []

    async for market in iter_markets(
        http_client=http_client,
        filters=filters,
        base_url=base_url,
        timeout=timeout,
    ):
        results.append(market)
        if max_results is not None and len(results) >= max_results:
            break
    return results


# Maximum number of condition_ids Gamma accepts per request
_GAMMA_CONDITION_IDS_BATCH_SIZE = 100


async def fetch_fee_schedules(
    http_client: HttpClient,
    condition_ids: list[str],
    base_url: str | None = None,
    timeout: float = 10.0,
) -> dict[str, dict[str, Any]]:
    """
    Fetch `feeSchedule` from Gamma for each condition ID in batches.

    The CLOB `/markets` endpoint omits `feeSchedule`, which holds the effective
    fee rate. This helper hits Gamma `/markets?condition_ids=...` to recover it,
    so callers on the CLOB path can still populate an accurate taker fee.

    Parameters
    ----------
    http_client : HttpClient
        The HTTP client to use.
    condition_ids : list[str]
        Condition IDs to look up. Deduped internally.
    base_url : str, optional
        Base Gamma URL override.
    timeout : float, default 10.0
        Per-request timeout in seconds.

    Returns
    -------
    dict[str, dict[str, Any]]
        A mapping of `condition_id` to `feeSchedule` dict. Markets without a
        schedule or missing from Gamma are omitted.

    References
    ----------
    https://docs.polymarket.com/trading/fees

    """
    unique_ids = list(dict.fromkeys(cid for cid in condition_ids if cid))
    if not unique_ids:
        return {}

    results: dict[str, dict[str, Any]] = {}

    for start in range(0, len(unique_ids), _GAMMA_CONDITION_IDS_BATCH_SIZE):
        batch = unique_ids[start : start + _GAMMA_CONDITION_IDS_BATCH_SIZE]
        markets = await list_markets(
            http_client=http_client,
            filters={"condition_ids": batch},
            base_url=base_url,
            timeout=timeout,
        )

        for market in markets:
            condition_id = market.get("conditionId")
            fee_schedule = market.get("feeSchedule")
            if condition_id and isinstance(fee_schedule, dict):
                results[condition_id] = fee_schedule

    return results
