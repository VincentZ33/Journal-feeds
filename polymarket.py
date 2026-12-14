#!/usr/bin/env python3
"""Polymarket movers -> RSS.

每次运行：
1. 从 Gamma API 拉取指定 tag 下的活跃事件；
2. 记录每个市场的 Yes 概率快照；
3. 和约 24 小时前的快照比较，概率变化超过阈值且流动性足够的市场生成 RSS 条目；
4. 写出 docs/polymarket.xml。

只用标准库，不需要 pip install。
"""

import gzip
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import format_datetime
from xml.sax.saxutils import escape

# ---------- 配置 ----------
TAGS = ["politics", "economy", "tech", "geopolitics", "finance"]  # Polymarket tag slug
MIN_LIQUIDITY = 50_000      # 美元；低于这个的市场太容易被单笔交易推动
MIN_DELTA = 0.10            # 概率变化至少 10 个百分点才推送
LOOKBACK_HOURS = 24         # 和多久之前比较
MIN_LOOKBACK_HOURS = 18     # 快照至少要这么旧才拿来比较（容忍 cron 抖动）
HISTORY_HOURS = 36          # 快照保留时长
REALERT_HOURS = 12          # 同一市场推送后，这么久之内不重复推送
MAX_ITEMS = 150             # feed 里保留的条目数
EVENTS_PER_TAG = 200

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(ROOT, "data", "polymarket_state.json")
FEED_PATH = os.path.join(ROOT, "docs", "polymarket.xml")
FEED_TITLE = "Polymarket 异动"
FEED_LINK = "https://polymarket.com"
FEED_DESC = "政治 / 经济 / 科技预测市场中 24 小时概率变化较大的事件"

GAMMA = "https://gamma-api.polymarket.com/events"


# ---------- 抓取 ----------
def http_get_json(url, retries=3):
    for i in range(retries):
        try:
            # limit > 50 的 /events 请求必须声明接受 gzip, 否则返回 406
            req = urllib.request.Request(url, headers={
                "User-Agent": "journal-feeds/1.0",
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
            })
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body)
        except Exception as e:  # noqa: BLE001
            if i == retries - 1:
                raise
            print(f"retry {url}: {e}", file=sys.stderr)
            time.sleep(2 * (i + 1))


def fetch_events(tag):
    params = {
        "tag_slug": tag,
        "active": "true",
        "closed": "false",
        "order": "volume24hr",
        "ascending": "false",
        "limit": EVENTS_PER_TAG,
    }
    data = http_get_json(GAMMA + "?" + urllib.parse.urlencode(params))
    # 兼容直接返回数组或 {"data": [...]} 两种形态
    if isinstance(data, dict):
        data = data.get("data") or data.get("events") or []
    return data


def to_float(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def parse_list(x):
    if isinstance(x, list):
        return x
    if isinstance(x, str):
        try:
            return json.loads(x)
        except json.JSONDecodeError:
            return []
    return []


def extract_markets(events, tag):
    """返回 {market_id: info}。只取二元 Yes/No 市场的 Yes 价格。"""
    out = {}
    for ev in events:
        ev_slug = ev.get("slug", "")
        ev_title = ev.get("title", "")
        for m in ev.get("markets", []) or []:
            if m.get("closed") or m.get("active") is False:
                continue
            outcomes = parse_list(m.get("outcomes"))
            prices = parse_list(m.get("outcomePrices"))
            if len(outcomes) != 2 or len(prices) != 2:
                continue
            try:
                yes_idx = [str(o).lower() for o in outcomes].index("yes")
            except ValueError:
                continue
            p = to_float(prices[yes_idx], None)
            if p is None:
                continue
            mid = str(m.get("id") or m.get("conditionId"))
            out[mid] = {
                "question": m.get("question") or ev_title,
                "event_title": ev_title,
                "event_slug": ev_slug,
                "p": p,
                "liquidity": to_float(m.get("liquidityNum", m.get("liquidity"))),
                "volume24h": to_float(m.get("volume24hr", m.get("volume24hrClob"))),
                "end_date": (m.get("endDate") or ev.get("endDate") or "")[:10],
                "tag": tag,
            }
    return out


# ---------- 状态 ----------
def load_state():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {"history": {}, "last_alert": {}, "items": []}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, separators=(",", ":"))


def baseline(points, now):
    """在 [now-HISTORY, now-MIN_LOOKBACK] 区间里找最接近 now-LOOKBACK 的快照。"""
    target = now - LOOKBACK_HOURS * 3600
    lo = now - MIN_LOOKBACK_HOURS * 3600
    cands = [pt for pt in points if pt[0] <= lo]
    if not cands:
        return None
    return min(cands, key=lambda pt: abs(pt[0] - target))


