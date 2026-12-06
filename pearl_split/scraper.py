"""Scraper for ntminerpool.com Pearl (PRL) dashboard and payment records."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlparse

import json
import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BASE_URL = "https://www.ntminerpool.com"

HASHRATE_VAL_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([KMGTP]?H/s)", re.IGNORECASE)
HASHRATE_UNIT_TO_THS = {
    "H/S": 1e-12,
    "KH/S": 1e-9,
    "MH/S": 1e-6,
    "GH/S": 1e-3,
    "TH/S": 1.0,
    "PH/S": 1e3,
}


def parse_hashrate_ths(text: str) -> float:
    """Parse a hashrate display string (e.g. '175.09 TH/s') into numeric TH/s."""
    if not text:
        return 0.0
    m = HASHRATE_VAL_RE.search(text)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2).upper()
    return val * HASHRATE_UNIT_TO_THS.get(unit, 1.0)


def format_hashrate_ths(ths: float) -> str:
    """Format numeric TH/s into a clean human-readable string."""
    if ths <= 0:
        return "0.00 TH/s"
    if ths >= 1000.0:
        return f"{ths / 1000.0:.2f} PH/s"
    if ths < 1.0:
        return f"{ths * 1000.0:.2f} GH/s"
    return f"{ths:.2f} TH/s"
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


@dataclass
class WorkerReading:
    """Single miner row scraped from the pool dashboard."""

    name: str
    current_hashrate: str
    avg_1h_hashrate: str
    avg_6h_hashrate: str
    avg_24h_hashrate: str
    shares: int
    last_seen_text: str
    status: str = "online"  # "online" | "offline"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PaymentRecord:
    """Pool payout entry from /prl/payments."""

    paid_at: str
    amount_prl: float
    tx_hash: str
    explorer_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BlockRewardRecord:
    """Recent block reward row from pool dashboard bottom table."""

    found_at: str
    height: int
    difficulty: str
    block_reward_prl: float
    earned_prl: float
    status: str = ""
    luck_text: str = ""
    luck_pct: float | None = None
    bonus_prl: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PoolDashboardData:
    """Parsed pool dashboard snapshot for a wallet address."""

    wallet: str
    fetched_at: str
    online_count: int = 0
    offline_count: int = 0
    live_hashrate: str = "--"
    avg_24h_hashrate: str = "--"
    prl_price_cny: float | None = None
    est_daily_prl: float = 0.0
    est_daily_bonus_prl: float = 0.0
    payout_threshold_prl: float = 5.0
    unpaid_prl: float = 0.0
    immature_prl: float = 0.0
    reward_24h_prl: float = 0.0
    total_paid_prl: float = 0.0
    pool_luck_24h_pct: float | None = None
    pool_luck_7d_pct: float | None = None
    pool_luck_30d_pct: float | None = None
    workers: list[WorkerReading] = field(default_factory=list)
    payments: list[PaymentRecord] = field(default_factory=list)
    block_rewards: list[BlockRewardRecord] = field(default_factory=list)
    hashrate_history: list[dict[str, Any]] = field(default_factory=list)
    income_history: list[dict[str, Any]] = field(default_factory=list)
    block_history_daily: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["workers"] = [w.to_dict() for w in self.workers]
        data["payments"] = [p.to_dict() for p in self.payments]
        data["block_rewards"] = [b.to_dict() for b in self.block_rewards]
        return data


def extract_wallet_address(raw_input: str) -> str:
    """Extract a PRL wallet address from either a raw address or a pool URL."""
    text = (raw_input or "").strip()
    if not text:
        raise ValueError("钱包地址不能为空")

    if text.startswith(("http://", "https://")) or "back=" in text:
        if not text.startswith(("http://", "https://")):
            text = "https://placeholder.local/?" + text.lstrip("?")
        parsed = urlparse(text)
        qs = parse_qs(parsed.query)
        back_vals = qs.get("back") or []
        if back_vals and back_vals[0].strip():
            addr = back_vals[0].strip()
        else:
            m = re.search(r"back=([a-zA-Z0-9]+)", text)
            if not m:
                raise ValueError("无法从链接中识别 back= 钱包地址")
            addr = m.group(1)
    else:
        addr = text

    if not re.fullmatch(r"[a-zA-Z0-9]{20,128}", addr):
        raise ValueError(f"钱包地址格式看起来不正确: {addr}")
    return addr


def _parse_first_float(text: str, default: float = 0.0) -> float:
    m = re.search(r"[-+]?\d+(?:\.\d+)?", (text or "").replace(",", ""))
    return float(m.group(0)) if m else default


def parse_earned_and_bonus(text: str) -> tuple[float, float]:
    """Extract earned PRL (total including bonus) and optional activity bonus PRL."""
    clean = (text or "").strip()
    earned = _parse_first_float(clean, 0.0)
    m_bonus = re.search(r"含\s*([0-9]+(?:\.[0-9]+)?)\s*PRL", clean, re.IGNORECASE)
    bonus = float(m_bonus.group(1)) if m_bonus else 0.0
    return earned, bonus


def repair_block_reward_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Fix cached block_reward rows previously shifted by ntminerpool's 7-column redesign."""
    row = dict(entry)
    status_str = str(row.get("status") or "")
    if "PRL" in status_str:
        luck_pct = float(row.get("block_reward_prl") or 0.0)
        real_block_reward = float(row.get("earned_prl") or 0.0)
        real_earned, real_bonus = parse_earned_and_bonus(status_str)
        row["luck_pct"] = luck_pct if luck_pct > 0 else None
        row["luck_text"] = f"{luck_pct:.2f} %" if luck_pct > 0 else ""
        row["block_reward_prl"] = real_block_reward
        row["earned_prl"] = real_earned
        row["bonus_prl"] = real_bonus
        row["status"] = "已确认"
    else:
        row.setdefault("luck_text", "")
        row.setdefault("luck_pct", None)
        row.setdefault("bonus_prl", 0.0)
    return row


