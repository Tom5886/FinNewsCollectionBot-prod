# 福生无量天尊
"""FinNewsCollectionBot

聚合财经 RSS，调用 DeepSeek 生成摘要，并通过 Server酱 推送到微信。
"""
import json
import os
import re
import time
from datetime import datetime, time as dtime
from html import unescape
from urllib.parse import quote

import feedparser
import pytz
import requests

# ---------- 基础配置 ----------
DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"
DEEPSEEK_MODEL = "deepseek-chat"

MAX_ARTICLES_PER_SOURCE = 5      # 每个源最多取几篇
MAX_BODY_CHARS = 800             # 单篇正文进入 AI 分析的上限
MAX_ANALYSIS_CHARS = 30000       # 全部正文汇总上限，避免超出模型上下文
MAX_DISPLAY_SUMMARY_CHARS = 260  # 外语新闻展示用摘要的原文长度

BEIJING = pytz.timezone("Asia/Shanghai")
NEW_YORK = pytz.timezone("America/New_York")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# ---------- RSS 源 ----------
# 说明：
#   scrape=True  用 newspaper3k 抓正文（适合正文可公开访问的站点）
#   scrape=False 直接用 RSS 自带 summary（付费墙/正文抓不到的站点）
#   lang="en"    外语新闻，推送前会翻译成中文
# 已移除失效源：36氪、香港經濟日報、ETF Trends
RSS_FEEDS = {
    "💲 华尔街见闻": [
        {"name": "华尔街见闻", "url": "https://dedicated.wallstreetcn.com/rss.xml"},
    ],
    "🇨🇳 中国经济": [
        {"name": "东方财富", "url": "https://rss.eastmoney.com/rss_partener.xml", "scrape": False},
        {"name": "百度股票焦点", "url": "https://news.baidu.com/n?cmd=1&class=stock&tn=rss&sub=0", "scrape": False},
        {"name": "中新网", "url": "https://www.chinanews.com.cn/rss/finance.xml"},
        {"name": "国家统计局-最新发布", "url": "https://www.stats.gov.cn/sj/zxfb/rss.xml", "scrape": False},
    ],
    "🇺🇸 美国经济": [
        {"name": "华尔街日报-美国商业", "url": "https://feeds.content.dowjones.io/public/rss/WSJcomUSBusiness",
         "lang": "en", "scrape": False},
        {"name": "华尔街日报-市场", "url": "https://feeds.content.dowjones.io/public/rss/RSSMarketsMain",
         "lang": "en", "scrape": False},
        {"name": "MarketWatch美股", "url": "https://www.marketwatch.com/rss/topstories",
         "lang": "en", "scrape": False},
        {"name": "ZeroHedge", "url": "https://feeds.feedburner.com/zerohedge/feed", "lang": "en"},
    ],
    "🌍 世界经济": [
        {"name": "华尔街日报-全球经济", "url": "https://feeds.content.dowjones.io/public/rss/socialeconomyfeed",
         "lang": "en", "scrape": False},
        {"name": "BBC全球经济", "url": "https://feeds.bbci.co.uk/news/business/rss.xml", "lang": "en"},
    ],
}

# 美股指数（新浪 / 腾讯 / Yahoo 三套代码）
US_INDICES = [
    {"name": "纳斯达克综合", "sina": "gb_ixic", "tencent": "usIXIC", "yahoo": "^IXIC"},
    {"name": "纳斯达克100", "sina": "gb_ndx", "tencent": "usNDX", "yahoo": "^NDX"},
    {"name": "道琼斯", "sina": "gb_dji", "tencent": "usDJI", "yahoo": "^DJI"},
    {"name": "标普500", "sina": "gb_inx", "tencent": "usINX", "yahoo": "^GSPC"},
]

# 黄金板块：专属 RSS + 现有源里的黄金关键词
GOLD_FEEDS = [
    {"name": "Gold-Eagle", "url": "https://www.gold-eagle.com/rss.xml", "lang": "en"},
    {"name": "Mining.com", "url": "https://www.mining.com/feed/", "lang": "en"},
]
GOLD_KEYWORDS = (
    "黄金", "金价", "现货金", "伦敦金", "纽约金", "沪金", "期金", "金矿", "金条",
    "黄金etf", "央行购金", "贵金属", "gold", "bullion", "xau", "spot gold",
    "gold price", "gold miner", "gold miners", "gold etf", "gold etfs",
    "comex gold", "precious metal", "precious metals",
)
GOLD_FEED_SCAN = 30       # 每个黄金源最多扫描多少条（Mining.com 需要关键词过滤）
MAX_GOLD_CANDIDATES = 12  # 进入 AI 分类的黄金新闻上限
MAX_GOLD_PER_GROUP = 3    # 利好/利空各展示几条

