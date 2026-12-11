import os
from datetime import datetime
from typing import Any, Dict, List
import pytz
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from dotenv import load_dotenv

load_dotenv()

NY_TZ = pytz.timezone("America/New_York")


def build_resilient_session(token: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
    )

    retry_strategy = Retry(
        total=3,
        connect=3,
        read=3,
        backoff_factor=0.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry_strategy, pool_connections=4, pool_maxsize=4)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


class OandaPracticeClient:
    def __init__(self) -> None:
        self.env = os.getenv("OANDA_ENV", "practice").lower().strip()
        self.token = os.getenv("OANDA_API_TOKEN", "").strip()
        self.account_id = os.getenv("OANDA_ACCOUNT_ID", "").strip()

        if not self.token or not self.account_id:
            raise ValueError("Missing OANDA_API_TOKEN or OANDA_ACCOUNT_ID in .env")

        if self.env != "practice":
            raise RuntimeError(
                f"Safety block: OANDA_ENV is '{self.env}'. Set OANDA_ENV=practice for paper trading."
            )

        self.base_url = "https://api-fxpractice.oanda.com/v3"
        self.session = build_resilient_session(self.token)

    def _request(self, method: str, path: str, **kwargs: Any) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            resp = self.session.request(method, url, timeout=15, **kwargs)
        except requests.exceptions.ConnectionError:
            # Rebuild session once if OANDA closed an idle keep-alive socket (WinError 10054)
            self.session.close()
            self.session = build_resilient_session(self.token)
            resp = self.session.request(method, url, timeout=15, **kwargs)

        if not resp.ok:
            raise RuntimeError(f"OANDA API error {resp.status_code} on {path}: {resp.text}")
        return resp.json()

    def get_account_summary(self) -> Dict[str, Any]:
        data = self._request("GET", f"/accounts/{self.account_id}/summary")
        acct = data["account"]
        return {
            "id": acct["id"],
            "currency": acct["currency"],
            "balance": float(acct["balance"]),
            "nav": float(acct["NAV"]),
            "unrealized_pl": float(acct["unrealizedPL"]),
            "open_trade_count": int(acct["openTradeCount"]),
        }

    def get_pricing(self, instrument: str) -> Dict[str, float]:
        data = self._request(
            "GET",
            f"/accounts/{self.account_id}/pricing",
            params={"instruments": instrument},
        )
        prices = data.get("prices", [])
        if not prices:
            raise RuntimeError(f"No pricing returned for {instrument}")
        p = prices[0]
        bid = float(p["bids"][0]["price"])
        ask = float(p["asks"][0]["price"])
        return {
            "bid": bid,
            "ask": ask,
            "mid": (bid + ask) / 2.0,
            "spread": ask - bid,
        }

    def get_pricing_many(self, instruments: List[str]) -> Dict[str, Dict[str, float]]:
        """One request for several instruments: {instrument: {bid, ask, mid, spread}}."""
        data = self._request(
            "GET",
            f"/accounts/{self.account_id}/pricing",
            params={"instruments": ",".join(instruments)},
        )
        out: Dict[str, Dict[str, float]] = {}
        for p in data.get("prices", []):
            if not p.get("bids") or not p.get("asks"):
                continue
            bid = float(p["bids"][0]["price"])
            ask = float(p["asks"][0]["price"])
            out[p["instrument"]] = {"bid": bid, "ask": ask, "mid": (bid + ask) / 2.0, "spread": ask - bid}
        return out

    def get_candles(
        self,
        instrument: str,
        granularity: str = "M5",
        count: int = 100,
        only_complete: bool = True,
    ) -> List[Dict[str, Any]]:
        data = self._request(
            "GET",
            f"/instruments/{instrument}/candles",
            params={"granularity": granularity, "count": count, "price": "M"},
        )
        out: List[Dict[str, Any]] = []
        for c in data.get("candles", []):
            if only_complete and not c.get("complete", False):
                continue
            raw_ts = c["time"].split(".")[0] + "Z"
            dt_utc = datetime.strptime(raw_ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=pytz.UTC)
            dt_ny = dt_utc.astimezone(NY_TZ)
            mid = c["mid"]
            out.append(
                {
                    "time_ny": dt_ny,
                    "open": float(mid["o"]),
                    "high": float(mid["h"]),
                    "low": float(mid["l"]),
                    "close": float(mid["c"]),
                    "volume": int(c["volume"]),
                    "complete": bool(c["complete"]),
                }
            )
        return out

    def get_usd_conversion_rate(self, instrument: str) -> float:
        base, quote = instrument.split("_")
        if quote == "USD":
            return 1.0
        if base == "USD":
            px = self.get_pricing(instrument)["mid"]
            return 1.0 / px if px > 0 else 0.0
        try:
            return self.get_pricing(f"{quote}_USD")["mid"]
        except Exception:
            px = self.get_pricing(f"USD_{quote}")["mid"]
            return 1.0 / px if px > 0 else 0.0

    def place_market_order(
        self,
        instrument: str,
        direction: int,  # +1 for LONG, -1 for SHORT
        units: int,
        stop_loss_price: float,
        price_decimals: int = 5,
    ) -> Dict[str, Any]:
        if direction not in (1, -1) or units <= 0:
            raise ValueError("Invalid direction or unit count")

        signed_units = units if direction == 1 else -units
        payload = {
            "order": {
                "type": "MARKET",
                "instrument": instrument,
                "units": str(signed_units),
                "timeInForce": "FOK",
                "positionFill": "DEFAULT",
                "stopLossOnFill": {
                    "price": f"{stop_loss_price:.{price_decimals}f}",
                    "timeInForce": "GTC",
                },
            }
        }
        return self._request("POST", f"/accounts/{self.account_id}/orders", json=payload)

    def update_trade_stop_loss(
        self,
        trade_id: str,
        new_stop_price: float,
        price_decimals: int = 5,
    ) -> Dict[str, Any]:
        payload = {
            "stopLoss": {
                "price": f"{new_stop_price:.{price_decimals}f}",
                "timeInForce": "GTC",
            }
        }
        return self._request(
            "PUT",
            f"/accounts/{self.account_id}/trades/{trade_id}/orders",
            json=payload,
        )

    def close_partial_trade(self, trade_id: str, units_to_close: int) -> Dict[str, Any]:
        if units_to_close <= 0:
            raise ValueError("units_to_close must be > 0")
        payload = {"units": str(units_to_close)}
        return self._request(
            "PUT",
            f"/accounts/{self.account_id}/trades/{trade_id}/close",
            json=payload,
        )

    def get_open_trades(self) -> List[Dict[str, Any]]:
        data = self._request("GET", f"/accounts/{self.account_id}/openTrades")
        return data.get("trades", [])

    def close_all_open_trades(self) -> List[Dict[str, Any]]:
        results = []
        for t in self.get_open_trades():
            tid = t["id"]
            res = self._request("PUT", f"/accounts/{self.account_id}/trades/{tid}/close")
            results.append(res)
        return results