def _table_headers(table: Any) -> list[str]:
    return [th.get_text(" ", strip=True) for th in table.select("thead th")]


def _is_block_reward_table(table: Any) -> bool:
    headers_joined = " ".join(_table_headers(table))
    return any(k in headers_joined for k in ("发现时间", "区块奖励", "幸运值"))


def _parse_worker_rows(soup: BeautifulSoup, status: str) -> list[WorkerReading]:
    """Extract worker rows from a dashboard HTML document."""
    workers: list[WorkerReading] = []
    # Find the worker list table inside the .online section containing .wk_tabs
    target_table = None
    for box in soup.select(".online"):
        if box.select_one(".wk_tabs"):
            target_table = box.select_one("table.hTNNTI")
            break
    if target_table is None:
        for cand in soup.select("table.hTNNTI"):
            if not _is_block_reward_table(cand):
                target_table = cand
                break
    if target_table is None:
        return workers

    for tr in target_table.select("tbody tr"):
        tds = tr.find_all("td")
        if len(tds) < 7:
            continue
        if tds[0].has_attr("colspan"):
            continue
        name = tds[0].get_text(strip=True)
        if not name or re.match(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}", name):
            continue
        shares_raw = tds[5].get_text(strip=True).replace(",", "")
        try:
            shares = int(float(shares_raw))
        except ValueError:
            shares = 0
        workers.append(
            WorkerReading(
                name=name,
                current_hashrate=tds[1].get_text(strip=True),
                avg_1h_hashrate=tds[2].get_text(strip=True),
                avg_6h_hashrate=tds[3].get_text(strip=True),
                avg_24h_hashrate=tds[4].get_text(strip=True),
                shares=shares,
                last_seen_text=tds[6].get_text(strip=True),
                status=status,
            )
        )
    return workers


def _extract_max_page(soup: BeautifulSoup) -> int:
    """Detect the maximum page number from pagination links, if any."""
    max_page = 1
    for a in soup.select(".online a[href*='page=']"):
        if "wk_tab" in (a.get("class") or []):
            continue
        href = a.get("href", "")
        m = re.search(r"[?&]page=(\d+)", href)
        if m:
            max_page = max(max_page, int(m.group(1)))
    return max_page


