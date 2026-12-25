"""用量面板的 GitHub 部分：Actions 消耗、每月免费额度还剩多少，以及 Pages 部署了多少次。

登录：借用本机 GitHub CLI（gh）的登录，令牌只在内存里用，不另外保存。读账单要 `user` 权限，gh 默认没有，
      在面板里点一次授权（gh auth refresh -s user）；没授权时 Pages 部分照样能看。
额度：GitHub 现在按金额给 Actions 免费额度（Free 每月 12 美元、Pro 每月 18 美元），不再是固定分钟数。
      https://docs.github.com/en/billing/reference/product-usage-included
消耗：账单接口给每天、每个仓库、每种机器用了多少。公开仓库用标准机器免费，不占额度，
      GitHub 自带的 Pages 部署和 Dependabot 在私有仓库里也免费，但同样记在账单里。
      所以「占额度的消耗」= 私有仓库的部分 − 这些自带任务的分钟数（从运行记录里数，每个任务不满 1 分钟按 1 分钟）。
      2026-12-25 和 GitHub 网页核对：总额一致，占额度的少算约 5 美分。
      推测是本月从私有改成公开的仓库：接口只给现在的状态，查不到它当时是私有的。
Pages：GitHub 不收费、也不提供流量数据，能数的只有部署次数（环境名 github-pages 的部署记录）。
      只查这段时间推送过的仓库；没有新推送、单纯重跑的部署数不到。
"""
from __future__ import annotations

import calendar
import json
import math
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__

API = "https://api.github.com"
BILLING_URL = "https://github.com/settings/billing"
USAGE_URL = "https://github.com/settings/billing/usage"
CLI_URL = "https://cli.github.com/"
CACHE_SEC = 300

# 套餐 → 每月 Actions 计算额度（美元）、Actions 存储（GB）、Git LFS 存储（GB）
PLANS = {"free": ("Free", 12.0, 0.5, 10.0), "pro": ("Pro", 18.0, 2.0, 10.0)}
PAGES_BUILDS_PER_HOUR = 10  # 每个站点每小时，软限制

DEPLOY_QUERY = """query($after: String) { viewer { repositories(first: 50, after: $after, ownerAffiliations: OWNER,
  orderBy: {field: PUSHED_AT, direction: DESC}) { pageInfo { hasNextPage endCursor } nodes { name pushedAt
  deployments(environments: ["github-pages"], first: 100, orderBy: {field: CREATED_AT, direction: DESC}) {
  nodes { createdAt } } } } } }"""

FREE_WORKFLOWS = ("dynamic/pages/", "dynamic/dependabot/")  # 私有仓库里也不占额度的自带任务

_cache: dict = {}
_run_minutes: dict[tuple, float] = {}  # (运行编号, 第几次重跑) → 分钟；跑完的不会再变，不用重复查
_lock = threading.Lock()


# ------------------------------------------------------------------ 登录（GitHub CLI）
def gh_path() -> str:
    found = shutil.which("gh")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles", ""), os.environ.get("LOCALAPPDATA", "") + r"\Programs"):
        p = Path(base) / "GitHub CLI" / "gh.exe"
        if p.exists():
            return str(p)
    return ""


def _token() -> str:
    r = subprocess.run([gh_path(), "auth", "token", "-h", "github.com"], capture_output=True, text=True, timeout=15)
    return r.stdout.strip() if r.returncode == 0 else ""


def login() -> dict:
    """开一个命令行窗口跑 gh 授权（验证码已复制到剪贴板，按回车会打开浏览器），完成后窗口自己关掉。"""
    exe = gh_path()
    if not exe:
        return {"ok": False, "error": f"没找到 GitHub CLI，请先安装：{CLI_URL}"}
    _cache.clear()
    args = (["auth", "refresh", "-h", "github.com", "-s", "user", "-c"] if _token() else
            ["auth", "login", "-h", "github.com", "-s", "user", "-p", "https", "-w", "-c"])
    subprocess.Popen([exe, *args], creationflags=subprocess.CREATE_NEW_CONSOLE)
    return {"ok": True}


