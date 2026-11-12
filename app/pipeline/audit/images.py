"""Download a sample of product images and measure size, resolution, sharpness, stock/AI hints."""
from __future__ import annotations

import asyncio
import io
import re
from typing import Any

import httpx

from app.models import ImageAnalysis, SiteSnapshot
from app.net import HttpClient

LAPLACIAN = (0, 1, 0, 1, -4, 1, 0, 1, 0)
SHOPIFY_SIZE_RE = re.compile(r"_(\d+)x(\d+)?(?:_crop_\w+)?(?=\.[a-z]+(\?|$))", re.I)
SIZE_PARAM_RE = re.compile(r"([?&])(width|height|w|h|size)=\d+")


def _full_size(url: str) -> str:
    """Strip CDN resize hints so we measure the original asset."""
    url = SHOPIFY_SIZE_RE.sub("", url)
    url = SIZE_PARAM_RE.sub(r"\1", url).rstrip("?&")
    return url


def analyze_bytes(url: str, data: bytes, sig: dict[str, Any]) -> ImageAnalysis:
    result = ImageAnalysis(url=url, bytes=len(data))
    low_url = url.lower()
    hosts = [h.lower() for h in sig.get("stock_image_hosts", [])]
    names = [n.lower() for n in sig.get("stock_filename", [])]
    result.stock_hint = any(h in low_url for h in hosts) or any(n in low_url.rsplit("/", 1)[-1] for n in names)
    head = data[:65536].lower()
    markers = [m.lower().encode() for m in sig.get("ai_image_markers", [])]
    if any(m in head for m in markers) or b"jumbf" in head or b"c2pa" in head:
        result.ai_hint = True
    try:
        from PIL import Image, ImageFilter, ImageStat
    except ImportError:
        result.error = "Pillow not installed"
        return result
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
        result.width, result.height = img.size
        result.format = (img.format or "").lower()
        meta = " ".join(str(v) for k, v in img.info.items() if isinstance(v, (str, bytes)) and k in ("xmp", "exif", "comment", "Software"))
        low_meta = meta.lower()
        if any(m.decode() in low_meta for m in markers):
            result.ai_hint = True
        if result.stock_hint is False and any(n in low_meta for n in names):
            result.stock_hint = True
        gray = img.convert("L")
        if max(gray.size) > 512:
            gray.thumbnail((512, 512))
        edges = gray.filter(ImageFilter.Kernel((3, 3), LAPLACIAN, scale=1, offset=128))
        result.sharpness = round(ImageStat.Stat(edges).var[0], 1)
    except Exception as exc:  # noqa: BLE001 - any decode failure is just "not analysable"
        result.error = f"{type(exc).__name__}"
    return result


async def analyze_images(http: HttpClient, snap: SiteSnapshot, sig: dict[str, Any], *, limit: int = 8,
                         max_bytes: int = 6_000_000) -> list[ImageAnalysis]:
    # spread the sample across products rather than taking every image of the first one
    products = snap.catalog.products[:limit]
    per_product = max(1, limit // max(1, len(products)))
    picked: list[str] = []
    for prod in products:
        n = 0
        for u in prod.image_urls:
            u = "https:" + u if u.startswith("//") else u
            if u.startswith("http") and u not in picked:
                picked.append(u)
                n += 1
            if n >= per_product or len(picked) >= limit:
                break
        if len(picked) >= limit:
            break

    async def one(u: str) -> ImageAnalysis:
        target = _full_size(u)
        try:
            resp = await http.get(target, min_interval=0.3, max_bytes=max_bytes)
        except (httpx.HTTPError, OSError, PermissionError) as exc:
            return ImageAnalysis(url=u, error=type(exc).__name__)
        if resp.status >= 400:
            return ImageAnalysis(url=u, error=f"HTTP {resp.status}")
        if "image" not in resp.content_type.lower() and resp.content[:4] not in (b"\xff\xd8\xff\xe0", b"\x89PNG", b"RIFF", b"GIF8"):
            return ImageAnalysis(url=u, error="not an image")
        return await asyncio.to_thread(analyze_bytes, u, resp.content, sig)

    return list(await asyncio.gather(*(one(u) for u in picked)))


async def check_links(http: HttpClient, snap: SiteSnapshot, *, sample: int = 20, interval: float = 0.5) -> tuple[int, int]:
    """HEAD a sample of internal links. Returns (broken, checked)."""
    already = {p.url for p in snap.pages}
    candidates = [u for u in snap.internal_links if u not in already]
    step = max(1, len(candidates) // sample) if candidates else 1
    picked = candidates[::step][:sample]
    broken = checked = 0
    for url in picked:
        try:
            resp = await http.get(url, method="HEAD", min_interval=interval, max_bytes=1)
            if resp.status in (405, 501):
                resp = await http.get(url, min_interval=interval, max_bytes=2048)
        except (httpx.HTTPError, OSError, PermissionError):
            continue
        checked += 1
        if resp.status in (404, 410, 500, 502, 503):
            broken += 1
    return broken, checked
