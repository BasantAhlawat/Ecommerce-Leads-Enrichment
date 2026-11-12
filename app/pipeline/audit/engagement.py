"""05 Customer engagement & AI: chat widget, chatbot technology / AI class, help center, product Q&A, finders."""
from __future__ import annotations

import re

from app.models import AuditFinding
from app.pipeline.audit.base import AuditContext

CAT = "engagement"
AI_MARKER_RE = re.compile(r"ai[\s-]*(assistant|chatbot|agent|concierge|shopping assistant)|powered by (gpt|openai|chatgpt)|"
                          r"virtual assistant", re.I)
HELP_LINK_RE = re.compile(r"/(help|support|faq|faqs|help-center|knowledge|customer-service|customer-care)(/|$|\?)", re.I)
AI_LABEL = {"native": "AI-native", "addon": "live chat (AI add-on optional)", "rules": "rule-based chat", "human": "human messaging"}


def run(ctx: AuditContext) -> list[AuditFinding]:
    out: list[AuditFinding] = []
    home = ctx.page("home")
    products = ctx.pages("product")
    hay = ctx.low_all
    chat_cfg = ctx.sig.get("chat", {})

    # ---- chat / chatbot
    vendors = ctx.vendors("chat")
    if ctx.enabled("engagement.no_chat") and not vendors:
        out.append(ctx.finding(CAT, "no_chat", "no live chat or chatbot (no instant self-service)", 2, home.url if home else ""))
    if vendors:
        primary = vendors[0]
        spec = chat_cfg.get(primary, {})
        ai_class = spec.get("ai", "addon") if isinstance(spec, dict) else "addon"
        ai_marker = bool(AI_MARKER_RE.search(hay))
        label = primary.replace("_", " ").title()
        if ctx.enabled("engagement.chat_vendor"):
            out.append(ctx.finding(CAT, "chat_vendor", f"chat: {label} ({AI_LABEL.get(ai_class, ai_class)}"
                                   + (", AI assistant advertised" if ai_marker else "") + ")", 1, "", positive=True))
        if ctx.enabled("engagement.chat_not_ai") and ai_class in ("rules", "human"):
            out.append(ctx.finding(CAT, "chat_not_ai", f"{label} chat is {AI_LABEL[ai_class]} - no AI assistant answering "
                                   f"buying questions", 2, home.url if home else ""))
        elif ctx.enabled("engagement.chat_not_ai") and ai_class == "addon" and not ai_marker:
            out.append(ctx.finding(CAT, "chat_not_ai", f"{label} chat without a visible AI assistant", 1,
                                   home.url if home else ""))
        probe = next((m.chat_probe for m in ctx.browser if m.chat_probe), None)
        if ctx.enabled("engagement.chatbot_probe") and probe:
            if not probe.get("opened"):
                out.append(ctx.finding(CAT, "chatbot_probe", f"chat widget ({label}) could not be opened", 2, probe.get("url", "")))
            elif probe.get("answered") is False:
                out.append(ctx.finding(CAT, "chatbot_probe", f"chatbot did not answer a return-policy question within "
                                       f"{probe.get('wait_s', 0)}s", 2, probe.get("url", "")))
            elif probe.get("relevant") is False:
                out.append(ctx.finding(CAT, "chatbot_probe", "chatbot answer did not address the return-policy question", 2,
                                       probe.get("url", "")))
            elif probe.get("answered"):
                out.append(ctx.finding(CAT, "chatbot_ok", f"chatbot answered in {probe.get('response_s', 0):.0f}s", 1, "",
                                       positive=True))

    # ---- help center / support discovery
    if ctx.enabled("engagement.no_help_center"):
        help_links = [u for u in ctx.snap.internal_links if HELP_LINK_RE.search(u)]
        faq = ctx.page("faq")
        if not help_links and faq is None and not ctx.any_pattern("help_center", hay):
            out.append(ctx.finding(CAT, "no_help_center", "no help center / FAQ linked from the home page", 2,
                                   home.url if home else ""))

    # ---- Q&A on product pages
    if ctx.enabled("engagement.no_product_qa") and products:
        prod_low = "\n".join(p.html for p in products).lower()
        if not ctx.any_pattern("product_qa", prod_low) and "faq" not in prod_low:
            out.append(ctx.finding(CAT, "no_product_qa", "no Q&A / FAQ block on product pages", 1, products[0].url))

    # ---- product finder / quiz / contextual assistance
    if ctx.enabled("engagement.no_product_finder") and ctx.snap.catalog.product_count >= 20:
        if not ctx.any_pattern("product_finder", hay) and not re.search(r"quiz|find (your|the right|my)|product finder", hay):
            out.append(ctx.finding(CAT, "no_product_finder",
                                   f"no product finder/quiz to guide choice across {ctx.snap.catalog.product_count} products",
                                   1, home.url if home else ""))
    return out
