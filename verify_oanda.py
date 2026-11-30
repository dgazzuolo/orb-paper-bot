from broker_oanda import OandaPracticeClient
from config import SYMBOLS


def main() -> None:
    client = OandaPracticeClient()
    summary = client.get_account_summary()
    print("=== OANDA PRACTICE ACCOUNT ===")
    print(f"Account ID : {summary['id']} ({summary['currency']})")
    print(f"Balance    : ${summary['balance']:,.2f}")
    print(f"NAV/Equity : ${summary['nav']:,.2f}\n")

    print("=== LIVE SPREADS & LATEST COMPLETED CANDLES (ET) ===")
    for sym in SYMBOLS:
        px = client.get_pricing(sym)
        m15 = client.get_candles(sym, granularity="M15", count=2)[-1]
        m5 = client.get_candles(sym, granularity="M5", count=2)[-1]
        print(
            f"{sym} | Bid: {px['bid']} Ask: {px['ask']} Spread: {px['spread']:.5f} | "
            f"Last 15m close ({m15['time_ny'].strftime('%H:%M ET')}): {m15['close']} | "
            f"Last 5m close ({m5['time_ny'].strftime('%H:%M ET')}): {m5['close']}"
        )


if __name__ == "__main__":
    main()