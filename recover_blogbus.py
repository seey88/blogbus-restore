#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
recover_blogbus.py — 从 Wayback Machine 找回已关闭的 BlogBus 博客文章

博客域名: twoisland.blogbus.com

用法:
    pip install requests beautifulsoup4 lxml
    python recover_blogbus.py

输出(写到当前工作目录):
    twoisland.blogbus.com_文章全文.md   按时间排序的全部文章原文
    posts.json                          结构化数据(标题/日期/分类/正文/评论)
    site/index.html                     可在本地打开的静态网站

说明:
    - 脚本只读公开历史网页，不修改任何东西，也不上传私人数据。
    - 即使没有找到存档，也会生成一份说明文档并正常退出，
      保证 GitHub Actions 上传 Artifacts 时不会因为"无文件"而中断。
"""

import html
import json
import os
import re
import sys
import time

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    sys.stderr.write("缺少依赖，请先运行: pip install requests beautifulsoup4 lxml\n")
    sys.exit(1)


# ------------------------------ 配置 ------------------------------
BLOG_DOMAIN = "twoisland.blogbus.com"
CDX_API = "https://web.archive.org/cdx/search/cdx"
WAYBACK = "https://web.archive.org/web"
FULLTEXT_NAME = "{}_文章全文.md".format(BLOG_DOMAIN)
SITE_DIR = "site"
REQUEST_TIMEOUT = 60
RETRIES = 5
MAX_PAGES = 3000

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    )
}

# 诊断日志：记录每次 CDX 查询的返回情况，写入结果文件，便于判断"真的没存档"还是"查询被过滤/网络失败"
DIAGNOSTICS = []

# 正文选择器按优先级排列: 命中即采用，不再按文字长度比较。
# 这样不会误选外层容器，也就不会把标题/日期/导航混进正文。
CONTENT_SELECTORS = [
    "div.post-content",
    "div.entry-content",
    "div.post-body",
    "div.article-content",
    "div.post",
    "div.entry",
    "article",
    "#content",
]
# 兜底阈值: 早期设为 40，导致约 30 字的短文被误判后选了外层 div.post;
# 这里调低到 15。
MIN_CONTENT_LEN = 15

TITLE_SELECTORS = [
    "h1.post-title", "h2.post-title", "div.post-title h1", "div.post-title h2",
    "h1.entry-title", "h2.entry-title", "div.post h2", "div.post h1",
    "h1", "title",
]
CATEGORY_SELECTORS = [
    "div.post-category a", "div.post-category", "a.category", "div.category",
]
DATE_PATTERNS = [
    (re.compile(r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})"), (1, 2, 3)),
    (re.compile(r"(20\d{2})年\s*(\d{1,2})月\s*(\d{1,2})日"), (1, 2, 3)),
]
POST_PATH_RE = re.compile(r"/(logs?|post|article)s?/[^/?#]+", re.I)


def log(msg):
    print("[recover_blogbus] " + str(msg), flush=True)


def decode_html(content):
    """按 meta charset -> utf-8 -> gb18030 顺序解码，兼容当年 BlogBus 的 GBK 页面。"""
    candidates = []
    m = re.search(rb'charset\s*=\s*["\']?([\w-]+)', content[:4096], re.I)
    if m:
        candidates.append(m.group(1).decode("ascii", "ignore"))
    candidates.extend(["utf-8", "gb18030", "gbk", "gb2312", "big5"])
    for enc in candidates:
        try:
            return content.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return content.decode("utf-8", "replace")


def clean_text(el):
    for bad in el.select("script, style, noscript"):
        bad.decompose()
    text = el.get_text("\n", strip=True)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def get_first_text(soup, selectors):
    for sel in selectors:
        el = soup.select_one(sel)
        if el is None:
            continue
        text = clean_text(el)
        if text:
            return text
    return ""


def extract_date(soup, timestamp):
    """日期优先取页面正文，取不到则用 Wayback 快照时间戳。"""
    for pattern, groups in DATE_PATTERNS:
        m = pattern.search(soup.get_text(" ", strip=True))
        if m:
            y, mo, d = (m.group(g) for g in groups)
            return "{}-{:0>2}-{:0>2}".format(y, mo, d)
    if timestamp and len(timestamp) >= 8:
        return "{}-{}-{}".format(timestamp[:4], timestamp[4:6], timestamp[6:8])
    return ""


def extract_category(soup):
    text = get_first_text(soup, CATEGORY_SELECTORS)
    if text:
        return text.split("\n")[0].strip()
    m = re.search(r"分类\s*[:：]\s*([^\s<\n]+)", soup.get_text(" ", strip=True))
    return m.group(1) if m else ""


def extract_content(soup):
    # 1) 按选择器优先级命中即采用
    for sel in CONTENT_SELECTORS:
        el = soup.select_one(sel)
        if el is None:
            continue
        text = clean_text(el)
        if len(text) >= MIN_CONTENT_LEN:
            return text
    # 2) 兜底: 打分取文字最多的容器
    best, best_len = "", 0
    for el in soup.find_all(["div", "article", "section"]):
        text = clean_text(el)
        if best_len < len(text) < 30000:
            best, best_len = text, len(text)
    return best


def extract_comments(soup):
    out = []
    for sel in ["div.comment", "div.comments div.comment", "li.comment", "div.comment-body"]:
        for el in soup.select(sel):
            t = clean_text(el)
            if t and t not in out:
                out.append(t)
    return out


def parse_post(html_text, row):
    """解析一篇存档 HTML；此函数可独立测试，不依赖网络。"""
    soup = BeautifulSoup(html_text, "lxml")
    title = get_first_text(soup, TITLE_SELECTORS) or "(无标题)"
    snapshot = "{}/{}id_/{}".format(
        WAYBACK, row.get("timestamp", ""), row.get("original", "")
    )
    return {
        "title": title,
        "date": extract_date(soup, row.get("timestamp", "")),
        "category": extract_category(soup),
        "original_url": row.get("original", ""),
        "snapshot": snapshot,
        "content": extract_content(soup),
        "comments": extract_comments(soup),
    }


def _cdx_once(params, label):
    """执行单次 CDX 查询，返回行列表或 None（失败/空）。"""
    for attempt in range(1, RETRIES + 1):
        try:
            log("CDX[{}] 第 {}/{} 次查询...".format(label, attempt, RETRIES))
            resp = requests.get(
                CDX_API, params=params, headers=HEADERS, timeout=REQUEST_TIMEOUT
            )
            resp.raise_for_status()
            text = resp.text.strip()
            if not text:
                DIAGNOSTICS.append("[{}] 返回空内容（HTTP {}）".format(label, resp.status_code))
                return None
            data = resp.json()
            if not data or len(data) < 2:
                DIAGNOSTICS.append(
                    "[{}] 查询成功但无匹配快照（HTTP {}，响应 {}）".format(
                        label, resp.status_code, text[:120]
                    )
                )
                return None
            head, rows = data[0], data[1:]
            result = [dict(zip(head, r)) for r in rows]
            DIAGNOSTICS.append("[{}] 命中 {} 条记录".format(label, len(result)))
            log("CDX[{}] 返回 {} 条记录".format(label, len(result)))
            return result
        except Exception as exc:
            DIAGNOSTICS.append("[{}] 第{}次失败: {}".format(label, attempt, exc))
            log("CDX[{}] 查询失败: {}".format(label, exc))
            if attempt < RETRIES:
                time.sleep(2 ** (attempt - 1))
    return None


def fetch_cdx():
    """逐级放宽条件查询 Wayback CDX；任一命中即返回。

    老快照常被 mimetype/statuscode 过滤掉，因此按严格→宽松多套参数尝试，
    避免"其实有存档但被过滤条件误杀"。
    """
    base = {
        "output": "json",
        "fl": "timestamp,original,statuscode,mimetype,digest",
        "collapse": "urlkey",
        "limit": str(MAX_PAGES),
    }
    strategies = [
        ("严格-仅200+html", {"url": BLOG_DOMAIN + "/*", "filter": ["statuscode:200", "mimetype:text/html"]}),
        ("宽松-仅200", {"url": BLOG_DOMAIN + "/*", "filter": "statuscode:200"}),
        ("宽松-无过滤", {"url": BLOG_DOMAIN + "/*"}),
        ("裸域名+通配", {"url": "*." + BLOG_DOMAIN + "/*"}),
    ]
    for label, extra in strategies:
        params = dict(base)
        params.update(extra)
        result = _cdx_once(params, label)
        if result:
            return result
    return []


def fetch_snapshot(row):
    url = "{}/{}id_/{}".format(WAYBACK, row.get("timestamp", ""), row.get("original", ""))
    resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    return decode_html(resp.content)


def write_fulltext(posts, no_archive=False):
    lines = ["# {} 文章全文".format(BLOG_DOMAIN), ""]
    if no_archive:
        lines += [
            "> **本次没有取回文章正文。**",
            "",
            "下面是本次实际查询诊断，请据此判断是「真的没存档」还是「网络/过滤导致没查到」：",
            "",
        ]
        if DIAGNOSTICS:
            for i, d in enumerate(DIAGNOSTICS, 1):
                lines.append("{}. {}".format(i, d))
        else:
            lines.append("- 没有任何诊断记录（脚本可能未正常执行到查询步骤）。")
        lines += [
            "",
            "---",
            "",
            "自助核实的方法：",
            "",
            "1. 打开 `https://web.archive.org/cdx/search/cdx?url={}&output=json` 看是否返回快照数据。".format(BLOG_DOMAIN),
            "2. 在 Wayback Machine 首页 https://web.archive.org 手动搜 `{}`，看有无日历热力图。".format(BLOG_DOMAIN),
            "3. 换存档源（Common Crawl、国内网页时光机聚合站），或找有境外网络的朋友用本脚本代跑。",
            "",
        ]
    else:
        lines += ["> 共 {} 篇，按时间顺序排列。".format(len(posts)), ""]
        for i, p in enumerate(posts, 1):
            lines += [
                "## {}. {}".format(i, p["title"]),
                "",
                "- 日期：{}".format(p["date"] or "未知"),
            ]
            if p["category"]:
                lines.append("- 分类：{}".format(p["category"]))
            lines += [
                "- 原文：{}".format(p["original_url"]),
                "- 存档：{}".format(p["snapshot"]),
                "",
                p["content"] or "(正文为空)",
                "",
            ]
            if p["comments"]:
                lines += ["### 访客留言（部分）", ""]
                for c in p["comments"]:
                    lines.append("- {}".format(c.replace("\n", " ")))
                lines.append("")
    with open(FULLTEXT_NAME, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    log("已生成 {}".format(FULLTEXT_NAME))


def write_site(posts):
    os.makedirs(SITE_DIR, exist_ok=True)
    idx = [
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>",
        "<title>{} 文章列表</title>".format(html.escape(BLOG_DOMAIN)),
        "<style>body{font-family:sans-serif;max-width:760px;margin:40px auto;padding:0 20px;line-height:1.7}a{color:#06c}li{margin:6px 0}</style>",
        "</head><body>",
        "<h1>{} 文章列表</h1>".format(html.escape(BLOG_DOMAIN)),
        "<p>共 {} 篇，按时间排序。</p>".format(len(posts)),
        "<ol>",
    ]
    for i, p in enumerate(posts, 1):
        fn = "post_{:03d}.html".format(i)
        idx.append(
            '<li><a href="{}">{}</a> <small>{}</small></li>'.format(
                fn, html.escape(p["title"]), html.escape(p["date"])
            )
        )
        page = [
            "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>",
            "<title>{}</title>".format(html.escape(p["title"])),
            "<style>body{font-family:sans-serif;max-width:760px;margin:40px auto;padding:0 20px;line-height:1.8}pre{white-space:pre-wrap}</style>",
            "</head><body>",
            '<p><a href="index.html">← 返回列表</a></p>',
            "<h1>{}</h1>".format(html.escape(p["title"])),
            "<p><small>{} {}</small></p>".format(
                html.escape(p["date"]), html.escape(p["category"])
            ),
            "<div>{}</div>".format(html.escape(p["content"]).replace("\n", "<br>")),
            '<p><a href="{}">查看原始存档</a></p>'.format(html.escape(p["snapshot"])),
            "</body></html>",
        ]
        with open(os.path.join(SITE_DIR, fn), "w", encoding="utf-8") as f:
            f.write("\n".join(page))
    idx += ["</ol>", "</body></html>"]
    with open(os.path.join(SITE_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write("\n".join(idx))
    log("已生成静态网站 {}".format(SITE_DIR))


def main():
    log("目标博客: " + BLOG_DOMAIN)
    rows = fetch_cdx()
    if not rows:
        log("没有拿到任何 CDX 记录，生成说明文档后退出。")
        write_fulltext([], no_archive=True)
        return

    # 只保留文章页 /logs/数字.html
    post_rows = [r for r in rows if POST_PATH_RE.search(r.get("original", ""))]
    if not post_rows:
        log("CDX 有记录但没有文章页，生成说明文档后退出。")
        write_fulltext([], no_archive=True)
        return

    log("识别到 {} 个文章页，开始抓取...".format(len(post_rows)))
    posts = []
    for i, row in enumerate(post_rows, 1):
        try:
            post = parse_post(fetch_snapshot(row), row)
            posts.append(post)
            log("[{}/{}] {}".format(i, len(post_rows), post["title"][:50]))
        except Exception as exc:
            log("[{}/{}] 抓取失败 {} : {}".format(
                i, len(post_rows), row.get("original"), exc
            ))
        time.sleep(0.3)  # 轻微限速，避免给档案站压力

    posts.sort(key=lambda p: (p["date"], p["original_url"]))
    if not posts:
        log("文章页全部抓取失败，生成说明文档后退出。")
        write_fulltext([], no_archive=True)
        return

    with open("posts.json", "w", encoding="utf-8") as f:
        json.dump(posts, f, ensure_ascii=False, indent=2)
    log("已生成 posts.json")
    write_fulltext(posts)
    try:
        write_site(posts)
    except Exception as exc:
        log("静态网站生成失败(不影响全文): {}".format(exc))

    log("完成！共恢复 {} 篇文章。".format(len(posts)))


if __name__ == "__main__":
    main()
