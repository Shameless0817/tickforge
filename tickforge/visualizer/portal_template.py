"""Single-file TickForge showcase portal.

``assets/`` holds the stylesheet, the integer hardware models and the page script. They are
inlined with the payload so the exported ``index.html`` works offline with no external requests.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ASSETS = Path(__file__).resolve().parent / "assets"

_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>TickForge · AI-designed trading silicon you can take apart</title>
<meta name="description" content="Replay recorded Binance ticks through an AI-written FPGA trading core, flip its registers, attack its risk guard and inspect the routed Vivado reports." />
<meta property="og:type" content="website" />
<meta property="og:title" content="TickForge · AI-designed trading silicon you can take apart" />
<meta property="og:description" content="554 LUTs, 5.64 ns routed logic latency on Alveo U280 (Vivado OOC post-route). Paper replay on recorded market data, not live trading." />
<meta property="og:url" content="https://shameless0817.github.io/tickforge/" />
<meta property="og:image" content="https://shameless0817.github.io/tickforge/og-card.png" />
<meta name="twitter:card" content="summary_large_image" />
<style>__CSS__</style>
</head>
<body>
<div class="bg-grid" aria-hidden="true"></div>
<div class="bg-aurora" aria-hidden="true"></div>
<header class="top"><div class="wrap">
<a class="brand" href="#hero"><span class="brand-dot" aria-hidden="true"></span>TickForge <span class="brand-ver">v0.7.1</span></a><nav id="nav"></nav>
<div class="tools"><button class="btn" id="sound" aria-pressed="false"></button><button class="btn" id="lang"></button></div>
</div></header>
<main class="wrap">
<section id="hero"></section>
<section id="u50"></section>
<section id="tape"></section>
<section id="registers"></section>
<section id="guard"></section>
<section id="fees"></section>
<section id="silicon"></section>
<section id="neural"></section>
<section id="latency"></section>
<section id="evolution"></section>
<section id="evidence"></section>
</main>
<footer><div class="wrap" id="footer"></div></footer>
<script type="application/json" id="data">__DATA__</script>
<script>__MODELS__</script>
<script>__SCRIPT__</script>
</body>
</html>
"""


def _page_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Drop bulky fields the page never reads; site/data.json keeps the full record."""
    page = {k: v for k, v in payload.items() if k != "head_to_head"}
    page["live_sessions"] = [
        {"summary": {k: v for k, v in s["summary"].items() if k != "equity_trace"}}
        for s in payload.get("live_sessions", [])
    ]
    return page


def render_tickforge_portal_html(payload: dict[str, Any]) -> str:
    """Render the bilingual (ZH/EN) standalone portal."""
    data = json.dumps(_page_payload(payload), ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    parts = {
        "__CSS__": (ASSETS / "portal.css").read_text(encoding="utf-8"),
        "__MODELS__": (ASSETS / "models.js").read_text(encoding="utf-8"),
        "__SCRIPT__": (ASSETS / "portal.js").read_text(encoding="utf-8"),
        "__DATA__": data,
    }
    page = _PAGE
    for marker, text in parts.items():
        page = page.replace(marker, text, 1)
    return page