# ------------------------------------------------------------------ 接口
def _call(token: str, path: str, body: dict | None = None) -> tuple[object, dict]:
    req = urllib.request.Request(API + path, data=json.dumps(body).encode() if body is not None else None, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "Content-Type": "application/json", "User-Agent": f"MyAIBot/{__version__}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r), dict((k.lower(), v) for k, v in r.headers.items())


def _private_repos(token: str) -> set[str]:
    names: set[str] = set()
    for page in range(1, 51):
        rows, _ = _call(token, f"/user/repos?affiliation=owner&visibility=private&per_page=100&page={page}")
        names.update(r["name"].lower() for r in rows)
        if len(rows) < 100:
            break
    return names


def _free_minutes(token: str, owner: str, repo: str, month0: datetime) -> float:
    """这个私有仓库本月有多少分钟是不占额度的自带任务（Pages 部署、Dependabot）。"""
    since = (month0 - timedelta(days=1)).strftime("%Y-%m-%d")
    total = 0.0
    for page in range(1, 11):
        data, _ = _call(token, f"/repos/{owner}/{repo}/actions/runs?event=dynamic&created=%3E%3D{since}&per_page=100&page={page}")
        for run in data["workflow_runs"]:
            if not run["path"].startswith(FREE_WORKFLOWS):
                continue
            key = (run["id"], run["run_attempt"], month0)
            if key not in _run_minutes:
                jobs, _ = _call(token, f"/repos/{owner}/{repo}/actions/runs/{run['id']}/jobs?filter=all&per_page=100")
                minutes = sum(_job_minutes(j) for j in jobs["jobs"] if j["started_at"] and _time(j["started_at"]) >= month0)
                if run["status"] != "completed":
                    total += minutes
                    continue
                _run_minutes[key] = minutes
            total += _run_minutes[key]
        if len(data["workflow_runs"]) < 100:
            break
    return total


def _job_minutes(job: dict) -> float:
    if not job["completed_at"] or job["conclusion"] == "skipped":
        return 0
    return max(1, math.ceil((_time(job["completed_at"]) - _time(job["started_at"])).total_seconds() / 60))


def _deployments(token: str, since: datetime) -> dict[str, list[datetime]]:
    """仓库 → since 之后的 Pages 部署时间。仓库按推送时间从新到旧翻页，翻到 since 之前就停。"""
    found: dict[str, list[datetime]] = {}
    after = None
    while True:
        data, _ = _call(token, "/graphql", {"query": DEPLOY_QUERY, "variables": {"after": after}})
        if not data.get("data"):
            raise RuntimeError((data.get("errors") or [{}])[0].get("message", "GraphQL 没有返回数据"))
        page = data["data"]["viewer"]["repositories"]
        for repo in page["nodes"]:
            if not repo["pushedAt"] or _time(repo["pushedAt"]) < since:
                return found
            times = [t for t in (_time(d["createdAt"]) for d in repo["deployments"]["nodes"]) if t >= since]
            if times:
                found[repo["name"]] = times
        if not page["pageInfo"]["hasNextPage"]:
            return found
        after = page["pageInfo"]["endCursor"]


def _time(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# ------------------------------------------------------------------ 汇总
def _is_minutes(it: dict) -> bool:
    return str(it.get("product", "")).lower() == "actions" and str(it.get("unitType", "")).lower().startswith("minute")


def _repo(it: dict) -> str:
    return str(it.get("repositoryName") or "").split("/")[-1]


def summarize_billing(items: list[dict], private: set[str], free_minutes: dict[str, float], plan: str, now: datetime) -> dict:
    """账单明细 → 占额度的花费、剩余、按机器和按仓库的明细。now 用 UTC（GitHub 按 UTC 的自然月结算）。
    free_minutes：私有仓库（小写名字）→ 不占额度的 Linux 分钟数。"""
    left = dict(free_minutes)
    label, quota, storage_gb, lfs_gb = PLANS.get(plan, (plan or "未知", 0.0, 0.0, 0.0))
    used = free = billed = 0.0
    minutes = {"quota": 0.0, "free": 0.0}
    machines: dict[str, dict] = {}
    repos: dict[str, dict] = {}
    storage_h = lfs_h = 0.0
    for it in items:
        product, sku = str(it.get("product", "")).lower(), str(it.get("sku", ""))
        qty, gross = float(it.get("quantity") or 0), float(it.get("grossAmount") or 0)
        repo = _repo(it)
        mine = repo.lower() in private
        billed += float(it.get("netAmount") or 0)
        if _is_minutes(it):
            name = _machine(sku)
            m = machines.setdefault(name, {"name": name, "minutes": 0.0, "used": 0.0, "free": 0.0})
            m["minutes"] += qty
            paid = qty if mine else 0.0  # 这一行里占额度的分钟数
            if mine and name == "Linux":
                skip = min(paid, left.get(repo.lower(), 0.0))
                left[repo.lower()] = left.get(repo.lower(), 0.0) - skip
                paid -= skip
            cost = gross * paid / qty if qty else 0.0
            m["used"] += cost
            m["free"] += gross - cost
            used += cost
            free += gross - cost
            minutes["quota"] += paid
            minutes["free"] += qty - paid
            if paid:
                r = repos.setdefault(repo, {"name": repo, "minutes": 0.0, "cost": 0.0})
                r["minutes"] += paid
                r["cost"] += cost
        elif product == "actions" and "storage" in sku.lower() and "cache" not in sku.lower() and mine:
            storage_h += qty
        elif "lfs" in (product + sku.lower()) and "storage" in sku.lower():
            lfs_h += qty
    days = calendar.monthrange(now.year, now.month)[1]
    reset = datetime(now.year + now.month // 12, now.month % 12 + 1, 1, tzinfo=timezone.utc)
    return {
        "plan": label, "quota": quota, "used": round(used, 4), "remaining": round(max(quota - used, 0), 4),
        "free": round(free, 4), "billed": round(billed, 2),
        "minutes": {k: round(v) for k, v in minutes.items()},
        "machines": sorted(({**m, "minutes": round(m["minutes"])} for m in machines.values()),
                           key=lambda m: -(m["used"] + m["free"])),
        "repos": sorted(({**r, "minutes": round(r["minutes"])} for r in repos.values()), key=lambda r: -r["cost"])[:5],
        # 存储按 GB·小时累计，除以整月小时数就是占了多少额度
        "storage": {"used": round(storage_h / (days * 24), 3), "quota": storage_gb},
        "lfs": {"used": round(lfs_h / (days * 24), 3), "quota": lfs_gb},
        "month": now.month, "days_left": (reset.date() - now.date()).days,
    }


def _machine(sku: str) -> str:
    s = sku.lower()
    return "macOS" if "macos" in s else "Windows" if "windows" in s else "Linux" if "linux" in s else sku


def summarize_pages(deploys: dict[str, list[datetime]], now: datetime) -> dict:
    """部署次数：今天 / 7 天 / 本月（按本地日期），以及一小时内最忙的站点离限制还有多远。"""
    now = now.astimezone()
    today, month0 = now.date(), now.date().replace(day=1)
    days = [today - timedelta(days=6 - i) for i in range(7)]
    per_day = {d: 0 for d in days}
    per_repo: dict[str, int] = {}
    month = 0
    busy = ("", 0)
    for repo, times in deploys.items():
        hour = sum(1 for t in times if now - t < timedelta(hours=1))
        if hour > busy[1]:
            busy = (repo, hour)
        for t in times:
            d = t.astimezone().date()
            if d in per_day:
                per_day[d] += 1
            if d >= month0:
                month += 1
                per_repo[repo] = per_repo.get(repo, 0) + 1
    return {"today": per_day[today], "week": sum(per_day.values()), "month": month, "sites": len(per_repo),
            "daily": [{"label": "今天" if d == today else f"{d.month}/{d.day}", "count": n} for d, n in per_day.items()],
            "top": [{"name": k, "count": v} for k, v in sorted(per_repo.items(), key=lambda x: -x[1])[:3]],
            "hour": {"repo": busy[0], "count": busy[1], "limit": PAGES_BUILDS_PER_HOUR}}


def _error(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    return str(e) or type(e).__name__


def _billing(token: str, login_name: str, plan: str) -> dict:
    now = datetime.now(timezone.utc)
    try:
        report, _ = _call(token, f"/users/{login_name}/settings/billing/usage?year={now.year}&month={now.month}")
        items, private = report.get("usageItems") or [], _private_repos(token)
        linux = sorted({_repo(it) for it in items if _is_minutes(it) and _machine(str(it.get("sku"))) == "Linux"
                        and _repo(it).lower() in private})
        month0 = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        with ThreadPoolExecutor(8) as pool:
            free = dict(zip([r.lower() for r in linux],
                            pool.map(lambda r: _free_minutes(token, login_name, r, month0), linux)))
        return summarize_billing(items, private, free, plan, now)
    except Exception as e:
        return {"error": f"读取 GitHub 账单失败：{_error(e)}"}


def _pages(token: str) -> dict:
    now = datetime.now().astimezone()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        return summarize_pages(_deployments(token, min(midnight.replace(day=1), midnight - timedelta(days=6))), now)
    except Exception as e:
        return {"error": f"读取 Pages 部署记录失败：{_error(e)}"}


def usage(force: bool = False) -> dict:
    with _lock:
        if not force and _cache and time.time() - _cache["ts"] < CACHE_SEC:
            return _cache["data"]
        if not gh_path():
            return {"need_cli": True}
        try:
            token = _token()
            if not token:
                return {"need_login": True}
            me, headers = _call(token, "/user")
        except urllib.error.HTTPError as e:
            return {"need_login": True} if e.code == 401 else {"error": f"读取 GitHub 失败：HTTP {e.code}"}
        except Exception as e:
            return {"error": f"连不上 GitHub：{_error(e)}"}
        scopes = {s.strip() for s in headers.get("x-oauth-scopes", "").split(",")}
        with ThreadPoolExecutor(2) as pool:
            pages = pool.submit(_pages, token)
            billing = (pool.submit(_billing, token, me["login"], (me.get("plan") or {}).get("name", ""))
                       if "user" in scopes else None)
            data = {"login": me["login"], "pages": pages.result(),
                    "billing": billing.result() if billing else {"need_scope": True}}
        if not any("error" in data[k] or "need_scope" in data[k] for k in ("pages", "billing")):
            _cache.update(ts=time.time(), data=data)
        return data
