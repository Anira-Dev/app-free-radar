#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
限免雷达 · 数据管线

1. 从 AppRaven GraphQL 拉取最近 window_hours 小时内的降价动态；
2. 筛出「本体限免」（付费 -> 免费）与「内购限免」；
3. 用苹果官方 iTunes Lookup API 向国区 / 美区逐个验价，只保留当前确实 0 元的；
4. 生成 docs/data/apps.json 与 docs/data/latest_new.json，
   并在 stdout 打印本次新增条目的文本摘要（供微信 / 邮件 / Webhook 推送取用）。

仅使用 Python 标准库。用法：
    python3 scripts/fetch.py [--force] [--push-only]

不带 --force 时会读取 config.json 的 refresh_interval_hours，
结合 apps.json 的 updated_at 判断是否到期，未到期直接退出（退出码 0）。
--push-only 只推送不抓取：把已提交的 latest_new.json 里的新增摘要发出去。
"""

import base64
import hashlib
import hmac
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.header import Header

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "config.json")
DATA_DIR = os.path.join(ROOT, "docs", "data")
APPS_JSON = os.path.join(DATA_DIR, "apps.json")
LATEST_NEW_JSON = os.path.join(DATA_DIR, "latest_new.json")

GRAPHQL_URL = "https://appraven.net/appraven/graphql"
LOOKUP_URL = "https://itunes.apple.com/lookup"
CNY_RATE = 7.2  # 缺国区原价时，美元价折算人民币的估算汇率

GRAPHQL_QUERY = (
    "query GetAppsOnSale($rareOnly: Boolean!, $miniFilter: MiniFilterInput!, "
    "$page: Int!, $pageSize: Int!) { appsOnSale(rareOnly: $rareOnly, "
    "miniFilter: $miniFilter, page: $page, pageSize: $pageSize) { content { "
    "id timestamp ... on AppActivityPriceChange { priceChangeType: type "
    "priceTierFrom } app { id ITunesId title artworkUrl priceTier rating "
    "ratingCount game developer { name } genres { title } } inAppPurchase "
    "{ id title priceTier } } hasNext nextPageable { pageNumber } } }"
)

UA = {"User-Agent": "Mozilla/5.0 (app-free-radar)", "Content-Type": "application/json"}


def now_utc():
    return datetime.now(timezone.utc)


def iso_z(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s):
    """解析 AppRaven 的时间戳（可能带纳秒与 Z 后缀）。"""
    if not s:
        return None
    s = s.strip()
    m = re.match(r"^(.*\.\d{6})\d*(.*)$", s)
    if m:
        s = m.group(1) + m.group(2)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def http_post_json(url, payload, timeout=30, headers=None):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers or UA, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_get_json(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA["User-Agent"]})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_json(path, default=None):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (ValueError, OSError):
            return default
    return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def tier_to_usd(tier):
    """苹果美元价格档位估算：tier1=0.99，之后每档 +1 美元近似。"""
    if not tier or tier < 1:
        return None
    return round(0.99 + (tier - 1) * 1.00, 2)


# ---------------------------------------------------------------- AppRaven

def fetch_candidates(window_hours):
    """拉取窗口期内的降价动态，返回 (本体候选 dict, 内购候选 dict)。

    本体候选 key = ITunesId；内购候选 key = (ITunesId, iap_id)。均取最新一条。
    """
    cutoff = now_utc() - timedelta(hours=window_hours)
    app_candidates = {}
    iap_candidates = {}
    page = 0
    while page < 8:
        payload = {
            "query": GRAPHQL_QUERY,
            "variables": {
                "rareOnly": False,
                "miniFilter": {"ratingCount": 0},
                "page": page,
                "pageSize": 50,
            },
        }
        data = http_post_json(GRAPHQL_URL, payload)
        sale = (data.get("data") or {}).get("appsOnSale") or {}
        content = sale.get("content") or []
        if not content:
            break
        stop = False
        for act in content:
            ts = parse_ts(act.get("timestamp"))
            if ts is not None and ts < cutoff:
                stop = True
                break
            app = act.get("app") or {}
            itunes_id = app.get("ITunesId")
            if not itunes_id:
                continue
            base = {"app": app, "timestamp": act.get("timestamp")}
            # 本体限免：当前 priceTier==0 且变动前 priceTierFrom>0
            price_from = act.get("priceTierFrom")
            if app.get("priceTier") == 0 and price_from and price_from > 0:
                if itunes_id not in app_candidates:
                    app_candidates[itunes_id] = dict(base, price_tier_from=price_from)
            # 内购限免：内购项 priceTier==0
            iap = act.get("inAppPurchase")
            if iap and iap.get("priceTier") == 0:
                key = (itunes_id, iap.get("id"))
                if key not in iap_candidates:
                    iap_candidates[key] = dict(base, iap=iap, price_tier_from=price_from)
        if stop or not sale.get("hasNext"):
            break
        page += 1
    return app_candidates, iap_candidates


# ---------------------------------------------------------------- iTunes 验价

def lookup_prices(itunes_ids):
    """批量向国区/美区验价，返回 {country: {itunes_id: result_dict}}。"""
    result = {"cn": {}, "us": {}}
    ids = list(itunes_ids)
    for country in ("cn", "us"):
        for i in range(0, len(ids), 100):
            batch = ids[i:i + 100]
            url = "%s?id=%s&country=%s&entity=software" % (
                LOOKUP_URL, ",".join(str(x) for x in batch), country)
            try:
                data = http_get_json(url)
            except (urllib.error.URLError, ValueError) as e:
                print("[warn] lookup %s failed: %s" % (country, e), file=sys.stderr)
                continue
            for r in data.get("results", []):
                result[country][r.get("trackId")] = r
    return result


def fix_icon(url):
    if not url:
        return ""
    return url.replace("{w}x{h}{c}.{f}", "100x100bb.jpg")


def build_item(cand, free_type, lookups, wanted_regions):
    app = cand["app"]
    itunes_id = app.get("ITunesId")
    cn = lookups["cn"].get(itunes_id)
    us = lookups["us"].get(itunes_id)

    regions = []
    for region, res in (("cn", cn), ("us", us)):
        if region in wanted_regions and res is not None and (res.get("price") or 0) == 0:
            regions.append(region)
    if not regions:
        return None  # 两区都不免费 / 查不到 -> 已结束

    cn_price = cn.get("price") if cn else None
    us_price = us.get("price") if us else None
    tier_est = tier_to_usd(cand.get("price_tier_from"))

    old_price_cny = cn_price if (cn_price and cn_price > 0) else None
    if us_price and us_price > 0:
        old_price_usd = float(us_price)
    elif tier_est is not None:
        old_price_usd = tier_est
    elif old_price_cny:
        old_price_usd = round(old_price_cny / CNY_RATE, 2)
    else:
        old_price_usd = None

    if "cn" in regions and cn and cn.get("trackViewUrl"):
        store_url = cn["trackViewUrl"]
    elif us and us.get("trackViewUrl"):
        store_url = us["trackViewUrl"]
    else:
        store_url = "https://apps.apple.com/app/id%s" % itunes_id

    genres = [g.get("title") for g in (app.get("genres") or []) if g.get("title")]
    item = {
        "itunes_id": itunes_id,
        "title": app.get("title") or "",
        "developer": (app.get("developer") or {}).get("name") or "",
        "category": genres[0] if genres else "",
        "genres": genres,
        "icon": fix_icon(app.get("artworkUrl")),
        "rating": app.get("rating") or 0,
        "rating_count": app.get("ratingCount") or 0,
        "game": bool(app.get("game")),
        "regions": regions,
        "free_type": free_type,
        "iap_title": (cand.get("iap") or {}).get("title") if free_type == "iap" else None,
        "old_price_usd": old_price_usd,
        "old_price_cny": float(old_price_cny) if old_price_cny else None,
        "store_url": store_url,
        "discovered_at": cand.get("timestamp"),
    }
    return item


# ---------------------------------------------------------------- 推送

def fmt_price(usd, cny):
    if cny:
        return "¥%.2f" % cny
    if usd:
        return "$%.2f" % usd
    return "付费"


def build_summary(new_items, stats, first_run, total_items):
    if first_run:
        return ("限免雷达首次运行：当前共 %d 个限免（本体 %d · 内购 %d）。"
                % (total_items, stats["app_free"], stats["iap_free"]))
    lines = ["限免雷达 · 新增 %d 个限免（本体 %d · 内购 %d）"
             % (len(new_items),
                sum(1 for i in new_items if i["free_type"] == "app"),
                sum(1 for i in new_items if i["free_type"] == "iap"))]
    region_name = {"cn": "国区", "us": "美区"}
    for it in new_items:
        name = it["title"]
        if it["free_type"] == "iap" and it.get("iap_title"):
            name = "%s（内购：%s）" % (name, it["iap_title"])
        regions = "/".join(region_name.get(r, r) for r in it["regions"])
        lines.append("• %s（%s）原价 %s → 免费【%s】%s"
                     % (name, it["developer"],
                        fmt_price(it.get("old_price_usd"), it.get("old_price_cny")),
                        regions, it["store_url"]))
    return "\n".join(lines)


def apply_min_rating(items, config):
    min_rating = config.get("min_rating")
    if min_rating in (None, "", 0):
        return items
    try:
        threshold = float(min_rating)
    except (TypeError, ValueError):
        return items
    return [i for i in items if (i.get("rating") or 0) >= threshold]


def _hmac_sha256_b64(key_bytes, msg_bytes):
    digest = hmac.new(key_bytes, msg_bytes, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def send_webhook(config, new_items, summary_text):
    push = config.get("push") or {}
    url = os.environ.get("WEBHOOK_URL") or push.get("webhook_url") or ""
    enabled = bool(push.get("webhook_enabled")) or bool(os.environ.get("WEBHOOK_URL"))
    if not enabled or not url:
        return
    fmt = str(push.get("webhook_format") or "generic").lower()
    secret = os.environ.get("WEBHOOK_SECRET") or ""
    if fmt == "feishu":
        # 飞书自定义机器人：文本消息；加签时 key = "timestamp\nsecret"，msg 为空串
        payload = {"msg_type": "text", "content": {"text": summary_text}}
        if secret:
            ts = str(int(time.time()))
            sign = _hmac_sha256_b64(("%s\n%s" % (ts, secret)).encode("utf-8"), b"")
            payload["timestamp"] = ts
            payload["sign"] = sign
    elif fmt == "dingtalk":
        # 钉钉自定义机器人：文本消息；加签参数拼到 URL 查询串上
        payload = {"msgtype": "text", "text": {"content": summary_text}}
        if secret:
            ts = str(int(time.time() * 1000))
            sign = urllib.parse.quote_plus(_hmac_sha256_b64(
                secret.encode("utf-8"),
                ("%s\n%s" % (ts, secret)).encode("utf-8")))
            sep = "&" if "?" in url else "?"
            url = "%s%stimestamp=%s&sign=%s" % (url, sep, ts, sign)
    else:
        fmt = "generic"
        payload = {
            "event": "new_free_apps",
            "time": iso_z(now_utc()),
            "count": len(new_items),
            "text": summary_text,
            "items": [
                {
                    "title": i["title"],
                    "developer": i["developer"],
                    "free_type": i["free_type"],
                    "regions": i["regions"],
                    "old_price_usd": i.get("old_price_usd") or 0.0,
                    "old_price_cny": i.get("old_price_cny"),
                    "store_url": i["store_url"],
                    "icon": i["icon"],
                }
                for i in new_items
            ],
        }
    try:
        http_post_json(url, payload, timeout=10,
                       headers={"User-Agent": "app-free-radar-webhook",
                                "Content-Type": "application/json"})
        print("[webhook] 已推送 %d 条新增（格式 %s）" % (len(new_items), fmt))
    except Exception as e:  # 失败只警告，不影响主流程
        print("[warn] webhook 推送失败：%s" % e, file=sys.stderr)


def send_email(config, summary_text):
    push = config.get("push") or {}
    host = os.environ.get("SMTP_HOST")
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_PASS")
    to_addr = push.get("email")
    if not (push.get("email_enabled") and to_addr and host and user and password):
        return
    port = int(os.environ.get("SMTP_PORT", "465"))
    msg = MIMEText(summary_text, "plain", "utf-8")
    msg["Subject"] = Header("限免雷达 · 新增限免摘要", "utf-8")
    msg["From"] = user
    msg["To"] = to_addr
    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=15,
                                      context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(host, port, timeout=15)
            server.starttls(context=ssl.create_default_context())
        with server:
            server.login(user, password)
            server.sendmail(user, [to_addr], msg.as_string())
        print("[email] 已发送新增摘要到 %s" % to_addr)
    except Exception as e:
        print("[warn] 邮件发送失败：%s" % e, file=sys.stderr)


# ---------------------------------------------------------------- 主流程

def push_only():
    """只推送、不抓取：读已提交的 latest_new.json，把新增摘要按 config
    的推送渠道（Webhook / 邮件）发出去。供外部调度器（如部署者本机定时
    任务）先抓取并提交数据、再触发本模式借 Actions 的 Secrets 完成推送。
    """
    config = load_json(CONFIG_PATH, {}) or {}
    latest = load_json(LATEST_NEW_JSON)
    apps = load_json(APPS_JSON)
    if not latest or latest.get("first_run") or not latest.get("items"):
        print("PUSH_ONLY: 没有待推送的新增，跳过。")
        return 0
    push_items = apply_min_rating(latest["items"], config)
    if not push_items:
        print("PUSH_ONLY: 新增条目被评分过滤，无待推送。")
        return 0
    stats = (apps or {}).get("stats", {})
    total = len((apps or {}).get("items", []))
    summary = build_summary(push_items, stats, False, total)
    print(summary)
    send_webhook(config, push_items, summary)
    send_email(config, summary)
    print("PUSH_ONLY: 已推送 %d 条新增。" % len(push_items))
    return 0


def main():
    if "--push-only" in sys.argv:
        return push_only()
    force = "--force" in sys.argv
    config = load_json(CONFIG_PATH, {}) or {}
    window_hours = config.get("window_hours", 48)
    wanted_regions = config.get("regions") or ["cn", "us"]

    prev = load_json(APPS_JSON)
    first_run = prev is None

    # 未到期判断（结合 Actions 的定时触发，实现 config 的刷新间隔；
    # 留 10 分钟容差，吸收调度抖动，避免整点档位因几分钟延迟被误跳过）
    if not force and not first_run:
        interval = float(config.get("refresh_interval_hours", 6))
        prev_dt = parse_ts(prev.get("updated_at"))
        if prev_dt and now_utc() - prev_dt < timedelta(hours=interval) - timedelta(minutes=10):
            print("距上次更新未满 %.1f 小时，跳过本次抓取。" % interval)
            return 0

    app_cands, iap_cands = fetch_candidates(window_hours)
    all_ids = set(app_cands.keys()) | {k[0] for k in iap_cands.keys()}
    lookups = lookup_prices(all_ids) if all_ids else {"cn": {}, "us": {}}

    items = []
    ended = 0
    for cand in app_cands.values():
        item = build_item(cand, "app", lookups, wanted_regions)
        if item:
            items.append(item)
        else:
            ended += 1
    seen_iap = set()
    for cand in iap_cands.values():
        item = build_item(cand, "iap", lookups, wanted_regions)
        if item:
            key = (item["itunes_id"], item.get("iap_title"))
            if key in seen_iap:
                continue
            seen_iap.add(key)
            items.append(item)
        else:
            ended += 1
    items.sort(key=lambda i: i.get("discovered_at") or "", reverse=True)

    app_items = [i for i in items if i["free_type"] == "app"]
    saved_usd = sum(i["old_price_usd"] or 0 for i in app_items)
    saved_cny = sum(
        i["old_price_cny"] if i["old_price_cny"] else (i["old_price_usd"] or 0) * CNY_RATE
        for i in app_items)
    stats = {
        "app_free": len(app_items),
        "iap_free": len(items) - len(app_items),
        "saved_usd": round(saved_usd, 2),
        "saved_cny": round(saved_cny, 2),
    }

    # 新增判定：与上一次 apps.json 按 itunes_id + free_type 比对
    prev_keys = set()
    if not first_run:
        for i in prev.get("items", []):
            prev_keys.add((i.get("itunes_id"), i.get("free_type")))
    new_items = [i for i in items
                 if (i["itunes_id"], i["free_type"]) not in prev_keys]
    if first_run:
        new_items = []

    snapshot = {
        "updated_at": iso_z(now_utc()),
        "stats": stats,
        "changes": {
            "new_app_free": sum(1 for i in new_items if i["free_type"] == "app"),
            "new_iap_free": sum(1 for i in new_items if i["free_type"] == "iap"),
            "ended": ended,
        },
        "items": items,
    }
    save_json(APPS_JSON, snapshot)

    if first_run:
        save_json(LATEST_NEW_JSON, {
            "first_run": True,
            "time": snapshot["updated_at"],
            "count": len(items),
            "items": [],
        })
    else:
        save_json(LATEST_NEW_JSON, {
            "first_run": False,
            "time": snapshot["updated_at"],
            "count": len(new_items),
            "items": new_items,
        })

    push_items = apply_min_rating(new_items, config)
    summary = build_summary(push_items, stats, first_run, len(items))
    print(summary)

    if not first_run and push_items:
        send_webhook(config, push_items, summary)
        send_email(config, summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