def _parse_block_rewards(soup: BeautifulSoup) -> list[BlockRewardRecord]:
    """Parse the bottom '最近的区块奖励' table (supports both 6-col legacy & 7-col redesigned)."""
    target_table = None
    for box in soup.select(".online"):
        if box.select_one(".wk_tabs"):
            continue
        h2 = box.find("h2")
        tb = box.select_one("table.hTNNTI") or box.select_one("table")
        if tb is not None and ((h2 and ("区块奖励" in h2.get_text() or "奖励" in h2.get_text())) or _is_block_reward_table(tb)):
            target_table = tb
            break
    if target_table is None:
        return []

    headers = _table_headers(target_table)
    col_map: dict[str, int] = {}
    for idx, h_txt in enumerate(headers):
        if "发现时间" in h_txt or "时间" in h_txt:
            col_map.setdefault("found_at", idx)
        elif "高度" in h_txt:
            col_map.setdefault("height", idx)
        elif "难度" in h_txt:
            col_map.setdefault("difficulty", idx)
        elif "幸运值" in h_txt:
            col_map.setdefault("luck", idx)
        elif "区块奖励" in h_txt:
            col_map.setdefault("block_reward", idx)
        elif "您的奖励" in h_txt or "获得奖励" in h_txt:
            col_map.setdefault("earned", idx)
        elif "状态" in h_txt:
            col_map.setdefault("status", idx)

    rows: list[BlockRewardRecord] = []
    for tr in target_table.select("tbody tr"):
        tds = tr.find_all("td")
        if len(tds) < 6 or tds[0].has_attr("colspan"):
            continue

        if col_map:
            i_found = col_map.get("found_at", 0)
            i_height = col_map.get("height", 1)
            i_diff = col_map.get("difficulty", 2)
            i_luck = col_map.get("luck")
            has_luck = i_luck is not None and i_luck < len(tds)
            i_br = col_map.get("block_reward", 4 if has_luck else 3)
            i_earned = col_map.get("earned", 5 if has_luck else 4)
            i_status = col_map.get("status", 6 if has_luck else 5)
        else:
            is_seven_col = len(tds) >= 7 and "%" in tds[3].get_text(" ", strip=True)
            i_found, i_height, i_diff = 0, 1, 2
            i_luck = 3 if is_seven_col else None
            i_br, i_earned, i_status = (4, 5, 6) if is_seven_col else (3, 4, 5)

        if max(i_found, i_height, i_diff, i_br, i_earned, i_status) >= len(tds):
            continue

        found_at = tds[i_found].get_text(strip=True)
        if not found_at:
            continue
        height_raw = tds[i_height].get_text(strip=True).replace(",", "")
        try:
            height = int(float(height_raw))
        except ValueError:
            height = 0
        difficulty = tds[i_diff].get_text(strip=True)
        luck_text = tds[i_luck].get_text(" ", strip=True) if i_luck is not None else ""
        luck_pct = _parse_first_float(luck_text, 0.0) if luck_text and "%" in luck_text else None
        block_reward_prl = _parse_first_float(tds[i_br].get_text(" ", strip=True), 0.0)
        earned_prl, bonus_prl = parse_earned_and_bonus(tds[i_earned].get_text(" ", strip=True))
        status = tds[i_status].get_text(" ", strip=True)
        rows.append(
            BlockRewardRecord(
                found_at=found_at,
                height=height,
                difficulty=difficulty,
                block_reward_prl=block_reward_prl,
                earned_prl=earned_prl,
                status=status,
                luck_text=luck_text,
                luck_pct=luck_pct,
                bonus_prl=bonus_prl,
            )
        )
    return rows


def _parse_pool_luck_summary(soup: BeautifulSoup) -> tuple[float | None, float | None, float | None]:
    """Parse 24h / 7d / 30d average pool luck percentages from the '历史区块统计' box."""
    for box in soup.select(".online"):
        txt = box.get_text(" ", strip=True)
        if "历史区块统计" not in txt and "平均幸运值" not in txt:
            continue
        m24 = re.search(r"24小时\s*([0-9]+(?:\.[0-9]+)?)\s*%", txt)
        m7 = re.search(r"7天\s*([0-9]+(?:\.[0-9]+)?)\s*%", txt)
        m30 = re.search(r"30天\s*([0-9]+(?:\.[0-9]+)?)\s*%", txt)
        return (
            float(m24.group(1)) if m24 else None,
            float(m7.group(1)) if m7 else None,
            float(m30.group(1)) if m30 else None,
        )
    return None, None, None


