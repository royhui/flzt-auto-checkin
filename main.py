"""FLZT（flzt.one / flzt.top）新版面板自动签到脚本。

新面板流程（2026-12 实测）：
  1. POST /api/auth/sign-in/email  {email, password}            -> session token（32 位）
  2. GET  /api/auth/token          Authorization: Bearer <sid>   -> 访问令牌 JWT
  3. POST /api/rpc/client/<proc>   Authorization: Bearer <jwt>   -> oRPC，请求体 {"json": {...}}
     - trafficPool/get        查询流量池余额、每日奖励、下次可领取时间
     - trafficPool/checkIn    签到领取每日奖励（进入流量池余额）
     - subscription/current   当前生效订阅
     - trafficPool/allocate   把流量池余额分配到订阅 {subscriptionId, bytes, operationId}

环境变量：BASE_URL / EMAIL / PASSWORD（GitHub Actions 走 Secrets）
本地可选环境变量：PROXY（如 http://127.0.0.1:7897），Actions 里不要设置。
"""
import os
import sys
import uuid

import requests
from dotenv import load_dotenv

load_dotenv()

BASE = os.environ.get("BASE_URL", "https://flzt.one").rstrip("/")
EMAIL = os.environ.get("EMAIL", "")
PASSWORD = os.environ.get("PASSWORD", "")
PROXY = os.environ.get("PROXY", "").strip()

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36 Edg/128.0.0.0"
)

MIN_ALLOCATE_BYTES = 1024 * 1024  # 小于 1MB 的零头不分配，留在池里


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept": "application/json"})
    if PROXY:
        s.proxies = {"http": PROXY, "https": PROXY}
    return s


def sign_in(s: requests.Session) -> str:
    """邮箱登录，返回 session token（只带 Bearer，不依赖 Cookie）。"""
    r = s.post(
        f"{BASE}/api/auth/sign-in/email",
        json={"email": EMAIL, "password": PASSWORD},
        timeout=30,
    )
    if r.status_code != 200:
        raise RuntimeError(f"登录失败 HTTP {r.status_code}: {r.text[:200]}")
    data = r.json()
    token = data.get("token") or (data.get("user") or {}).get("token")
    if not token:
        raise RuntimeError(f"登录响应缺少 token: {r.text[:200]}")
    return token


def get_access_token(s: requests.Session, session_token: str) -> str:
    r = s.get(
        f"{BASE}/api/auth/token",
        headers={"Authorization": f"Bearer {session_token}"},
        timeout=30,
    )
    if r.status_code != 200:
        raise RuntimeError(f"获取访问令牌失败 HTTP {r.status_code}: {r.text[:200]}")
    return r.json()["token"]


def rpc(s: requests.Session, access_token: str, proc: str, payload=None):
    body = {} if payload is None else {"json": payload}
    r = s.post(
        f"{BASE}/api/rpc/client/{proc}",
        headers={"Authorization": f"Bearer {access_token}",
                 "Content-Type": "application/json"},
        json=body,
        timeout=30,
    )
    try:
        data = r.json()
    except ValueError:
        data = {"raw": r.text[:300]}
    return r.status_code, data


def fmt_bytes(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return str(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.2f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024


def main() -> int:
    if not EMAIL or not PASSWORD:
        print("缺少 EMAIL / PASSWORD，检查 .env 或仓库 Secrets")
        return 1

    s = make_session()
    try:
        sid = sign_in(s)
        access = get_access_token(s, sid)
    except Exception as e:  # noqa: BLE001
        print(f"认证失败: {e}")
        return 1
    print("登录成功")

    # 1) 签到
    code, data = rpc(s, access, "trafficPool/checkIn", None)
    if code == 200:
        print(f"签到成功: {data.get('json', data)}")
    elif code == 409:
        print("签到未开放/今日已领取（CHECK_IN_UNAVAILABLE）")
    else:
        print(f"签到返回 HTTP {code}: {data}")

    # 2) 查看流量池
    code, data = rpc(s, access, "trafficPool/get", None)
    if code != 200:
        print(f"查询流量池失败 HTTP {code}: {data}")
        return 1
    pool = data.get("json", {})
    balance = int(pool.get("balanceBytes") or 0)
    print(f"流量池余额: {fmt_bytes(balance)}，每日奖励: {fmt_bytes(pool.get('dailyRewardBytes', 0))}，"
          f"下次可领取: {pool.get('claimAvailableAt')}")

    # 3) 把流量池余额分配到当前订阅（对应旧版的流量转换）
    if balance >= MIN_ALLOCATE_BYTES:
        code, data = rpc(s, access, "subscription/current", None)
        if code != 200:
            print(f"获取当前订阅失败 HTTP {code}: {data}")
            return 1
        sub = data.get("json", {})
        sub_id = sub.get("id")
        print(f"当前订阅: {sub_id}，可用流量: {fmt_bytes(sub.get('availableTrafficBytes', 0))}")
        code, data = rpc(s, access, "trafficPool/allocate", {
            "subscriptionId": sub_id,
            "bytes": balance,
            "operationId": str(uuid.uuid4()),
        })
        if code == 200:
            print(f"流量分配成功，剩余池余额: {fmt_bytes(data.get('json', {}).get('balanceBytes', 0))}")
            code, data = rpc(s, access, "subscription/current", None)
            if code == 200:
                print(f"订阅可用流量: {fmt_bytes(data.get('json', {}).get('availableTrafficBytes', 0))}")
        else:
            print(f"流量分配失败 HTTP {code}: {data}")
    else:
        print("流量池余额不足 1MB，无需分配")
    return 0


if __name__ == "__main__":
    sys.exit(main())