_openai_client = None
_newspaper_article = None
_newspaper_tried = False


# ---------- 通用工具 ----------
def today_date():
    return datetime.now(BEIJING).date()


def clean_text(raw):
    """去掉 HTML 标签/实体，压缩空白。"""
    if not raw:
        return ""
    text = re.sub(r"<script[\s\S]*?</script>", " ", raw, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def mask_secret(value):
    if len(value) <= 8:
        return "***"
    return value[:4] + "***" + value[-4:]


def get_server_chan_keys():
    raw = os.getenv("SERVER_CHAN_KEYS", "")
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    if not keys:
        raise ValueError("环境变量 SERVER_CHAN_KEYS 未设置，请在 GitHub Actions Secrets 中配置")
    return keys


def get_openai_client():
    """惰性创建 DeepSeek 客户端，避免导入即失败。"""
    global _openai_client
    if _openai_client is None:
        api_key = os.getenv("DEEPSEEK_API_KEY") or os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise ValueError("未设置 DEEPSEEK_API_KEY / OPENAI_API_KEY")
        from openai import OpenAI

        _openai_client = OpenAI(api_key=api_key, base_url=DEEPSEEK_BASE_URL)
    return _openai_client


def load_newspaper_article():
    """惰性导入 newspaper3k；不可用时自动降级为 RSS 摘要。"""
    global _newspaper_article, _newspaper_tried
    if _newspaper_tried:
        return _newspaper_article
    _newspaper_tried = True
    try:
        from newspaper import Article

        _newspaper_article = Article
    except Exception as exc:
        print(f"⚠️ newspaper3k 不可用，将只使用 RSS 摘要: {type(exc).__name__}: {exc}")
        _newspaper_article = None
    return _newspaper_article


# ---------- RSS 抓取 ----------
def fetch_feed_with_headers(url):
    headers = {"User-Agent": UA, "Accept": "application/rss+xml, application/xml, text/xml, */*"}
    return feedparser.parse(url, request_headers=headers)


def fetch_feed_with_retry(url, retries=3, delay=5):
    for i in range(retries):
        try:
            feed = fetch_feed_with_headers(url)
            if feed and getattr(feed, "entries", None):
                return feed
            reason = str(getattr(feed, "bozo_exception", ""))[:120] if getattr(feed, "bozo", False) else "无条目"
            print(f"⚠️ 第 {i + 1} 次获取 {url} 失败: {reason}")
        except Exception as exc:
            print(f"⚠️ 第 {i + 1} 次获取 {url} 失败: {type(exc).__name__}: {exc}")
        if i < retries - 1:
            time.sleep(delay)
    print(f"❌ 跳过 {url}，尝试 {retries} 次后仍失败。")
    return None


def fetch_article_text(url):
    """爬取正文（失败或站点有付费墙时返回空串，由调用方回退到 RSS 摘要）。"""
    article_cls = load_newspaper_article()
    if article_cls is None:
        return ""
    try:
        print(f"📰 正在爬取文章内容: {url}")
        article = article_cls(url)
        article.download()
        article.parse()
        return article.text[:MAX_BODY_CHARS].strip()
    except Exception as exc:
        print(f"❌ 文章爬取失败: {url}，错误: {type(exc).__name__}")
        return ""


def entry_summary(entry):
    raw = entry.get("summary") or entry.get("description") or ""
    if raw:
        return clean_text(raw)
    for item in entry.get("content") or []:
        value = item.get("value") if isinstance(item, dict) else None
        if value:
            return clean_text(value)
    return ""


def collect_news():
    """抓取所有 RSS，返回 (结构化新闻列表, 供 AI 分析的正文)。"""
    items = []
    analysis_parts = []
    seen_links = set()
    seen_titles = set()

    for category, sources in RSS_FEEDS.items():
        for src in sources:
            name = src["name"]
            url = src["url"]
            lang = src.get("lang", "zh")
            print(f"📡 正在获取 {name} 的 RSS 源: {url}")
            feed = fetch_feed_with_retry(url)
            if not feed:
                print(f"⚠️ 无法获取 {name} 的 RSS 数据")
                continue
            print(f"✅ {name} RSS 获取成功，共 {len(feed.entries)} 条新闻")

            for entry in feed.entries[:MAX_ARTICLES_PER_SOURCE]:
                title = clean_text(entry.get("title", "")) or "无标题"
                link = entry.get("link") or entry.get("guid") or ""
                if not link:
                    print(f"⚠️ {name} 的新闻 '{title}' 没有链接，跳过")
                    continue
                if link in seen_links:
                    continue
                title_key = title.casefold()
                if title_key in seen_titles:
                    continue
                seen_links.add(link)
                seen_titles.add(title_key)

                rss_summary = entry_summary(entry)
                body = fetch_article_text(link) if src.get("scrape", True) else ""
                content = body or rss_summary
                if not content:
                    print(f"⚠️ 正文/摘要为空，仅保留标题: {link}")

                analysis_parts.append(f"【{title}】\n{content[:MAX_BODY_CHARS]}\n")

                items.append({
                    "category": category,
                    "source": name,
                    "lang": lang,
                    "title": title,
                    "link": link,
                    "summary": (rss_summary or body)[:MAX_DISPLAY_SUMMARY_CHARS],
                    "zh_title": "",
                    "zh_summary": "",
                })
                print(f"🔹 {name} - {title} 获取成功")

    analysis_text = "\n".join(analysis_parts)
    if len(analysis_text) > MAX_ANALYSIS_CHARS:
        analysis_text = analysis_text[:MAX_ANALYSIS_CHARS]
        print(f"⚠️ 分析文本超过 {MAX_ANALYSIS_CHARS} 字，已截断")
    return items, analysis_text


def _has_gold_keyword(text):
    if not text:
        return False
    lowered = text.casefold()
    for keyword in GOLD_KEYWORDS:
        if keyword.isascii():
            # 英文关键词按单词边界匹配，避免 Goldman 被当成 gold
            if re.search(rf"\b{re.escape(keyword)}\b", lowered):
                return True
        elif keyword in lowered:
            return True
    return False


def collect_gold_news(general_items, max_items=MAX_GOLD_CANDIDATES):
    """收集黄金相关新闻：专属源 + 现有源关键词过滤。"""
    candidates = []
    seen_titles = set()

    def add(title, source, link, summary, lang, zh_title=""):
        key = title.casefold()
        if not title or not link or key in seen_titles:
            return
        seen_titles.add(key)
        candidates.append({
            "title": title,
            "zh_title": zh_title,
            "source": source,
            "link": link,
            "summary": (summary or "")[:300],
            "lang": lang,
            "sentiment": "",
            "reason": "",
        })

    # 先从现有新闻里挑（已经是中文/已翻译的优先）
    for item in general_items:
        text = f"{item['title']} {item.get('summary', '')}"
        if _has_gold_keyword(text):
            add(item["title"], item["source"], item["link"], item.get("summary", ""),
                item["lang"], item.get("zh_title", ""))

    for src in GOLD_FEEDS:
        if len(candidates) >= max_items:
            break
        print(f"🥇 正在获取 {src['name']} 的黄金 RSS: {src['url']}")
        feed = fetch_feed_with_retry(src["url"], retries=2)
        if not feed:
            print(f"⚠️ 无法获取 {src['name']} 的黄金 RSS")
            continue

        kept = 0
        for entry in feed.entries[:GOLD_FEED_SCAN]:
            if len(candidates) >= max_items:
                break
            title = clean_text(entry.get("title", "")) or "无标题"
            link = entry.get("link") or entry.get("guid") or ""
            if not link:
                continue
            summary = entry_summary(entry)
            # Mining.com 是全矿业新闻，只保留含黄金关键词的
            if src["name"] == "Mining.com" and not _has_gold_keyword(f"{title} {summary}"):
                continue
            before = len(candidates)
            add(title, src["name"], link, summary, src.get("lang", "zh"))
            if len(candidates) > before:
                kept += 1
        print(f"✅ {src['name']} 黄金新闻 +{kept}")

    return candidates[:max_items]


# ---------- AI 摘要 ----------
def summarize(text):
    completion = get_openai_client().chat.completions.create(
        model=DEEPSEEK_MODEL,
        messages=[
            {"role": "system", "content": """
             你是一名专业的财经新闻分析师，请根据以下新闻内容，按照以下步骤完成任务：
             1. 提取新闻中涉及的主要行业和主题，找出近1天涨幅最高的3个行业或主题，以及近3天涨幅较高且此前2周表现平淡的3个行业/主题。（如新闻未提供具体涨幅，请结合描述和市场情绪推测热点）
             2. 针对每个热点，输出：
                - 催化剂：分析近期上涨的可能原因（政策、数据、事件、情绪等）。
                - 复盘：梳理过去3个月该行业/主题的核心逻辑、关键动态与阶段性走势。
                - 展望：判断该热点是短期炒作还是有持续行情潜力。
             3. 将以上分析整合为一篇1500字以内的财经热点摘要，逻辑清晰、重点突出，适合专业投资者阅读。
             """},
            {"role": "user", "content": text},
        ],
    )
    return completion.choices[0].message.content.strip()


# ---------- 外语新闻翻译 ----------
TRANSLATE_SYSTEM = """你是专业的财经新闻翻译。请把给定的英文财经新闻标题和摘要翻译成简体中文：
- 公司名、指数名、机构名使用通行中文译名（如 Nasdaq→纳斯达克、Fed→美联储、Nvidia→英伟达）
- 保留必要的英文缩写（如 AI、CPI、GDP、ETF）
- 不添加原文没有的信息，不做评论
- 摘要精炼到 80 字以内
只输出 JSON，格式为：{"items":[{"id":1,"title":"中文标题","summary":"中文摘要"}]}"""


def _parse_json(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{[\s\S]*\}", text)
        if match:
            return json.loads(match.group(0))
        raise


def translate_foreign_items(items, batch_size=8):
    """把外语新闻的标题和摘要批量翻译成中文，直接写回 items。"""
    foreign = [it for it in items if it.get("lang") == "en"]
    if not foreign:
        return
    client = get_openai_client()

    for start in range(0, len(foreign), batch_size):
        batch = foreign[start:start + batch_size]
        payload = {
            "items": [
                {"id": i + 1, "title": it["title"], "summary": it["summary"]}
                for i, it in enumerate(batch)
            ]
        }
        try:
            response = client.chat.completions.create(
                model=DEEPSEEK_MODEL,
                messages=[
                    {"role": "system", "content": TRANSLATE_SYSTEM},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                ],
                response_format={"type": "json_object"},
                temperature=0.1,
                max_tokens=3000,
            )
            data = _parse_json(response.choices[0].message.content)
            for row in data.get("items", []):
                try:
                    idx = int(row.get("id", 0)) - 1
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < len(batch):
                    batch[idx]["zh_title"] = str(row.get("title", "")).strip()
                    batch[idx]["zh_summary"] = str(row.get("summary", "")).strip()
            print(f"✅ 翻译完成: 第 {start // batch_size + 1} 批，共 {len(batch)} 条")
        except Exception as exc:
            print(f"⚠️ 翻译失败（第 {start // batch_size + 1} 批）: {type(exc).__name__}: {exc}")


# ---------- 黄金新闻分类 ----------
GOLD_SYSTEM = """你是黄金市场分析师。请逐条判断下列新闻对黄金价格的影响：
- 利好：可能推动金价上涨
- 利空：可能压制金价
- 中性：影响不明确
英文标题请翻译成简体中文。每条给出一句话理由（不超过 35 字）。
只输出 JSON：{"items":[{"id":1,"title":"中文标题","sentiment":"利好|利空|中性","reason":"一句话理由"}]}"""


def classify_gold_news(items, batch_size=8):
    """用 DeepSeek 判断黄金新闻是利好/利空/中性，并翻译英文标题。"""
    if not items:
        return
    client = get_openai_client()

    for start in range(0, len(items), batch_size):
        batch = items[start:start + batch_size]
        payload = {
            "items": [
                {"id": i + 1, "title": it["title"], "summary": it["summary"]}
                for i, it in enumerate(batch)
            ]
        }
        try:
            response = client.chat.completions.create(
                model=DEEPSEEK_MODEL,
                messages=[
                    {"role": "system", "content": GOLD_SYSTEM},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                ],
                response_format={"type": "json_object"},
                temperature=0.1,
                max_tokens=2500,
            )
            data = _parse_json(response.choices[0].message.content)
            for row in data.get("items", []):
                try:
                    idx = int(row.get("id", 0)) - 1
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < len(batch):
                    sentiment = str(row.get("sentiment", "")).strip()
                    if sentiment not in ("利好", "利空", "中性"):
                        sentiment = "中性"
                    batch[idx]["sentiment"] = sentiment
                    batch[idx]["reason"] = str(row.get("reason", "")).strip()
                    zh_title = str(row.get("title", "")).strip()
                    if zh_title:
                        batch[idx]["zh_title"] = zh_title
            print(f"✅ 黄金新闻分类完成: 第 {start // batch_size + 1} 批，共 {len(batch)} 条")
        except Exception as exc:
            print(f"⚠️ 黄金新闻分类失败（第 {start // batch_size + 1} 批）: {type(exc).__name__}: {exc}")


# ---------- 美股行情 ----------
def _fetch_us_sina():
    response = requests.get(
        "https://hq.sinajs.cn/list=" + ",".join(i["sina"] for i in US_INDICES),
        headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"},
        timeout=15,
    )
    response.raise_for_status()
    response.encoding = "gb18030"

    raw_data = {}
    for match in re.finditer(r'var hq_str_(gb_[a-z0-9]+)="([^"]*)"', response.text):
        fields = match.group(2).split(",")
        if len(fields) < 27:
            continue
        try:
            raw_data[match.group(1)] = {
                "price": float(fields[1]),
                "pct": float(fields[2]),
                "time": fields[3],
                "change": float(fields[4]),
                "prev": float(fields[26]),
            }
        except (ValueError, IndexError):
            continue

    return [
        {"name": index["name"], **raw_data[index["sina"]]}
        for index in US_INDICES
        if index["sina"] in raw_data
    ]


def _fetch_us_tencent():
    response = requests.get(
        "https://qt.gtimg.cn/q=" + ",".join(i["tencent"] for i in US_INDICES),
        headers={"User-Agent": UA, "Referer": "https://gu.qq.com/"},
        timeout=15,
    )
    response.raise_for_status()
    response.encoding = "gb18030"

    raw_data = {}
    for match in re.finditer(r'v_(us[A-Z0-9]+)="([^"]*)"', response.text):
        fields = match.group(2).split("~")
        if len(fields) < 35:
            continue
        try:
            raw_data[match.group(1)] = {
                "price": float(fields[3]),
                "pct": float(fields[32]),
                "time": fields[30],
                "change": float(fields[31]),
                "prev": float(fields[4]),
            }
        except (ValueError, IndexError):
            continue

    return [
        {"name": index["name"], **raw_data[index["tencent"]]}
        for index in US_INDICES
        if index["tencent"] in raw_data
    ]


def _fetch_us_yahoo():
    quotes = []
    for index in US_INDICES:
        try:
            response = requests.get(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(index['yahoo'], safe='')}"
                "?range=5d&interval=1d",
                headers={"User-Agent": UA},
                timeout=15,
            )
            response.raise_for_status()
            result = response.json()["chart"]["result"][0]
            meta = result["meta"]
            closes = [c for c in result["indicators"]["quote"][0]["close"] if c is not None]
            if len(closes) < 2:
                continue
            price = meta.get("regularMarketPrice") or closes[-1]
            prev = closes[-2]
            change = price - prev
            quotes.append({
                "name": index["name"],
                "price": float(price),
                "pct": change / prev * 100 if prev else 0.0,
                "change": change,
                "time": datetime.fromtimestamp(
                    meta.get("regularMarketTime", 0), NEW_YORK
                ).astimezone(BEIJING).strftime("%Y-%m-%d %H:%M:%S"),
            })
        except Exception as exc:
            print(f"⚠️ Yahoo 获取 {index['name']} 失败: {type(exc).__name__}")
    return quotes


def fetch_us_market():
    for source, fetcher in (("新浪", _fetch_us_sina), ("腾讯", _fetch_us_tencent), ("Yahoo", _fetch_us_yahoo)):
        try:
            quotes = fetcher()
            if quotes:
                print(f"✅ 美股行情获取成功（{source}），共 {len(quotes)} 个指数")
                return quotes
        except Exception as exc:
            print(f"⚠️ 美股行情获取失败（{source}）: {type(exc).__name__}: {exc}")
    print("⚠️ 所有美股行情源均失败，本次不展示美股板块")
    return []


def _market_status(quote_time):
    now_ny = datetime.now(NEW_YORK)
    if now_ny.weekday() >= 5:
        return "休市"
    is_open = dtime(9, 30) <= now_ny.time() <= dtime(16, 0)
    fresh = False
    if quote_time:
        try:
            quote_dt = datetime.strptime(quote_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BEIJING)
            fresh = (datetime.now(BEIJING) - quote_dt).total_seconds() <= 900
        except ValueError:
            pass
    return "盘中" if (is_open and fresh) else "收盘"


def build_us_section(quotes):
    if not quotes:
        return ""
    status = _market_status(quotes[0].get("time"))
    lines = [f"## 🇺🇸 美股行情（{status}）", ""]
    for quote in quotes:
        arrow = "▲" if quote["pct"] > 0 else ("▼" if quote["pct"] < 0 else "—")
        lines.append(
            f"- **{quote['name']}**  {quote['price']:,.2f}  "
            f"{arrow} {quote['pct']:+.2f}%（{quote['change']:+,.2f}）"
        )
    lines.append("")
    if quotes[0].get("time"):
        lines.append(f"> 数据时间：{quotes[0]['time']}（北京时间）")
    return "\n".join(lines)


# ---------- 黄金行情 ----------
def fetch_gold_quotes():
    """新浪：伦敦金现货（hf_XAU）与纽约黄金（hf_GC）。"""
    try:
        response = requests.get(
            "https://hq.sinajs.cn/list=hf_XAU,hf_GC",
            headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"},
            timeout=15,
        )
        response.raise_for_status()
        response.encoding = "gb18030"

        name_map = {"hf_XAU": "现货黄金（伦敦金）", "hf_GC": "纽约黄金（COMEX）"}
        quotes = []
        for match in re.finditer(r'var hq_str_(hf_[A-Z]+)="([^"]*)"', response.text):
            fields = match.group(2).split(",")
            if len(fields) < 14:
                continue
            try:
                price = float(fields[0])
                prev = float(fields[7])
                high = float(fields[4])
                low = float(fields[5])
            except (ValueError, IndexError):
                continue
            change = price - prev
            quotes.append({
                "name": name_map.get(match.group(1), fields[13] or match.group(1)),
                "price": price,
                "prev": prev,
                "change": change,
                "pct": change / prev * 100 if prev else 0.0,
                "high": high,
                "low": low,
                "time": fields[6],
            })
        if quotes:
            print(f"✅ 黄金价格获取成功，共 {len(quotes)} 个品种")
            return quotes
    except Exception as exc:
        print(f"⚠️ 黄金价格获取失败: {type(exc).__name__}: {exc}")
    return []


def build_gold_section(quotes, items):
    if not quotes and not items:
        return ""

    lines = ["## 🥇 黄金", ""]
    for quote in quotes:
        arrow = "▲" if quote["pct"] > 0 else ("▼" if quote["pct"] < 0 else "—")
        line = (
            f"- **{quote['name']}**  {quote['price']:,.2f}  "
            f"{arrow} {quote['pct']:+.2f}%（{quote['change']:+,.2f}）"
        )
        if quote.get("high") and quote.get("low"):
            line += f"　高 {quote['high']:,.2f} / 低 {quote['low']:,.2f}"
        lines.append(line)
    if quotes and quotes[0].get("time"):
        lines.append("")
        lines.append(f"> 金价数据时间：{quotes[0]['time']}（北京时间）")

    positive = [it for it in items if it.get("sentiment") == "利好"][:MAX_GOLD_PER_GROUP]
    negative = [it for it in items if it.get("sentiment") == "利空"][:MAX_GOLD_PER_GROUP]
    neutral = [it for it in items if it.get("sentiment") == "中性"]

    def render(group):
        rows = []
        for item in group:
            title = item.get("zh_title") or item["title"]
            reason = item.get("reason", "")
            suffix = f" —— {reason}" if reason else ""
            rows.append(f"- {title}{suffix}（{item['source']}）")
        return rows

    if positive:
        lines += ["", "### 利好金价"] + render(positive)
    if negative:
        lines += ["", "### 利空金价"] + render(negative)

    if not positive and not negative:
        fallback = neutral[:MAX_GOLD_PER_GROUP] or items[:MAX_GOLD_PER_GROUP]
        if fallback:
            lines += ["", "### 黄金相关新闻"]
            lines += [
                f"- {it.get('zh_title') or it['title']}（{it['source']}）"
                for it in fallback
            ]

    return "\n".join(lines)


# ---------- 拼装与推送 ----------
def build_message(today_str, summary, us_section, gold_section, items):
    parts = [f"📅 **{today_str} 财经新闻摘要**\n", f"✍️ **今日分析总结：**\n{summary}\n"]
    if us_section:
        parts.append(us_section + "\n")
    if gold_section:
        parts.append(gold_section + "\n")

    for category in RSS_FEEDS:
        category_items = [it for it in items if it["category"] == category]
        if not category_items:
            continue
        parts.append(f"## {category}")
        for source in RSS_FEEDS[category]:
            source_items = [it for it in category_items if it["source"] == source["name"]]
            if not source_items:
                continue
            parts.append(f"### {source['name']}")
            for item in source_items:
                if item["lang"] == "en":
                    # 外链在微信/境内网络常打不开，所以正文信息直接放进推送
                    title_zh = item["zh_title"] or item["title"]
                    parts.append(f"- **{title_zh}**")
                    if item["zh_title"] and item["title"]:
                        parts.append(f"  英文标题：{item['title']}")
                    if item["zh_summary"]:
                        parts.append(f"  摘要：{item['zh_summary']}")
                    parts.append(f"  原文：{item['link']}")
                else:
                    parts.append(f"- [{item['title']}]({item['link']})")
            parts.append("")
    return "\n".join(parts)


def send_to_wechat(title, content, keys):
    for key in keys:
        url = f"https://sctapi.ftqq.com/{key}.send"
        try:
            response = requests.post(url, data={"title": title, "desp": content}, timeout=15)
        except Exception as exc:
            # 异常信息里可能带 URL（含 SendKey），只打印类型
            print(f"❌ 推送异常: {mask_secret(key)}，{type(exc).__name__}")
            continue

        ok = response.ok
        detail = ""
        try:
            payload = response.json()
            code = payload.get("code", payload.get("errno", 0))
            if code not in (0, None):
                ok = False
                detail = str(payload.get("message", ""))[:80]
        except ValueError:
            pass
        print(f"{'✅' if ok else '❌'} 推送{'成功' if ok else '失败'}: {mask_secret(key)} {detail}".strip())


def main():
    keys = get_server_chan_keys()
    today_str = today_date().strftime("%Y-%m-%d")

    items, analysis_text = collect_news()
    us_section = build_us_section(fetch_us_market())

    if any(it["lang"] == "en" for it in items):
        try:
            translate_foreign_items(items)
        except Exception as exc:
            print(f"⚠️ 翻译整体失败，外语新闻保留英文标题: {type(exc).__name__}: {exc}")

    gold_quotes = fetch_gold_quotes()
    gold_items = collect_gold_news(items)
    if gold_items:
        try:
            classify_gold_news(gold_items)
        except Exception as exc:
            print(f"⚠️ 黄金新闻分类整体失败: {type(exc).__name__}: {exc}")
    gold_section = build_gold_section(gold_quotes, gold_items)

    if analysis_text.strip():
        try:
            summary = summarize(analysis_text)
        except Exception as exc:
            print(f"❌ AI 摘要失败: {type(exc).__name__}: {exc}")
            summary = "（AI 摘要生成失败，以下仅为今日新闻标题列表）"
    else:
        summary = "（今日未获取到新闻内容）"

    final_message = build_message(today_str, summary, us_section, gold_section, items)
    send_to_wechat(title=f"📌 {today_str} 财经新闻摘要", content=final_message, keys=keys)


if __name__ == "__main__":
    main()