def _parse_embedded_charts(
    html: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse embedded JS arrays (hashrate history, payout history, 30d block luck)."""
    hash_hist: list[dict[str, Any]] = []
    income_hist: list[dict[str, Any]] = []
    block_hist: list[dict[str, Any]] = []

    try:
        m_ts = re.search(r"var\s+timestamps\s*=\s*(\[[^\]]*\])", html)
        m_vals = re.search(r"var\s+rawValues\s*=\s*(\[[^\]]*\])", html)
        if m_ts and m_vals:
            ts_list = json.loads(m_ts.group(1))
            val_list = json.loads(m_vals.group(1))
            for ts, val in zip(ts_list[-120:], val_list[-120:]):
                hash_hist.append({"ts": int(ts), "hashrate_ths": round(float(val) / 1e12, 4)})
    except Exception:
        hash_hist = []

    try:
        m_pts = re.search(r"var\s+payTs\s*=\s*(\[[^\]]*\])", html)
        m_praw = re.search(r"var\s+payRaw\s*=\s*(\[[^\]]*\])", html)
        if m_pts and m_praw:
            pts_list = json.loads(m_pts.group(1))
            praw_list = json.loads(m_praw.group(1))
            for ts, val in zip(pts_list[-60:], praw_list[-60:]):
                income_hist.append({"ts": int(ts), "amount_prl": round(float(val), 6)})
    except Exception:
        income_hist = []

    try:
        m_blk = re.search(r"var\s+blockData\s*=\s*(\[.*?\]);", html, re.DOTALL)
        if m_blk:
            blk_list = json.loads(m_blk.group(1))
            for item in blk_list[-35:]:
                if not isinstance(item, dict):
                    continue
                block_hist.append(
                    {
                        "date": int(item.get("date") or 0),
                        "label": str(item.get("label") or ""),
                        "effort_pct": round(float(item.get("effort") or 0.0) * 100.0, 2),
                        "blocks": int(item.get("block") or 0) + int(item.get("solo") or 0),
                        "orphans": int(item.get("orphan") or 0),
                    }
                )
    except Exception:
        block_hist = []

    return hash_hist, income_hist, block_hist


def parse_dashboard_html(html: str, wallet: str, fetched_at: str | None = None) -> tuple[PoolDashboardData, int]:
    """Parse a single dashboard HTML response into overview stats, workers, and max_page."""
    soup = BeautifulSoup(html, "html.parser")
    now_str = fetched_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    result = PoolDashboardData(wallet=wallet, fetched_at=now_str)

    # Banner summary: "4 部矿机正在挖 PRL ，实时算力 537.79 TH/s ， 24小时平均算力 371.23 TH/s 。"
    banner_nodes = soup.select(".emUnAR span") or soup.select(".Content span")
    banner_text = " ".join(s.get_text(" ", strip=True) for s in banner_nodes) or soup.get_text(" ", strip=True)
    m_live = re.search(r"实时算力\s*([0-9.]+\s*[A-Za-z/]+)", banner_text)
    if m_live:
        result.live_hashrate = m_live.group(1).strip()
    m_avg = re.search(r"24小时平均算力\s*([0-9.]+\s*[A-Za-z/]+)", banner_text)
    if m_avg:
        result.avg_24h_hashrate = m_avg.group(1).strip()

    # Price badge & payout threshold
    for el in soup.select(".eth_b"):
        txt = el.get_text(" ", strip=True)
        if "支付阈值" in txt:
            m_thresh = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*PRL", txt)
            if m_thresh:
                result.payout_threshold_prl = float(m_thresh.group(1))
        elif "PRL 价格" in txt or "价格" in txt:
            m_price = re.search(r"([0-9]+(?:\.[0-9]+)?)", txt)
            if m_price:
                result.prl_price_cny = float(m_price.group(1))

    # Overview cards (.gHXKsE)
    for card in soup.select(".gHXKsE"):
        h3 = card.find("h3")
        if not h3:
            continue
        title = h3.get_text(strip=True)
        val_el = card.select_one(".iSSiSGn")
        val_text = val_el.get_text(" ", strip=True) if val_el else ""

        if "在线/离线矿机" in title:
            nums = re.findall(r"\d+", val_text)
            if len(nums) >= 2:
                result.online_count = int(nums[0])
                result.offline_count = int(nums[1])
        elif "预估每日收益" in title:
            nums = re.findall(r"([0-9]+(?:\.[0-9]+)?)\s*PRL", val_text)
            if len(nums) >= 1:
                result.est_daily_prl = float(nums[0])
            if len(nums) >= 2:
                result.est_daily_bonus_prl = float(nums[1])
        elif "未支付余额" in title:
            m_unpaid = re.search(r"([0-9.]+)\s*PRL", val_text)
            if m_unpaid:
                result.unpaid_prl = float(m_unpaid.group(1))
            m_imm = re.search(r"\(([0-9.]+)\s*个?待成熟", val_text)
            if m_imm:
                result.immature_prl = float(m_imm.group(1))
        elif "最近24小时奖励" in title or "已支付总额" in title:
            nums = re.findall(r"([0-9.]+)\s*PRL", val_text)
            if len(nums) >= 1:
                result.reward_24h_prl = float(nums[0])
            if len(nums) >= 2:
                result.total_paid_prl = float(nums[1])

    # Tab counts fallback
    for tab in soup.select(".wk_tab"):
        tab_txt = tab.get_text(strip=True)
        m_on = re.search(r"在线矿机\((\d+)\)", tab_txt)
        m_off = re.search(r"离线矿机\((\d+)\)", tab_txt)
        if m_on:
            result.online_count = int(m_on.group(1))
        if m_off:
            result.offline_count = int(m_off.group(1))

    result.workers = _parse_worker_rows(soup, status="online")
    result.block_rewards = _parse_block_rewards(soup)
    l24, l7, l30 = _parse_pool_luck_summary(soup)
    result.pool_luck_24h_pct = l24
    result.pool_luck_7d_pct = l7
    result.pool_luck_30d_pct = l30
    hash_h, inc_h, blk_h = _parse_embedded_charts(html)
    result.hashrate_history = hash_h
    result.income_history = inc_h
    result.block_history_daily = blk_h
    max_page = _extract_max_page(soup)
    return result, max_page


def parse_payments_html(html: str) -> list[PaymentRecord]:
    """Parse /prl/payments HTML table."""
    soup = BeautifulSoup(html, "html.parser")
    records: list[PaymentRecord] = []
    table = soup.select_one("table.hTNNTI")
    if not table:
        return records

    for tr in table.select("tbody tr"):
        tds = tr.find_all("td")
        if len(tds) < 3 or tds[0].has_attr("colspan"):
            continue
        paid_at = tds[0].get_text(strip=True)
        amount_prl = _parse_first_float(tds[1].get_text(" ", strip=True), 0.0)
        a_tag = tds[2].find("a")
        tx_hash = a_tag.get_text(strip=True) if a_tag else tds[2].get_text(strip=True)
        explorer_url = a_tag.get("href", "") if a_tag else ""
        if paid_at:
            records.append(
                PaymentRecord(
                    paid_at=paid_at,
                    amount_prl=amount_prl,
                    tx_hash=tx_hash,
                    explorer_url=explorer_url,
                )
            )
    return records


class PoolScraper:
    """HTTP client for fetching live miner stats and payment history."""

    def __init__(self, timeout: int = 15) -> None:
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        retry = Retry(
            total=2,
            backoff_factor=0.35,
            status_forcelist=(500, 502, 503, 504),
            allowed_methods=frozenset(["GET"]),
        )
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def _get(self, url: str) -> str:
        resp = self.session.get(url, timeout=self.timeout)
        resp.raise_for_status()
        resp.encoding = resp.apparent_encoding or "utf-8"
        return resp.text

    def fetch_dashboard(self, wallet: str, include_payments: bool = True) -> PoolDashboardData:
        """Fetch all online workers (all pages), offline if non-empty, and optional payments."""
        wallet = extract_wallet_address(wallet)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        first_url = f"{BASE_URL}/prl?back={wallet}&status=online&page=1&keyword="
        html = self._get(first_url)
        data, max_page = parse_dashboard_html(html, wallet=wallet, fetched_at=now_str)

        seen_names = {w.name for w in data.workers}
        # Fetch remaining pages if paginated
        for page in range(2, min(max_page + 1, 25)):
            page_url = f"{BASE_URL}/prl?back={wallet}&status=online&page={page}&keyword="
            page_html = self._get(page_url)
            soup = BeautifulSoup(page_html, "html.parser")
            page_workers = _parse_worker_rows(soup, status="online")
            new_added = 0
            for w in page_workers:
                if w.name not in seen_names:
                    seen_names.add(w.name)
                    data.workers.append(w)
                    new_added += 1
            if new_added == 0:
                break

        # If pool ever reports offline_count > 0 on the offline tab, fetch it too
        if data.offline_count > 0:
            off_url = f"{BASE_URL}/prl?back={wallet}&status=offline&page=1&keyword="
            off_html = self._get(off_url)
            off_soup = BeautifulSoup(off_html, "html.parser")
            for w in _parse_worker_rows(off_soup, status="offline"):
                if w.name not in seen_names:
                    seen_names.add(w.name)
                    data.workers.append(w)

        if include_payments:
            try:
                pay_url = f"{BASE_URL}/prl/payments?back={wallet}"
                pay_html = self._get(pay_url)
                data.payments = parse_payments_html(pay_html)
            except Exception:
                # Payments tab is supplementary; do not fail worker fetch if it hiccups
                data.payments = []

        return data
