import asyncio
import hashlib
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional

import aiohttp

logger = logging.getLogger("melody_client")


class MelodyAPIError(RuntimeError):
    def __init__(
        self,
        message: str,
        http_status: int = 0,
        code: str = "",
        request_id: str = "",
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.request_id = request_id


@dataclass
class PriceCacheEntry:
    prices: Dict[str, Dict[str, Any]]
    revision: str
    expires_at: float
    retry_after_until: float = 0.0


class MelodyAPIClient:
    def __init__(self) -> None:
        self.host = os.getenv("MELODY_HOST", "https://melody191.shop").rstrip("/")
        self.profile_base = f"{self.host}/api/discord-profile/v1"
        self.api_key = os.getenv("MELODY_API_KEY", "").strip()
        self.use_mock = os.getenv("USE_MOCK_API", "false").lower() == "true"
        self.default_lang = os.getenv("DEFAULT_LANG", "th").lower()
        self.price_markup = float(os.getenv("PRICE_MARKUP", "0"))
        self.fallback_image = os.getenv(
            "FALLBACK_IMAGE_URL",
            "https://placehold.co/512x512/2b2d31/ffffff?text=No+Image",
        )
        self.timeout = aiohttp.ClientTimeout(total=15)

        self._session: Optional[aiohttp.ClientSession] = None
        self._cache: Dict[str, PriceCacheEntry] = {}
        self._inflight: Dict[str, asyncio.Task] = {}

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self.timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    def _auth_headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        if not self.api_key:
            raise MelodyAPIError("ยังไม่ได้ตั้งค่า MELODY_API_KEY ในไฟล์ .env")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }
        if extra:
            headers.update(extra)
        return headers

    def _make_cache_key(self, include: str) -> str:
        key_hash = hashlib.sha256(self.api_key.encode("utf-8")).hexdigest()[:16]
        return f"{key_hash}:include={include}"

    def _parse_retry_after(self, value: Optional[str], minimum: float) -> float:
        if not value:
            return minimum
        try:
            delay = float(value)
        except ValueError:
            try:
                dt = parsedate_to_datetime(value)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                delay = (dt - datetime.now(timezone.utc)).total_seconds()
            except Exception:
                delay = minimum
        return max(minimum, delay)

    def _resolve_url(self, url: str) -> str:
        url = (url or "").strip()
        if not url:
            return ""
        if url.startswith("/"):
            return f"{self.host}{url}"
        return url

    def _normalize_prices(self, raw_prices: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        result: Dict[str, Dict[str, Any]] = {}
        for item in raw_prices:
            pid = str(item.get("product_id", "")).strip()
            if not pid:
                continue
            cost_price = float(item.get("price", 0))
            result[pid] = {
                "product_id": pid,
                "discord_sku": str(item.get("discord_sku", pid)),
                "name_th": (item.get("name_th") or "").strip(),
                "name_en": (item.get("name_en") or "").strip(),
                "cost_price": cost_price,
                "price": cost_price + self.price_markup,
                "currency": str(item.get("currency", "THB")),
                "available": bool(item.get("available", False)),
                "image_url": self._resolve_url(item.get("image_url") or ""),
                "motion_url": self._resolve_url(item.get("motion_url") or ""),
            }
        return result

    def get_display_name(self, item: Dict[str, Any], lang: Optional[str] = None) -> str:
        target = (lang or self.default_lang).lower()
        primary = item["name_th"] if target == "th" else item["name_en"]
        secondary = item["name_en"] if target == "th" else item["name_th"]
        return primary or secondary or f"Product #{item['product_id']}"

    def get_image_url(self, item: Dict[str, Any], motion: bool = False) -> str:
        if motion and item.get("motion_url"):
            return item["motion_url"]
        if item.get("image_url"):
            return item["image_url"]
        return self.fallback_image

    async def _parse_json_or_raise(self, resp: aiohttp.ClientResponse) -> Dict[str, Any]:
        try:
            payload = await resp.json()
        except Exception as exc:
            raise MelodyAPIError(
                f"รูปแบบคำตอบไม่ถูกต้อง (HTTP {resp.status})", http_status=resp.status
            ) from exc

        req_id = str(payload.get("request_id", ""))
        if resp.status >= 400 or payload.get("status") != "success":
            code = str(payload.get("code", "API_ERROR"))
            msg = str(payload.get("message") or f"API Error (HTTP {resp.status})")
            logger.error("Melody API error: status=%s code=%s request_id=%s", resp.status, code, req_id)
            raise MelodyAPIError(msg, http_status=resp.status, code=code, request_id=req_id)

        return payload

    async def get_prices(self, include: str = "images,names") -> Dict[str, Dict[str, Any]]:
        if self.use_mock:
            return self._get_mock_prices()

        cache_key = self._make_cache_key(include)
        now = time.monotonic()
        entry = self._cache.get(cache_key)

        if entry and now < entry.retry_after_until:
            return entry.prices
        if entry and now < entry.expires_at:
            return entry.prices

        task = self._inflight.get(cache_key)
        if task is None:
            task = asyncio.create_task(self._fetch_prices(cache_key, include, entry))
            self._inflight[cache_key] = task

        try:
            return await task
        finally:
            if self._inflight.get(cache_key) is task:
                self._inflight.pop(cache_key, None)

    async def _fetch_prices(
        self, cache_key: str, include: str, existing: Optional[PriceCacheEntry]
    ) -> Dict[str, Dict[str, Any]]:
        url = f"{self.profile_base}/prices"
        session = await self._get_session()

        try:
            async with session.get(
                url, headers=self._auth_headers(), params={"include": include}
            ) as resp:
                if resp.status == 429:
                    wait_sec = self._parse_retry_after(resp.headers.get("Retry-After"), minimum=60.0)
                    logger.warning("Prices 429 Rate Limit: รอ %.0f วินาที", wait_sec)
                    if existing:
                        existing.retry_after_until = time.monotonic() + wait_sec
                        return existing.prices
                    raise MelodyAPIError(
                        f"ระบบติด Rate Limit (429) กรุณารอ {int(wait_sec)} วินาที",
                        http_status=429,
                        code="RATE_LIMITED",
                    )

                payload = await self._parse_json_or_raise(resp)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.error("Prices request error: %s", type(exc).__name__)
            if existing:
                existing.retry_after_until = time.monotonic() + 60.0
                return existing.prices
            raise MelodyAPIError("เชื่อมต่อ Melody API ไม่สำเร็จหรือหมดเวลา (15s)") from exc

        data = payload.get("data") or {}
        normalized = self._normalize_prices(data.get("prices") or [])
        refresh_after = max(600, int(data.get("refresh_after_seconds", 600)))

        self._cache[cache_key] = PriceCacheEntry(
            prices=normalized,
            revision=str(data.get("revision", "")),
            expires_at=time.monotonic() + refresh_after,
        )
        return normalized

    async def get_product(self, product_id: str) -> Dict[str, Any]:
        if self.use_mock:
            prices = self._get_mock_prices()
            if product_id not in prices:
                raise MelodyAPIError("ไม่พบสินค้า", http_status=404, code="RESOURCE_NOT_FOUND")
            item = prices[product_id]
            return {
                "id": item["product_id"],
                "name": self.get_display_name(item),
                "price": item["cost_price"],
                "sell_price": item["price"],
                "currency": item["currency"],
                "available": item["available"],
            }

        session = await self._get_session()
        url = f"{self.profile_base}/products/{product_id}"
        async with session.get(url, headers=self._auth_headers()) as resp:
            payload = await self._parse_json_or_raise(resp)
            data = payload["data"]
            data["sell_price"] = float(data["price"]) + self.price_markup
            return data

    async def get_balance(self) -> Dict[str, Any]:
        if self.use_mock:
            return {"balance": 1000.0, "currency": "THB", "checked_at": "MOCK"}

        session = await self._get_session()
        url = f"{self.host}/api/v1/balance"
        async with session.get(url, headers=self._auth_headers()) as resp:
            payload = await self._parse_json_or_raise(resp)
            return payload["data"]

    async def create_purchase(
        self, product_id: str, client_order_id: str, idempotency_key: Optional[str] = None
    ) -> Dict[str, Any]:
        idem_key = idempotency_key or f"ord-{uuid.uuid4().hex}"

        if self.use_mock:
            await asyncio.sleep(0.5)
            return {
                "order_id": f"MOCK-{uuid.uuid4().hex[:8]}",
                "status": "pending",
                "poll_after_seconds": 2,
                "gift_links": [],
            }

        session = await self._get_session()
        url = f"{self.profile_base}/purchases"
        headers = self._auth_headers(
            {
                "Content-Type": "application/json",
                "Idempotency-Key": idem_key[:128],
            }
        )
        body = {
            "product_id": str(product_id),
            "quantity": 1,
            "client_order_id": client_order_id[:100],
        }
        async with session.post(url, headers=headers, json=body) as resp:
            payload = await self._parse_json_or_raise(resp)
            return payload["data"]

    async def list_orders(
        self, page: int = 1, limit: int = 8, status: str = "all"
    ) -> Dict[str, Any]:
        if self.use_mock:
            return {"orders": [], "pagination": {"page": 1, "total": 0, "total_pages": 1}}

        session = await self._get_session()
        url = f"{self.profile_base}/orders"
        params = {"page": page, "limit": min(20, max(1, limit)), "status": status}
        async with session.get(url, headers=self._auth_headers(), params=params) as resp:
            payload = await self._parse_json_or_raise(resp)
            return payload["data"]

    async def get_order(self, order_id: str) -> Dict[str, Any]:
        if self.use_mock:
            return {
                "order_id": order_id,
                "status": "completed",
                "gift_links": [f"https://discord.gift/MOCK-{order_id}"],
                "refunded_amount": 0,
                "message": "",
                "poll_after_seconds": 0,
            }

        session = await self._get_session()
        url = f"{self.profile_base}/orders/{order_id}"
        async with session.get(url, headers=self._auth_headers()) as resp:
            if resp.status == 429:
                wait_sec = self._parse_retry_after(resp.headers.get("Retry-After"), minimum=15.0)
                return {"status": "rate_limited", "retry_after": wait_sec}
            payload = await self._parse_json_or_raise(resp)
            return payload["data"]

    async def wait_for_order(
        self, order_id: str, initial_wait: int = 15, max_attempts: int = 20
    ) -> Dict[str, Any]:
        delay = 2 if self.use_mock else max(15, initial_wait)
        for _ in range(max_attempts):
            await asyncio.sleep(delay)
            order = await self.get_order(order_id)

            if order.get("status") == "rate_limited":
                delay = max(15.0, float(order.get("retry_after", 15.0)))
                continue

            status = order.get("status")
            if status not in ("pending", "processing"):
                return order

            delay = 2 if self.use_mock else max(15, int(order.get("poll_after_seconds", 15)))

        return {"order_id": order_id, "status": "timeout", "gift_links": []}

    def _get_mock_prices(self) -> Dict[str, Dict[str, Any]]:
        mock_data = [
            {
                "product_id": "1220513977683935373",
                "discord_sku": "1220513977683935373",
                "name_th": "บันเดิลเอนทิตี้",
                "name_en": "The Entity Bundle",
                "price": 118,
                "currency": "THB",
                "available": True,
                "image_url": "https://placehold.co/512x512/5865F2/ffffff?text=Entity+Static",
                "motion_url": "https://placehold.co/512x512/EB459E/ffffff?text=Entity+Motion",
            },
            {
                "product_id": "1220513977683935999",
                "discord_sku": "1220513977683935999",
                "name_th": "",
                "name_en": "Cyber Neon Profile Effect",
                "price": 199,
                "currency": "THB",
                "available": True,
                "image_url": "https://placehold.co/512x512/2b2d31/00ffcc?text=Cyber+Neon",
                "motion_url": "",
            },
            {
                "product_id": "1220513977683935000",
                "discord_sku": "1220513977683935000",
                "name_th": "กรอบซากุระ (สินค้าหมด)",
                "name_en": "Sakura Frame",
                "price": 159,
                "currency": "THB",
                "available": False,
                "image_url": "",
                "motion_url": "",
            },
        ]
        return self._normalize_prices(mock_data)
