import os
import smtplib
from email.message import EmailMessage
from typing import List
from dotenv import load_dotenv

load_dotenv()


class EmailNotifier:
    def __init__(self) -> None:
        self.host = os.getenv("SMTP_HOST", "smtp.gmail.com").strip()
        self.port = int(os.getenv("SMTP_PORT", "587").strip())
        self.user = os.getenv("SMTP_USER", "").strip()
        self.password = os.getenv("SMTP_APP_PASSWORD", "").strip()
        self.recipient = os.getenv("REPORT_RECIPIENT", "dgazzuolo@gmail.com").strip()

    @property
    def is_configured(self) -> bool:
        return bool(self.user and self.password and self.recipient)

    def send_email(self, subject: str, body: str) -> bool:
        if not self.is_configured:
            print(f"[NOTIFIER SKIPPED - SMTP not configured] {subject}\n{body}")
            return False

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.user
        msg["To"] = self.recipient
        msg.set_content(body)

        try:
            with smtplib.SMTP(self.host, self.port, timeout=15) as server:
                server.starttls()
                server.login(self.user, self.password)
                server.send_message(msg)
            print(f"[EMAIL SENT] -> {self.recipient}: {subject}")
            return True
        except Exception as exc:
            print(f"[EMAIL ERROR] Failed to send '{subject}': {exc}")
            return False

    def send_daily_summary(
        self,
        session_date: str,
        nav: float,
        prev_close: float,
        trades_today: int,
        risk_used_usd: float,
        events: List[str],
    ) -> None:
        daily_pnl = nav - prev_close
        daily_pnl_pct = (daily_pnl / prev_close * 100.0) if prev_close > 0 else 0.0
        subject = f"[ORB Paper Bot] Daily Summary ({session_date}) | P&L: ${daily_pnl:+,.2f} ({daily_pnl_pct:+.2f}%)"
        event_block = "\n".join(events) if events else "No trade or signal events recorded today."
        body = (
            f"Session Date       : {session_date}\n"
            f"Ending NAV/Equity  : ${nav:,.2f}\n"
            f"Prev Close Balance : ${prev_close:,.2f}\n"
            f"Daily P&L          : ${daily_pnl:+,.2f} ({daily_pnl_pct:+.2f}%)\n"
            f"Trades Executed    : {trades_today}\n"
            f"Risk Allocated     : ${risk_used_usd:,.2f}\n\n"
            f"--- Session Log ---\n"
            f"{event_block}\n"
        )
        self.send_email(subject, body)

    def send_critical_alert(self, title: str, details: str) -> None:
        subject = f"[ORB Paper Bot - CRITICAL] {title}"
        self.send_email(subject, details)