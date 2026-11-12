# -*- coding: utf-8 -*-
"""Epic 全网免费 DLC / 隐形限免发现与自动注入服务。

监控 GamerPower 等全球限免 API，并支持本地自定义待领清单 (custom_urls.txt)，
将非周免的 0 元限免游戏、限免 DLC/附加包自动注入待领队列，复用结账流程完成自动认领。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import List, Set
from urllib.parse import urlparse

from loguru import logger
from models import PromotionGame

_TRUTHY = {"1", "true", "yes", "on"}

# 默认监控配置
GAMERPOWER_API = "https://www.gamerpower.com/api/giveaways?platform=epic-games-store"
DEFAULT_SOCKS_PROXY = "socks5://172.17.0.1:7891"


def is_external_giveaway_enabled() -> bool:
    """是否启用外部全网限免监控 (默认启用)。"""
    raw = (os.getenv("ENABLE_EXTERNAL_GIVEAWAYS", "true") or "").strip().lower()
    return raw in _TRUTHY


def _get_proxy_url() -> str:
    """获取可用的网络代理。优先使用 SOCKS5 代理。"""
    proxy = os.getenv("EXTERNAL_MONITOR_PROXY") or os.getenv("SOCKS_PROXY") or DEFAULT_SOCKS_PROXY
    return proxy.strip()


def _fetch_gamerpower_items() -> list[dict]:
    """从 GamerPower 获取 Epic 平台当前全部活跃 Giveaway。"""
    proxy = _get_proxy_url()
    cmd = ["curl", "-s", "--max-time", "15"]
    if proxy:
        socks_host = proxy.replace("socks5h://", "").replace("socks5://", "")
        cmd.extend(["--socks5", socks_host])
    cmd.append(GAMERPOWER_API)

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        items = json.loads(res.stdout)
        if isinstance(items, list):
            return items
    except Exception as err:
        logger.warning(f"Failed to fetch GamerPower Epic giveaways: {err!r}")
        # 尝试不带代理重试一次
        if proxy:
            try:
                direct_cmd = ["curl", "-s", "--max-time", "10", GAMERPOWER_API]
                res = subprocess.run(direct_cmd, capture_output=True, text=True, check=True)
                items = json.loads(res.stdout)
                if isinstance(items, list):
                    return items
            except Exception:
                pass
    return []


def _resolve_target_url(open_url: str, proxy: str) -> str:
    """解析跳转链接，获取 Epic 商店落地页 URL。"""
    if not open_url:
        return ""
    cmd = ["curl", "-sIL", "--max-time", "8"]
    if proxy:
        socks_host = proxy.replace("socks5h://", "").replace("socks5://", "")
        cmd.extend(["--socks5", socks_host])
    cmd.append(open_url)

    try:
        out = subprocess.run(cmd, capture_output=True, text=True).stdout
        locations = re.findall(r"(?i)^location:\s*([^\r\n]+)", out, re.MULTILINE)
        if locations:
            return locations[-1].strip()
    except Exception:
        pass
    return open_url


def _normalize_epic_url(url: str, product_url_prefix: str) -> str:
    """规范化 Epic 商店链接，确保带有统一语言前缀 (en-US)。"""
    parsed = urlparse(url)
    path = parsed.path
    # 去除多余语言前缀重新拼装
    match = re.search(r"/(p|bundles)/([^/?#]+)", path)
    if match:
        kind, slug = match.group(1), match.group(2)
        base = product_url_prefix.rstrip("/")
        if kind == "bundles":
            base = base.replace("/p", "/bundles")
        return f"{base}/{slug}"
    return url


def _load_custom_urls() -> list[str]:
    """读取本地自定义待领清单 (volumes/custom_urls.txt)。"""
    custom_urls = []
    candidate_paths = [
        Path("/app/app/volumes/custom_urls.txt"),
        Path(__file__).resolve().parent.parent.joinpath("volumes", "custom_urls.txt"),
    ]
    for p in candidate_paths:
        if p.exists() and p.is_file():
            try:
                for line in p.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#") and "epicgames.com" in line:
                        custom_urls.append(line)
            except Exception as err:
                logger.warning(f"Error reading custom_urls.txt from {p}: {err!r}")
            break
    return custom_urls


async def append_external_giveaways(
    promotions: List[PromotionGame],
    product_url_prefix: str = "https://store.epicgames.com/en-US/p",
    exclude_offer_ids: Set[str] | None = None,
) -> List[PromotionGame]:
    """将全网抓取到的 Epic 限免 DLC / 隐形限免及自定义 URL 追加到待领队列。"""
    if not is_external_giveaway_enabled():
        return promotions

    logger.debug("Checking for external giveaways and custom freebies...")
    proxy = _get_proxy_url()
    existing_urls = {p.url.rstrip("/").lower() for p in promotions}
    extras: List[PromotionGame] = []

    # 1. 抓取 GamerPower 活跃项目
    gp_items = _fetch_gamerpower_items()
    for item in gp_items:
        if str(item.get("status", "")).lower() != "active":
            continue

        raw_url = item.get("open_giveaway_url") or ""
        target_url = _resolve_target_url(raw_url, proxy)
        if not ("store.epicgames.com" in target_url or "/p/" in target_url or "/bundles/" in target_url):
            # 排除需要第三方领 Key 的外部非直购活动
            continue

        norm_url = _normalize_epic_url(target_url, product_url_prefix)
        if norm_url.lower() in existing_urls:
            continue

        title = item.get("title") or "Epic External Giveaway"
        itype = (item.get("type") or "Game").upper()
        worth = item.get("worth") or "Free"
        item_id = str(item.get("id") or "gp")

        slug_match = re.search(r"/(?:p|bundles)/([^/?#]+)", norm_url)
        slug = slug_match.group(1) if slug_match else f"gp_{item_id}"

        promo = PromotionGame(
            title=f"{title} ({worth})",
            id=f"gp_{slug}",
            namespace=f"gp_{slug}",
            description=f"GamerPower Giveaway ({itype}) - {worth}",
            offerType="ADD_ON" if "DLC" in itype else "BASE_GAME",
            url=norm_url,
        )
        existing_urls.add(norm_url.lower())
        extras.append(promo)

    # 2. 读取 custom_urls.txt
    for custom_url in _load_custom_urls():
        norm_url = _normalize_epic_url(custom_url, product_url_prefix)
        if norm_url.lower() in existing_urls:
            continue

        slug_match = re.search(r"/(?:p|bundles)/([^/?#]+)", norm_url)
        slug = slug_match.group(1) if slug_match else "custom"

        promo = PromotionGame(
            title=f"Custom Game: {slug}",
            id=f"custom_{slug}",
            namespace=f"custom_{slug}",
            description="User custom giveaway URL",
            offerType="BASE_GAME",
            url=norm_url,
        )
        existing_urls.add(norm_url.lower())
        extras.append(promo)

    if extras:
        logger.info(
            "🎁 Discovered {} external giveaway(s) & custom URL(s): {}",
            len(extras),
            ", ".join(f"{p.title} -> {p.url}" for p in extras),
        )
        return [*promotions, *extras]

    logger.debug("No new external giveaways or custom URLs found.")
    return promotions