# ---------- RSS ----------
def fmt_money(x):
    if x >= 1e6:
        return f"${x / 1e6:.1f}M"
    if x >= 1e3:
        return f"${x / 1e3:.0f}K"
    return f"${x:.0f}"


def make_item(mid, info, p0, t0, now):
    p1 = info["p"]
    arrow = "↑" if p1 > p0 else "↓"
    hours = round((now - t0) / 3600)
    title = f"{info['question']} — {p0:.0%} → {p1:.0%} {arrow}（{hours}h）"
    poly_url = f"https://polymarket.com/event/{info['event_slug']}"
    q = info["event_title"] or info["question"]
    news_url = "https://news.google.com/search?" + urllib.parse.urlencode({"q": q, "hl": "en-US"})
    desc = (
        f"<p>{escape(info['question'])}</p>"
        f"<p>概率 {p0:.1%} → <b>{p1:.1%}</b>（{hours} 小时内 {p1 - p0:+.1%}）</p>"
        f"<p>24h 成交 {fmt_money(info['volume24h'])}｜流动性 {fmt_money(info['liquidity'])}"
        f"｜结算日 {info['end_date'] or '—'}｜tag: {info['tag']}</p>"
        f'<p><a href="{escape(poly_url)}">Polymarket</a> · '
        f'<a href="{escape(news_url)}">相关新闻</a></p>'
    )
    return {
        "guid": f"{mid}-{int(now)}",
        "title": title,
        "link": poly_url,
        "description": desc,
        "pubDate": int(now),
        "category": info["tag"],
        "delta": round(p1 - p0, 4),
    }


def write_feed(items, now):
    rows = []
    for it in items:
        pub = format_datetime(datetime.fromtimestamp(it["pubDate"], timezone.utc))
        rows.append(
            "<item>"
            f"<title>{escape(it['title'])}</title>"
            f"<link>{escape(it['link'])}</link>"
            f'<guid isPermaLink="false">{escape(it["guid"])}</guid>'
            f"<pubDate>{pub}</pubDate>"
            f"<category>{escape(it['category'])}</category>"
            f"<description><![CDATA[{it['description']}]]></description>"
            "</item>"
        )
    build = format_datetime(datetime.fromtimestamp(now, timezone.utc))
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0"><channel>'
        f"<title>{escape(FEED_TITLE)}</title>"
        f"<link>{FEED_LINK}</link>"
        f"<description>{escape(FEED_DESC)}</description>"
        f"<lastBuildDate>{build}</lastBuildDate>"
        + "".join(rows)
        + "</channel></rss>\n"
    )
    os.makedirs(os.path.dirname(FEED_PATH), exist_ok=True)
    with open(FEED_PATH, "w", encoding="utf-8") as f:
        f.write(xml)


# ---------- 主流程 ----------
def run(fetch=fetch_events, now=None):
    now = now or time.time()
    state = load_state()

    markets = {}
    for tag in TAGS:
        try:
            got = extract_markets(fetch(tag), tag)
            print(f"tag {tag}: {len(got)} markets")
            markets.update(got)
        except Exception as e:  # noqa: BLE001
            print(f"tag {tag} failed: {e}", file=sys.stderr)
    if not markets:
        print("no markets fetched; keeping previous state", file=sys.stderr)
        return 1

    hist = state["history"]
    new_items = []
    for mid, info in markets.items():
        points = hist.get(mid, [])
        base = baseline(points, now)
        if base and info["liquidity"] >= MIN_LIQUIDITY:
            t0, p0 = base
            last = state["last_alert"].get(mid, 0)
            if abs(info["p"] - p0) >= MIN_DELTA and now - last >= REALERT_HOURS * 3600:
                new_items.append(make_item(mid, info, p0, t0, now))
                state["last_alert"][mid] = now
        points.append([now, round(info["p"], 4)])
        hist[mid] = points

    # 清理过期快照和消失的市场
    cutoff = now - HISTORY_HOURS * 3600
    state["history"] = {k: [pt for pt in v if pt[0] >= cutoff] for k, v in hist.items()}
    state["history"] = {k: v for k, v in state["history"].items() if v}
    state["last_alert"] = {k: v for k, v in state["last_alert"].items() if v >= now - 7 * 86400}

    # 本轮按变化幅度排序，放在最前
    new_items.sort(key=lambda it: -abs(it["delta"]))
    state["items"] = (new_items + state["items"])[:MAX_ITEMS]

    save_state(state)
    write_feed(state["items"], now)
    print(f"markets={len(markets)} new_items={len(new_items)} total_items={len(state['items'])}")
    return 0


if __name__ == "__main__":
    sys.exit(run())
