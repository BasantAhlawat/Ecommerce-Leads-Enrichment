"""Transparency: payment & shipping vendors, support channels, returns/refund clarity, guarantees."""
from __future__ import annotations

import re

from app.models import AuditFinding
from app.pipeline.audit.base import AuditContext, words

CAT = "transparency"
RETURN_WINDOW_RE = re.compile(r"(\d{1,3})\s*(?:-|to)?\s*(?:\d{1,3}\s*)?(?:day|days|calendar days|business days)", re.I)
REFUND_RE = re.compile(r"refund", re.I)
RETURN_SHIP_RE = re.compile(r"(free return|return shipping|cost of return|return label|prepaid)", re.I)
DELIVERY_TIME_RE = re.compile(r"\d{1,2}\s*(?:-|to|–)\s*\d{1,2}\s*(?:business\s*)?days|within \d+ (?:business )?days|"
                              r"same[\s-]day|next[\s-]day|\d+\s*(?:business\s*)?days", re.I)
FREE_SHIP_RE = re.compile(r"free (?:standard )?(?:shipping|delivery)", re.I)
SUPPORT_RE = re.compile(r"support|help|customer (?:service|care)|contact us", re.I)
HOURS_RE = re.compile(r"\b(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\b.{0,20}\d{1,2}\s*(?:am|pm|:\d{2})|24/7|business hours|"
                      r"opening hours|hours of operation", re.I)


def run(ctx: AuditContext) -> list[AuditFinding]:
    out: list[AuditFinding] = []
    home = ctx.page("home")
    returns = ctx.page("returns")
    shipping = ctx.page("shipping")
    faq = ctx.page("faq")
    products = ctx.pages("product")
    prod_text = " ".join(ctx.text(p) for p in products)
    home_low = ctx.low(home)
    all_low = ctx.low_all

    # ---- returns / refunds
    returns_text = ctx.text(returns)
    returns_in_footer = bool(re.search(r"return|refund", home_low))
    if ctx.enabled("transparency.no_return_policy"):
        if returns is None and not returns_in_footer and not REFUND_RE.search(prod_text):
            out.append(ctx.finding(CAT, "no_return_policy", "no return / refund policy found", 3, home.url if home else ""))
        elif returns is None and returns_in_footer:
            out.append(ctx.finding(CAT, "no_return_policy", "return policy mentioned but the page could not be found", 2,
                                   home.url if home else ""))
    if ctx.enabled("transparency.vague_return_policy") and returns is not None:
        issues: list[str] = []
        window = RETURN_WINDOW_RE.search(returns_text)
        if not window:
            issues.append("no return window stated")
        else:
            try:
                days = int(window.group(1))
                if days < ctx.th("return_window_min_days", 14):
                    issues.append(f"short {days}-day return window")
            except ValueError:
                pass
        if not REFUND_RE.search(returns_text):
            issues.append("refund process not explained")
        if not RETURN_SHIP_RE.search(returns_text):
            issues.append("who pays return shipping is unclear")
        if words(returns_text) < 120:
            issues.append("policy is very short")
        if issues:
            out.append(ctx.finding(CAT, "vague_return_policy", "return policy is vague: " + "; ".join(issues), 2, returns.url))
        elif window:
            out.append(ctx.finding(CAT, "returns_ok", f"clear {window.group(1)}-day return policy", 1, "", positive=True))
    if ctx.enabled("transparency.no_guarantee"):
        if not ctx.any_pattern("guarantee", all_low):
            out.append(ctx.finding(CAT, "no_guarantee", "no money-back / satisfaction guarantee or risk-reversal statement", 1,
                                   returns.url if returns else (home.url if home else "")))

    # ---- shipping
    ship_text = ctx.text(shipping) + " " + (ctx.text(faq) if faq else "")
    if ctx.enabled("transparency.no_shipping_info"):
        delivery_on_product = bool(DELIVERY_TIME_RE.search(prod_text) or FREE_SHIP_RE.search(prod_text))
        if shipping is None and not delivery_on_product and not re.search(r"shipping|delivery", home_low):
            out.append(ctx.finding(CAT, "no_shipping_info", "no shipping / delivery information found", 3,
                                   home.url if home else ""))
        elif shipping is not None and not DELIVERY_TIME_RE.search(ship_text):
            out.append(ctx.finding(CAT, "no_shipping_info", "shipping page gives no delivery times", 2, shipping.url))
        elif shipping is None and not delivery_on_product:
            out.append(ctx.finding(CAT, "no_shipping_info", "delivery times not shown on product pages or a shipping page", 1,
                                   products[0].url if products else ""))
    if ctx.enabled("transparency.no_shipping_carrier"):
        carriers = ctx.any_pattern("shipping_carriers", (ship_text + " " + ctx.text(returns)).lower())
        carriers = [c for c in carriers if len(c) > 2 or c in ("ups", "dhl", "gls", "tnt")]
        tracking = ctx.any_pattern("tracking", all_low)
        if (shipping is not None or faq is not None) and not carriers and not tracking:
            out.append(ctx.finding(CAT, "no_shipping_carrier", "shipping carriers / order tracking not named", 1,
                                   shipping.url if shipping else ""))
        elif carriers:
            out.append(ctx.finding(CAT, "carriers_ok", "ships via " + ", ".join(c.upper() if len(c) <= 4 else c.title()
                                                                             for c in carriers[:3]), 1, "", positive=True))

    # ---- payments
    if ctx.enabled("transparency.no_payment_methods"):
        hay = home_low + " " + "\n".join(p.html for p in products).lower() + ctx.low(ctx.page("cart"))
        methods = ctx.any_pattern("payment_methods", hay)
        methods = [m for m in methods if m not in ("discover", "diners", "jcb", "unionpay", "stripe")] or methods
        if not methods:
            out.append(ctx.finding(CAT, "no_payment_methods", "accepted payment methods are not shown (no payment icons/text)",
                                   2, home.url if home else ""))
        else:
            bnpl = ctx.any_pattern("bnpl", hay)
            label = ", ".join(sorted({m.title() for m in methods})[:5])
            out.append(ctx.finding(CAT, "payments_ok", f"payments: {label}" + (f"; BNPL: {', '.join(bnpl[:2])}" if bnpl else ""),
                                   1, "", positive=True))

    # ---- support
    if ctx.enabled("transparency.no_support_channel"):
        channels: list[str] = []
        if ctx.snap.emails:
            channels.append("email")
        if ctx.snap.phones or re.search(r"href=[\"']tel:", all_low):
            channels.append("phone")
        if ctx.vendors("chat"):
            channels.append("chat")
        if ctx.page("contact") is not None and re.search(r"<form", ctx.low(ctx.page("contact"))):
            channels.append("contact form")
        if faq is not None:
            channels.append("FAQ")
        if not channels:
            out.append(ctx.finding(CAT, "no_support_channel", "no clear support channel (email, phone, chat, form)", 3,
                                   home.url if home else ""))
        elif len(channels) == 1 and channels[0] in ("email", "contact form"):
            out.append(ctx.finding(CAT, "no_support_channel", f"support only via {channels[0]} (no phone, chat or FAQ)", 2,
                                   ctx.page("contact").url if ctx.page("contact") else ""))
        else:
            hours = bool(HOURS_RE.search(ctx.text(ctx.page("contact")) + " " + ctx.text(faq)))
            out.append(ctx.finding(CAT, "support_ok", "support via " + ", ".join(channels) + ("; hours stated" if hours else ""),
                                   1, "", positive=True))
    return out
