"""Health-check the published morning report and email the result.

Two modes:

  report    After a workflow run: did it succeed, and is the published data
            complete and current? Exit 0 either way; the email is the output.
  watchdog  Separately scheduled: was a report published for the latest
            weekday whose 07:50 IST slot has passed? Emails only when it was not.
  grade     Print the data check of the report in the working tree as JSON
            ({"status", "failures", "issues"}) and deliver nothing. The
            workflow uses it to decide whether to retry and whether a retry's
            report is better than the one already published.

Delivery:
  --github-issue  Open a GitHub issue titled with the status, @mentioning
                  ALERT_MENTIONS (e.g. "@owner @manager"); GitHub emails the
                  mentioned users and repo watchers. OK reports are closed at
                  once (the email still goes out); problems stay open.
  SMTP email      Also sent when MAIL_USERNAME, MAIL_PASSWORD and MAIL_TO are
                  set; MAIL_SERVER / MAIL_PORT default to Gmail.
Neither ever fails the workflow: delivery errors are printed as warnings.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import smtplib
import ssl
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30))
ROOT = Path(__file__).resolve().parents[1]
SUMMARY = ROOT / "docs" / "data" / "latest_summary.json"
BUILD_INFO = ROOT / "docs" / "build_info.json"


def _load(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _repo_urls() -> tuple[str, str | None]:
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    owner, _, name = repo.partition("/")
    dashboard = os.environ.get("DASHBOARD_URL") or (f"https://{owner.lower()}.github.io/{name}/" if repo else "")
    run_id = os.environ.get("GITHUB_RUN_ID")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    run_url = f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id else None
    return dashboard, run_url


def _published_date(info: dict[str, Any] | None) -> date | None:
    try:
        return datetime.fromisoformat(info["generated_at_iso"]).astimezone(IST).date()
    except Exception:
        return None


def check_data(today: date) -> tuple[list[str], list[str], list[str]]:
    """(failures, issues, facts) about the published report."""
    failures: list[str] = []
    issues: list[str] = []
    facts: list[str] = []

    info = _load(BUILD_INFO)
    summary = _load(SUMMARY)
    if summary is None:
        return ["Published data file (latest_summary.json) is missing or unreadable."], issues, facts
    data = summary.get("data") or {}
    score = summary.get("score") or {}

    published = _published_date(info)
    if published != today:
        failures.append(f"Dashboard is dated {published or 'unknown'}, not today ({today}).")
    else:
        facts.append(f"Published: {info.get('generated_at')}")

    nse = data.get("nse_indices") or {}
    session = nse.get("session_date")
    if not nse.get("indices"):
        failures.append("NSE index data (Nifty, Bank Nifty, VIX quotes) did not load.")
    else:
        facts.append(f"Last NSE session: {session or 'unknown'} · Nifty {nse.get('nifty_spot')}")

    tech = data.get("index_technicals") or {}
    if "NIFTY 50" not in tech:
        failures.append("Nifty technicals did not load.")
    for label, snap in tech.items():
        if snap.get("behind_session"):
            issues.append(f"{label} technicals are one session old ({snap.get('date')}) — neither Yahoo's daily bars nor its quote had the latest session.")
        elif session and snap.get("date", "") < session:
            issues.append(f"{label} technicals are dated {snap.get('date')}, behind the {session} session.")
    vix = data.get("vix_regime") or {}
    if not vix:
        issues.append("India VIX history did not load (bias model falls back to fixed thresholds).")
    elif session and vix.get("date", "") < session:
        issues.append(f"India VIX history is dated {vix.get('date')}, behind the {session} session.")

    for symbol in ("NIFTY", "BANKNIFTY"):
        chain = (data.get("option_chains") or {}).get(symbol) or {}
        if chain.get("pcr") is None:
            issues.append(f"{symbol} option chain (PCR, support/resistance) did not load.")
    if not (data.get("fii_dii") or {}).get("rows"):
        issues.append("FII/DII flows did not load.")
    if not nse.get("gift_nifty"):
        issues.append("GIFT Nifty did not load.")

    nifty50 = data.get("nifty50") or {}
    if not nifty50.get("rows"):
        issues.append("Nifty 50 stock pivots did not load.")
    elif session and (nifty50.get("as_of") or "") < session:
        issues.append(f"Nifty 50 stock pivots are dated {nifty50.get('as_of')}, behind the {session} session.")

    crude = data.get("petroleum") or {}
    if not crude.get("week_ending"):
        issues.append("US crude oil (EIA) section did not load.")
    elif crude.get("from_cache"):
        issues.append(
            f"US crude oil (EIA) fetch failed — showing the cached week ending {crude['week_ending']}."
        )

    fo = data.get("fo_positioning") or {}
    if not fo.get("session_date"):
        issues.append("F&O OI buildup did not load.")
    elif session and fo["session_date"] < session:
        issues.append(f"F&O OI buildup is from {fo['session_date']}, behind the {session} session.")
    ban = fo.get("ban") or {}
    if not ban.get("trade_date"):
        issues.append("F&O ban list did not load.")
    elif ban["trade_date"] < today.isoformat():
        issues.append(f"F&O ban list is for {ban['trade_date']}, not today.")
    else:
        facts.append(f"F&O ban ({ban['trade_date']}): {', '.join(ban.get('symbols') or []) or 'none'}")
    ideas = fo.get("ideas") or {}
    if fo.get("session_date"):
        facts.append("Long buildup: " + (", ".join(r["symbol"] for r in ideas.get("bullish", [])[:5]) or "none"))
        facts.append("Short buildup: " + (", ".join(r["symbol"] for r in ideas.get("bearish", [])[:5]) or "none"))

    core = score.get("core_model") or {}
    if core:
        facts.insert(0, f"Market bias: {core.get('bias')} ({core.get('score')} of {core.get('max_score')})")

    for warning in data.get("warnings") or []:
        facts.append(f"Source warning: {warning}")
    return failures, issues, facts


def compose_report(run_status: str, today: date) -> tuple[str, str, str, str]:
    dashboard, run_url = _repo_urls()
    day = today.strftime("%a %d %b %Y")
    if run_status != "success":
        failures, issues, facts = [f"The workflow run ended with status '{run_status}'."], [], []
        extra_failures, extra_issues, _ = check_data(today)
        if extra_failures:
            failures += [f"(Dashboard still shows the previous report.) {extra_failures[0]}"]
        issues = extra_issues if not extra_failures else []
    else:
        failures, issues, facts = check_data(today)

    if failures:
        status, subject = "FAILED", f"❌ Morning brief FAILED — {day}"
        headline = "The morning report did not publish correctly. Please escalate."
    elif issues:
        status, subject = "PUBLISHED WITH ISSUES", f"⚠️ Morning brief published with {len(issues)} issue(s) — {day}"
        headline = "The report published, but some data is missing or out of date (listed below)."
    else:
        status, subject = "OK", f"✅ Morning brief published — {day} — all checks passed"
        headline = "The report published and every data check passed."
    return status, subject, *_render(status, headline, failures, issues, facts, dashboard, run_url)


def grade(today: date) -> dict[str, Any]:
    """How good the report in the working tree is; lower counts are better."""
    failures, issues, _ = check_data(today)
    status = "FAILED" if failures else "PUBLISHED WITH ISSUES" if issues else "OK"
    return {"status": status, "failures": len(failures), "issues": len(issues)}


def compose_watchdog(now_ist: datetime) -> tuple[str, str, str, str] | None:
    """Alert only when the latest due report is missing."""
    target = now_ist.date()
    if now_ist.time() < datetime.strptime("07:50", "%H:%M").time():
        target -= timedelta(days=1)
    while target.weekday() > 4:
        target -= timedelta(days=1)
    published = _published_date(_load(BUILD_INFO))
    if published is not None and published >= target:
        print(f"Watchdog: report for {target} was published ({published}). No alert.")
        return None
    dashboard, run_url = _repo_urls()
    subject = f"❌ Morning brief MISSING — {target:%a %d %b %Y}"
    failures = [
        f"No report has been published for {target:%a %d %b} (last published: {published or 'unknown'}).",
        "The scheduled workflow did not run or did not finish. If it is still that day, a recovery run "
        "starts automatically and a second issue confirms when it publishes. If none follows, run "
        "'Morning Market Report' manually from the Actions tab.",
    ]
    return "MISSING", subject, *_render("MISSING", "The morning report was not published.", failures, [], [], dashboard, run_url)


def _render(status, headline, failures, issues, facts, dashboard, run_url) -> tuple[str, str]:
    def block(title: str, items: list[str]) -> tuple[str, str]:
        if not items:
            return "", ""
        text = f"\n{title}\n" + "\n".join(f"  - {i}" for i in items) + "\n"
        markup = f"<h3>{html.escape(title)}</h3><ul>" + "".join(f"<li>{html.escape(i)}</li>" for i in items) + "</ul>"
        return text, markup

    parts = [block("Failures", failures), block("Issues", issues), block("Today's snapshot", facts)]
    links = [("Dashboard", dashboard), ("Workflow run", run_url)]
    text = f"Status: {status}\n{headline}\n" + "".join(p[0] for p in parts)
    text += "\n" + "\n".join(f"{name}: {url}" for name, url in links if url) + "\n"
    color = {"OK": "#15803d", "PUBLISHED WITH ISSUES": "#b45309"}.get(status, "#b91c1c")
    markup = (
        f"<div style='font-family:Arial,sans-serif;font-size:14px'>"
        f"<p style='font-size:16px'><b style='color:{color}'>Status: {html.escape(status)}</b><br>{html.escape(headline)}</p>"
        + "".join(p[1] for p in parts)
        + "<p>" + " · ".join(f"<a href='{html.escape(url)}'>{name}</a>" for name, url in links if url) + "</p></div>"
    )
    return text, markup


ISSUE_LABEL = "morning-status"


def open_issue(status: str, subject: str, text: str) -> None:
    """Report through a GitHub issue; GitHub emails the people it mentions."""
    mentions = os.environ.get("ALERT_MENTIONS", "").strip()
    body = (f"{mentions}\n\n" if mentions else "") + "```\n" + text.strip() + "\n```\n"

    def gh(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)

    gh("label", "create", ISSUE_LABEL, "--color", "0e8a16", "--description", "Morning report status", "--force")
    if status == "MISSING":
        # The watchdog may fire more than once for the same missed day.
        existing = gh("issue", "list", "--label", ISSUE_LABEL, "--state", "open", "--search", f'"{subject}" in:title', "--json", "number")
        if existing.returncode == 0 and existing.stdout.strip() not in ("", "[]"):
            print("An open alert for this missed report already exists; not opening another.")
            return
    created = gh("issue", "create", "--title", subject, "--body", body, "--label", ISSUE_LABEL)
    if created.returncode != 0:
        print(f"::warning::Could not open the status issue: {created.stderr.strip()}")
        return
    url = created.stdout.strip().splitlines()[-1]
    print(f"Status issue opened: {url}")
    if status == "OK":
        gh("issue", "close", url, "--reason", "completed", "--comment", "All checks passed — closed automatically.")


def send(subject: str, text: str, markup: str) -> None:
    user, password, to = (os.environ.get(k, "").strip() for k in ("MAIL_USERNAME", "MAIL_PASSWORD", "MAIL_TO"))
    if not (user and password and to):
        return
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = os.environ.get("MAIL_FROM") or user
    message["To"] = to
    message.set_content(text)
    message.add_alternative(markup, subtype="html")
    server = os.environ.get("MAIL_SERVER") or "smtp.gmail.com"
    port = int(os.environ.get("MAIL_PORT") or 465)
    try:
        if port == 465:
            with smtplib.SMTP_SSL(server, port, context=ssl.create_default_context(), timeout=30) as smtp:
                smtp.login(user, password)
                smtp.send_message(message)
        else:
            with smtplib.SMTP(server, port, timeout=30) as smtp:
                smtp.starttls(context=ssl.create_default_context())
                smtp.login(user, password)
                smtp.send_message(message)
    except Exception as exc:
        # Visible in the run, but never turns a good report into a failed run.
        print(f"::warning::Status email could not be sent: {exc}")
        return
    print(f"Status email sent to {len([a for a in to.split(',') if a.strip()])} recipient(s).")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["report", "watchdog", "grade"])
    parser.add_argument("--run-status", default="success", help="success, failure or cancelled")
    parser.add_argument("--dry-run", action="store_true", help="print the message, do not deliver")
    parser.add_argument("--github-issue", action="store_true", help="report through a GitHub issue")
    args = parser.parse_args()

    now = datetime.now(IST)
    if args.mode == "grade":
        print(json.dumps(grade(now.date())))
        return
    if args.mode == "report":
        composed = compose_report(args.run_status, now.date())
    else:
        composed = compose_watchdog(now)
        if composed is None:
            return
    status, subject, text, markup = composed
    print(f"Subject: {subject}\n\n{text}")
    if args.dry_run:
        return
    if args.github_issue:
        open_issue(status, subject, text)
    send(subject, text, markup)


if __name__ == "__main__":
    sys.exit(main())
