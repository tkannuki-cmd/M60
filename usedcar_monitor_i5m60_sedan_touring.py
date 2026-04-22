#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""中古車モニター（Goo-net / CarSensor）

狙い：検索結果ページを定期取得し、条件一致の新着をメール通知。
対応車種：BMW i5 M60（セダン/ツーリング両方）

実装方針：DOM(CSSクラス)に強く依存せず、ページ本文に現れる“ラベル文言”
          （例：支払総額/車両本体価格/年式/走行距離）を正規表現で抽出。

注意：対象サイトの利用規約・robots.txtに従い、低頻度（例：1日1〜2回）で運用してください。
"""

import os
import re
import json
import time
import hashlib
import smtplib
from dataclasses import dataclass
from email.mime.text import MIMEText
from typing import List, Optional

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright


# ----------------------------
# 設定（ここだけ編集しやすく）
# ----------------------------

# 監視対象URL（ブラウザで検索条件を作った結果URLを貼るのが最も確実）
SOURCES = {
    # Goo-net: i5 M60 xDrive 検索結果（例）
    "goo": "https://www.goo-net.com/usedcar/brand-BMW/car-i5/grade-23-20151534/",
    # CarSensor: freeword検索（例）
    "carsensor": "https://www.carsensor.net/usedcar/freeword/BMW+i5+M60/index.html",
}

# 条件（例）
MAX_TOTAL_PRICE_YEN = 7_000_000   # 支払総額 上限（円）
MAX_MILEAGE_KM = 10_000          # 走行距離 上限（km）
MIN_YEAR = 2024                  # 年式 下限

# 通知（SMTP）
SMTP_HOST = os.getenv("SMTP_HOST", "mail35.onamae.ne.jp")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
EMAIL_FROM = os.getenv("EMAIL_FROM", "copilot@t4capital.co.jp")
EMAIL_TO = os.getenv("EMAIL_TO", "copilot@t4capital.co.jp")
EMAIL_PASSWORD = os.getenv("EMAIL_PASSWORD", "")  # 環境変数 EMAIL_PASSWORD に設定

# 重複通知防止
SEEN_FILE = os.getenv("SEEN_FILE", "seen_usedcars.json")

# アクセス
TIMEOUT_SEC = 25
USER_AGENT = "Mozilla/5.0 (compatible; UsedCarMonitor/1.1; +https://example.local)"


@dataclass
class Listing:
    source: str
    title: str
    total_price_yen: Optional[int]
    body_price_yen: Optional[int]
    year: Optional[int]
    mileage_km: Optional[int]
    url: str

    def key(self) -> str:
        raw = f"{self.source}|{self.title}|{self.total_price_yen}|{self.mileage_km}|{self.url}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ----------------------------
# 変換ユーティリティ
# ----------------------------

def _to_int(s: str) -> Optional[int]:
    try:
        return int(s)
    except Exception:
        return None


def parse_man_yen_to_yen(text: str) -> Optional[int]:
    """例: '677.5' 万円 -> 6,775,000円"""
    t = text.strip().replace(",", "")
    try:
        v = float(t)
        return int(round(v * 10_000))
    except Exception:
        return None


def parse_yen(text: str) -> Optional[int]:
    """例: '￥5,699,060' -> 5,699,060"""
    t = text.replace("￥", "").replace(",", "").strip()
    return _to_int(t)


def parse_mileage(text: str) -> Optional[int]:
    """例: '0.3万km'->3000, '1万km'->10000, '2364 km'->2364"""
    t = text.strip().replace(" ", "")
    if t.endswith("万km"):
        num = t[:-3]
        try:
            return int(float(num) * 10_000)
        except Exception:
            return None
    if t.endswith("km"):
        num = t[:-2].replace(",", "")
        return _to_int(num)
    return None


# ----------------------------
# I/O
# ----------------------------

def fetch_text(url: str) -> str:
    """Playwright でJSレンダリング後のテキストを取得する。"""
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(user_agent=USER_AGENT)
            page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT_SEC * 1000)
            # SPAの後続描画を少し待つ（networkidle待機はサイトによって終わらないことがある）
            page.wait_for_timeout(2500)
            html = page.content()
        finally:
            browser.close()
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text("\n", strip=True)
    text = text.replace("\u3000", " ")
    text = re.sub(r"\n{2,}", "\n", text)
    return text


def send_mail(subject: str, body: str) -> None:
    if not (EMAIL_FROM and EMAIL_TO and EMAIL_PASSWORD):
        raise RuntimeError("EMAIL_FROM/EMAIL_TO/EMAIL_PASSWORD が未設定です")
    msg = MIMEText(body, _charset="utf-8")
    msg["Subject"] = subject
    msg["From"] = EMAIL_FROM
    msg["To"] = EMAIL_TO
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT) as smtp:
        smtp.login(EMAIL_FROM, EMAIL_PASSWORD)
        smtp.send_message(msg)


def load_seen() -> set:
    if os.path.exists(SEEN_FILE):
        try:
            with open(SEEN_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except Exception:
            return set()
    return set()


def save_seen(seen: set) -> None:
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(list(seen)), f, ensure_ascii=False, indent=2)


# ----------------------------
# サイト別パーサ（ラベル文言ベース）
# ----------------------------

def parse_goo(text: str, url: str) -> List[Listing]:
    # Playwright取得後の構造（各フィールドが別行）:
    #   ｉ５ / <タイトル> / 支払総額 / (税込) / 742.3 / 万円
    #   車両本体価格 / (税込) / 728 / 万円 / ...
    #   年式 / 2024年 / 走行距離 / 1.4万km
    pattern = re.compile(
        r"ｉ５\n([^\n]+)\n"
        r"支払総額\n\(税込\)\n([0-9.]+)\n万円\n"
        r"車両本体価格\n\(税込\)\n([0-9.]+)\n万円\n"
        r"(?:.*?\n)*?"
        r"年式\n(20[0-9]{2})年\n"
        r"走行距離\n([0-9.]+万km|[0-9,]+km)\n",
        re.S,
    )
    listings: List[Listing] = []
    for m in pattern.finditer(text):
        title = m.group(1).strip()
        total = parse_man_yen_to_yen(m.group(2))
        body = parse_man_yen_to_yen(m.group(3))
        year = _to_int(m.group(4))
        mileage = parse_mileage(m.group(5))
        listings.append(Listing("goo", title, total, body, year, mileage, url))
    return listings


def parse_carsensor(text: str, url: str) -> List[Listing]:
    pattern = re.compile(
        r"支払総額\s*([0-9.]+)\s*万円.*?"
        r"車両本体価格\s*([0-9.]+)\s*万円.*?"
        r"年式\s*([0-9]{4})\s*\(R[0-9]{2}\).*?"
        r"走行距離\s*([0-9.]+)\s*万km",
        re.S,
    )
    listings: List[Listing] = []
    for m in pattern.finditer(text):
        total = parse_man_yen_to_yen(m.group(1))
        body = parse_man_yen_to_yen(m.group(2))
        year = _to_int(m.group(3))
        mileage = parse_mileage(m.group(4) + "万km")
        ctx = text[max(0, m.start() - 450):m.start()]
        lines = [ln.strip() for ln in ctx.split("\n") if ln.strip()]
        title = None
        for ln in reversed(lines):
            if ("i5" in ln or "ｉ５" in ln) and ("ＢＭＷ" in ln or "BMW" in ln):
                title = ln
                break
        title = title or (lines[-1] if lines else "(unknown)")
        listings.append(Listing("carsensor", title, total, body, year, mileage, url))
    return listings


def parse_bmw_usedcarfinder(text: str, url: str) -> List[Listing]:
    blocks = text.split("車両の詳細を表示")
    listings: List[Listing] = []
    for blk in blocks:
        if "お支払総額" not in blk:
            continue
        first_line = blk.strip().split("\n")[0] if blk.strip() else "(unknown)"
        m_total = re.search(r"お支払総額（消費税込\)\s*￥([0-9,]+)", blk)
        total = parse_yen("￥" + m_total.group(1)) if m_total else None
        m_body = re.search(r"車両価格:\s*￥([0-9,]+)", blk)
        body = parse_yen("￥" + m_body.group(1)) if m_body else None
        m_year = re.search(r"\((20[0-9]{2})\)", blk)
        year = _to_int(m_year.group(1)) if m_year else None
        m_mileage = re.search(r"走行距離\s*([0-9,]+)\s*km", blk)
        mileage = parse_mileage(m_mileage.group(1) + "km") if m_mileage else None
        listings.append(Listing("bmw", first_line, total, body, year, mileage, url))
    return listings


PARSERS = {
    "goo": parse_goo,
    "carsensor": parse_carsensor,
}


# ----------------------------
# フィルタ（i5 M60：セダン/ツーリング両方）
# ----------------------------

def matches_criteria(x: Listing) -> bool:
    if x.total_price_yen is not None and x.total_price_yen > MAX_TOTAL_PRICE_YEN:
        return False
    if x.mileage_km is not None and x.mileage_km > MAX_MILEAGE_KM:
        return False
    if x.year is not None and x.year < MIN_YEAR:
        return False



    title = x.title

    # Goo-net は検索URL自体が i5 M60 専用ページのためタイトルチェック不要
    if x.source != "goo":
        # i5を含む（セダン/ツーリング）
        if ("i5" not in title) and ("ｉ５" not in title) and ("i5ツーリング" not in title) and ("touring" not in title.lower()):
            return False
        # M60を含む（全角/半角の揺れに対応）
        if ("M60" not in title) and ("Ｍ６０" not in title) and ("Ｍ60" not in title):
            return False
    return True


# ----------------------------
# メイン
# ----------------------------

def main():
    seen = load_seen()
    hits: List[Listing] = []

    for source, url in SOURCES.items():
        try:
            text = fetch_text(url)
            listings = PARSERS[source](text, url)

            for it in listings:
                k = it.key()
                if k in seen:
                    continue
                if matches_criteria(it):
                    hits.append(it)
                    seen.add(k)

            time.sleep(2)  # polite

        except Exception as e:
            print(f"[{source}] error: {e}")

    if hits:
        lines = []
        for h in hits:
            lines.append(
                f"[{h.source}] {h.title}\n"
                f"  支払総額: {h.total_price_yen:,} 円 / 本体: {h.body_price_yen:,} 円\n"
                f"  年式: {h.year} / 走行: {h.mileage_km:,} km\n"
                f"  URL: {h.url}\n"
            )
        body = "\n".join(lines)
        send_mail("中古車アラート: BMW i5 M60（セダン/ツーリング）", body)
        print("Sent mail:\n", body)

    save_seen(seen)


if __name__ == "__main__":
    main()
