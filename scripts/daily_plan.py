#!/usr/bin/env python3
"""Emails the day's plan from the Offer Sprint tracker to your Gmail.

It reads the plan (plan.json, public) and your saved progress (/api/state, needs SYNC_KEY) from the
site, then sends one email through Gmail (GMAIL_ADDRESS and GMAIL_APP_PASSWORD).

This repository is public, so its Actions logs are public: the script never prints your progress,
your notes, the email or any secret. It prints only short status lines.

Local test, which writes the email to a file and sends nothing:
  python daily_plan.py --date 2026-12-21 --plan build/plan.json --state state.json --out email.html
"""
import argparse
import datetime as dt
import html
import json
import os
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

SITE = "https://offer-sprint-8bv.pages.dev"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
DAY = dt.timedelta(days=1)
UA = "offer-sprint-daily-plan/1"
# Which plan tracks go in which time block of the day.
BLOCK_TRACKS = {
    "Coding": ["code"],
    "System design": ["design", "lld"],
    "Job hunt": ["hunt"],
    "AI project": ["ai"],
    "C++ and systems": ["sys"],
    "Review": ["story", "check"],
}
MAX_REVISE = 15
# GitHub starts scheduled runs late and skips many, so a run is asked for every hour (see daily-plan.yml). On 20 Dec 2026
# it started six of the 24 (01:18, 04:28 and 07:22 India time among them): a 90-minute window caught none, and the email
# went at 07:22. So a run that starts at most this long before the send time waits for it, and an earlier one leaves the
# email to a later run. A job may run 6 hours: the wait job's timeout in daily-plan.yml must stay above this plus 3
# minutes. Waiting costs nothing in a public repo, and sending stays one run at a time, so there is still one email.
SEND_AT = dt.time(6, 25)  # India time
WAIT_AT_MOST = dt.timedelta(hours=5, minutes=45)


def say(msg):
    print(msg, flush=True)


def get_json(url, key=None, body=None):
    headers = {"User-Agent": UA, "Accept": "application/json"}
    data = None
    if key:
        headers["Authorization"] = "Bearer " + key
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.loads(res.read().decode("utf-8"))


def day(text):
    return dt.date.fromisoformat(text)


def ist_date(iso):
    if not isinstance(iso, str) or not iso:
        return None
    try:
        return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(IST).date()
    except ValueError:
        return None


def short(d):
    return d.strftime("%a ") + str(d.day) + d.strftime(" %b")


def esc(text):
    return html.escape(str(text), quote=True)


def compose(plan, docs, today):
    """Returns (subject, text, html) for today, or None outside the sprint."""
    start, end = day(plan["start"]), day(plan["end"])
    if today < start or today > end:
        return None
    total = (end - start).days + 1
    day_n = (today - start).days + 1
    week_i, week = next((i, w) for i, w in enumerate(plan["weeks"]) if day(w["s"]) <= today <= day(w["e"]))
    checks = {p[len("checks/"):] for p, v in docs.items() if p.startswith("checks/") and isinstance(v, dict) and v.get("done")}
    tasks = week["tasks"]
    open_tasks = [t for t in tasks if t[0] not in checks]
    sunday = today.weekday() == 6 and week_i > 0

    items, intervals = plan["items"], plan["intervals"]
    notes = {p[len("notes/"):]: v.get("text", "") for p, v in docs.items() if p.startswith("notes/") and isinstance(v, dict)}
    revs = []
    for p, v in docs.items():
        if not p.startswith("rev/") or not isinstance(v, dict):
            continue
        rid = p[len("rev/"):]
        if rid not in checks:
            continue  # unticked items keep their schedule on the page but are not listed
        try:
            step = int(v.get("step") or 0)
            due = day(v.get("due") or "")
        except (TypeError, ValueError):
            continue
        if rid in items and step < len(intervals):
            revs.append((rid, step, due, int(v.get("hard") or 0)))
    due_now = sorted([r for r in revs if r[2] <= today], key=lambda r: (r[2], -r[3]))
    tomorrow_n = sum(1 for r in revs if r[2] == today + DAY)
    week_n = sum(1 for r in revs if today < r[2] <= today + 7 * DAY)

    blocks = []
    for b in plan["blocks"]:
        tracks = BLOCK_TRACKS.get(b[2], [])
        todo = [t[2] for t in open_tasks if t[1] in tracks]
        if b[2] == "Review" and due_now:
            todo.insert(0, "Revise the %d item%s under Revise today below" % (len(due_now), "" if len(due_now) == 1 else "s"))
        blocks.append((b[0] + "–" + b[1], b[2], b[3], todo))

    steps = []
    for p, v in docs.items():
        if not p.startswith("apps/") or not isinstance(v, dict) or v.get("status") in ("rejected", "skip"):
            continue
        try:
            nd = day(v.get("next") or "")
        except ValueError:
            continue
        if nd <= today + 2 * DAY:
            steps.append((nd, str(v.get("name", "")), plan["status"].get(v.get("status", ""), "")))
    steps.sort()

    miles = [(day(m[0]), m[1]) for m in plan["miles"] if today <= day(m[0]) <= today + 7 * DAY]

    yday = today - DAY
    task_ids = {t[0] for w in plan["weeks"] for t in w["tasks"]}
    ticked_y = [p[len("checks/"):] for p, v in docs.items() if p.startswith("checks/") and isinstance(v, dict) and ist_date(v.get("at")) == yday]
    plan_y = sum(1 for i in ticked_y if i in task_ids)
    items_y = sum(1 for i in ticked_y if i in items)
    revised_y = sum(1 for p, v in docs.items() if p.startswith("rev/") and p[len("rev/"):] in checks and isinstance(v, dict) and v.get("last") == yday.isoformat() and v.get("first") != yday.isoformat())

    subject = "Day %d of %d · %s · %s" % (day_n, total, short(today), (str(len(due_now)) + " to revise") if due_now else "nothing to revise")
    if sunday:
        subject += " · Sunday mock and review"

    # ---- plain text ----
    t = []
    t.append("Day %d of %d · %s" % (day_n, total, short(today)))
    t.append("Week %d: %s · %d of %d tasks done this week" % (week_i, week["title"], len(tasks) - len(open_tasks), len(tasks)))
    t.append("")
    if sunday:
        t.append("Sunday: one mock interview, your weekly review and rest.")
        if open_tasks:
            t.append("Still open this week:")
            t += ["  - " + x[2] for x in open_tasks]
    else:
        t.append("TODAY'S BLOCKS")
        for time, name, note, todo in blocks:
            t.append("%s  %s (%s)" % (time, name, note))
            t += ["    - " + x for x in todo] or ["    - Nothing open here this week: revise or get ahead."]
    t.append("")
    t.append("REVISE TODAY (%d)" % len(due_now))
    if not due_now:
        t.append("Nothing due today.")
    for rid, step, due, hard in due_now[:MAX_REVISE]:
        it = items[rid]
        late = (today - due).days
        bits = [it["s"] + " · " + it["g"], "revision %d of %d" % (step + 1, len(intervals))]
        if late > 0:
            bits.append("%d day%s late" % (late, "" if late == 1 else "s"))
        if hard:
            bits.append("struggled x%d" % hard)
        t.append("  - " + it["t"] + " (" + ", ".join(bits) + ")")
        if notes.get(rid, "").strip():
            t.append("      Your note: " + notes[rid].strip())
    if len(due_now) > MAX_REVISE:
        t.append("  ...and %d more on the Revise tab." % (len(due_now) - MAX_REVISE))
    t.append("Coming up: %d tomorrow, %d in the next 7 days." % (tomorrow_n, week_n))
    if steps:
        t.append("")
        t.append("COMPANIES")
        for nd, name, label in steps:
            when = "Overdue" if nd < today else "Today" if nd == today else short(nd)
            t.append("  - %s: %s%s" % (when, name, (" · " + label) if label else ""))
    if miles:
        t.append("")
        t.append("KEY DATES")
        t += ["  - %s: %s" % (short(m[0]), m[1]) for m in miles]
    if day_n > 1:
        t.append("")
        t.append("Yesterday: %d plan task%s and %d question%s ticked, %d revision%s done." % (plan_y, "" if plan_y == 1 else "s", items_y, "" if items_y == 1 else "s", revised_y, "" if revised_y == 1 else "s"))
    t.append("")
    t.append("Open your tracker: " + plan["site"] + "/#today")
    text = "\n".join(t) + "\n"

    # ---- HTML ----
    ink, ink2, ink3, line, accent, soft, crit = "#101C2E", "#42526A", "#62718A", "#D5DDE8", "#1C5CAB", "#E6EFFC", "#A82828"
    font = "font-family:'Segoe UI',Arial,sans-serif;"
    mono = "font-family:Consolas,'Courier New',monospace;"
    h = []
    h.append('<div style="background:#F1F4F8;padding:16px 0;%s">' % font)
    h.append('<div style="max-width:640px;margin:0 auto;background:#FFFFFF;border:1px solid %s;border-radius:6px;padding:20px 20px 8px;color:%s;">' % (line, ink))
    h.append('<div style="%sfont-size:12px;letter-spacing:.06em;text-transform:uppercase;color:%s;">Week %d · %s</div>' % (mono, ink3, week_i, esc(week["title"])))
    h.append('<h1 style="margin:4px 0 2px;font-size:26px;line-height:1.15;">Day %d of %d · %s</h1>' % (day_n, total, esc(short(today))))
    h.append('<div style="color:%s;font-size:14px;">%d of %d tasks done this week</div>' % (ink2, len(tasks) - len(open_tasks), len(tasks)))

    def section(title, extra=""):
        h.append('<h2 style="margin:22px 0 8px;font-size:17px;border-top:1px solid %s;padding-top:14px;">%s%s</h2>' % (line, esc(title), extra))

    if sunday:
        section("Sunday")
        h.append('<p style="margin:0 0 8px;font-size:15px;">One mock interview, your weekly review and rest.</p>')
        if open_tasks:
            h.append('<div style="color:%s;font-size:14px;margin-bottom:4px;">Still open this week:</div><ul style="margin:0;padding-left:20px;font-size:14px;">' % ink2)
            h += ["<li>" + esc(x[2]) + "</li>" for x in open_tasks]
            h.append("</ul>")
    else:
        section("Today's blocks")
        h.append('<table role="presentation" style="width:100%;border-collapse:collapse;font-size:14px;">')
        for time, name, note, todo in blocks:
            h.append('<tr><td style="%svertical-align:top;padding:8px 10px 8px 0;white-space:nowrap;color:%s;border-bottom:1px solid #E6EBF2;">%s</td>' % (mono, ink3, esc(time)))
            cell = '<strong>%s</strong> <span style="color:%s;">%s</span>' % (esc(name), ink3, esc(note))
            if todo:
                cell += '<ul style="margin:4px 0 0;padding-left:18px;">' + "".join("<li>" + esc(x) + "</li>" for x in todo) + "</ul>"
            else:
                cell += '<div style="color:%s;margin-top:2px;">Nothing open here this week: revise or get ahead.</div>' % ink3
            h.append('<td style="vertical-align:top;padding:8px 0;border-bottom:1px solid #E6EBF2;">%s</td></tr>' % cell)
        h.append("</table>")

    section("Revise today", ' <span style="color:%s;font-weight:400;">(%d)</span>' % (ink3, len(due_now)))
    if not due_now:
        h.append('<p style="margin:0;color:%s;font-size:14px;">Nothing due today.</p>' % ink2)
    for rid, step, due, hard in due_now[:MAX_REVISE]:
        it = items[rid]
        late = (today - due).days
        bits = [esc(it["s"] + " · " + it["g"]), "revision %d of %d" % (step + 1, len(intervals))]
        if late > 0:
            bits.append("%d day%s late" % (late, "" if late == 1 else "s"))
        if hard:
            bits.append('<span style="color:%s;">struggled ×%d</span>' % (crit, hard))
        h.append('<div style="padding:8px 0;border-bottom:1px solid #E6EBF2;font-size:14px;">')
        title = esc(it["t"])
        if it.get("lc"):
            title = '<a href="https://leetcode.com/problems/%s/" style="color:%s;">%s</a>' % (esc(it["lc"]), accent, title)
        h.append('<div style="font-weight:600;">%s</div>' % title)
        h.append('<div style="color:%s;font-size:13px;">%s</div>' % (ink3, " · ".join(bits)))
        if notes.get(rid, "").strip():
            h.append('<div style="margin-top:4px;padding:6px 8px;background:%s;border-radius:4px;color:%s;">Your note: %s</div>' % (soft, ink, esc(notes[rid].strip())))
        h.append("</div>")
    if len(due_now) > MAX_REVISE:
        h.append('<p style="margin:6px 0 0;font-size:14px;color:%s;">And %d more on the Revise tab.</p>' % (ink2, len(due_now) - MAX_REVISE))
    h.append('<p style="margin:8px 0 0;font-size:13px;color:%s;">Coming up: %d tomorrow, %d in the next 7 days.</p>' % (ink3, tomorrow_n, week_n))

    if steps:
        section("Companies")
        h.append('<ul style="margin:0;padding-left:20px;font-size:14px;">')
        for nd, name, label in steps:
            when = "Overdue" if nd < today else "Today" if nd == today else short(nd)
            color = crit if nd < today else ink
            h.append('<li><span style="color:%s;font-weight:600;">%s:</span> %s%s</li>' % (color, esc(when), esc(name), (" · " + esc(label)) if label else ""))
        h.append("</ul>")
    if miles:
        section("Key dates")
        h.append('<ul style="margin:0;padding-left:20px;font-size:14px;">' + "".join("<li><strong>%s</strong>: %s</li>" % (esc(short(m[0])), esc(m[1])) for m in miles) + "</ul>")
    if day_n > 1:
        h.append('<p style="margin:18px 0 0;font-size:14px;color:%s;">Yesterday: %d plan task%s and %d question%s ticked, %d revision%s done.</p>' % (ink2, plan_y, "" if plan_y == 1 else "s", items_y, "" if items_y == 1 else "s", revised_y, "" if revised_y == 1 else "s"))
    h.append('<p style="margin:20px 0 12px;"><a href="%s/#today" style="display:inline-block;background:%s;color:#FFFFFF;text-decoration:none;padding:10px 16px;border-radius:4px;font-weight:600;">Open your tracker</a> &nbsp; <a href="%s/#revise" style="color:%s;">Revise tab</a></p>' % (esc(plan["site"]), accent, esc(plan["site"]), accent))
    h.append("</div></div>")
    return subject, text, "\n".join(h)


def send(subject, text, html_body, address, password):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr(("Offer Sprint", address))
    msg["To"] = address
    msg["Message-ID"] = make_msgid(domain="offer-sprint.local")
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=60) as s:
        s.login(address, password.replace(" ", ""))
        s.send_message(msg)


def wait_seconds(now, run_number=0):
    """How long a scheduled run starting now waits before sending: 0 from 06:25 on, None when it is too early.

    Runs waiting at the same time wake a minute apart, so the first has recorded its email before the next one looks."""
    now = now.astimezone(IST)
    left = (dt.datetime.combine(now.date(), SEND_AT, IST) - now).total_seconds()
    if left <= 0:
        return 0
    if left > WAIT_AT_MOST.total_seconds():
        return None
    return int(left) + 1 + run_number % 3 * 60


def wait_for_morning():
    """The first job of a run: tells the second one whether to send (go=yes or go=no)."""
    go = True
    if scheduled():
        now = dt.datetime.now(IST)
        number = os.environ.get("GITHUB_RUN_NUMBER", "")
        secs = wait_seconds(now, int(number) if number.isdigit() else 0)
        if secs is None:
            say("Too early: a later run sends today's email.")
            go = False
        elif secs:
            try:
                plan = get_json(SITE + "/plan.json")
                go = plan["start"] <= now.date().isoformat() <= plan["end"]
            except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
                pass  # can't tell: wait anyway, the sending job checks again
            if go:
                say("Waiting until 06:25 India time.")
                time.sleep(secs)
            else:
                say("No email today: outside the sprint.")
    output("go", "yes" if go else "no")
    return 0


def output(name, value):
    """Hands a value to the run's next job on GitHub."""
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write("%s=%s\n" % (name, value))


def scheduled():
    return os.environ.get("GITHUB_EVENT_NAME") == "schedule"


def failed(msg):
    """Says why nothing was sent and fails the run, so GitHub tells the owner. The hourly runs after 09:00 India time try
    again without failing: two or three notices a day are enough."""
    say(msg)
    return 0 if scheduled() and dt.datetime.now(IST).hour >= 9 else 1


def record(key, since, mark):
    """Saves the mark that says which day's email went. Tries for about a minute and a half; returns what went wrong."""
    for pause in (0, 5, 20, 60):
        time.sleep(pause)
        try:
            # The plain format works with every version of the site (the server stamps it with its own time).
            get_json(SITE + "/api/state", key=key, body={"since": since, "changes": {"meta/email": mark}})
            return None
        except (urllib.error.URLError, OSError, ValueError) as e:
            problem = type(e).__name__
    return problem


def main():
    ap = argparse.ArgumentParser(description="Email the day's plan from the Offer Sprint tracker.")
    ap.add_argument("--wait", action="store_true", help="Only wait for the send time (the first job on GitHub).")
    ap.add_argument("--date", help="Pretend today is this date (YYYY-MM-DD).")
    ap.add_argument("--plan", help="Read plan.json from this file instead of the site.")
    ap.add_argument("--state", help="Read saved progress from this file (an /api/state answer) instead of the site.")
    ap.add_argument("--out", help="Write the email as HTML to this file and send nothing.")
    ap.add_argument("--force", action="store_true", help="Send even if today's email already went.")
    args = ap.parse_args()
    if args.wait:
        return wait_for_morning()
    force = args.force or os.environ.get("FORCE", "").lower() == "true"
    # A test send for another date (PLAN_DATE from the manual run form) is marked [Test], skips the
    # once-a-day check and is not recorded, so it never stops that day's real email.
    test_date = os.environ.get("PLAN_DATE", "").strip()
    if test_date:
        try:
            day(test_date)
        except ValueError:
            say("PLAN_DATE must look like 2026-12-18.")
            return 1
    if scheduled() and dt.datetime.now(IST).time() < SEND_AT:
        say("Too early: a later run sends today's email.")  # started just before midnight: it is already the next day
        return 0
    override = args.date or test_date
    today = day(override) if override else dt.datetime.now(IST).date()
    key = os.environ.get("SYNC_KEY", "").strip()

    try:
        if args.plan:
            with open(args.plan, encoding="utf-8") as f:
                plan = json.load(f)
        else:
            plan = get_json(SITE + "/plan.json")
    except urllib.error.HTTPError as e:
        return failed("Could not read the plan: HTTP %d." % e.code)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return failed("Could not read the plan: %s." % type(e).__name__)
    if not plan["start"] <= today.isoformat() <= plan["end"]:
        say("No email: %s is outside the sprint (%s to %s)." % (today.isoformat(), plan["start"], plan["end"]))
        return 0

    try:
        if args.state:
            with open(args.state, encoding="utf-8") as f:
                state = json.load(f)
        else:
            if not key:
                return failed("SYNC_KEY is not set, so saved progress can't be read.")
            state = get_json(SITE + "/api/state?since=0", key=key)
    except urllib.error.HTTPError as e:
        return failed("Could not read the site: HTTP %d." % e.code)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return failed("Could not read the site: %s." % type(e).__name__)

    docs = {p: d["v"] for p, d in (state.get("docs") or {}).items() if isinstance(d, dict) and isinstance(d.get("v"), dict)}
    sent = docs.get("meta/email") or {}
    if sent.get("last") == today.isoformat() and not force and not args.out and not test_date:
        say("Today's email already went.")
        return 0

    out = compose(plan, docs, today)
    if out is None:
        say("No email: %s is outside the sprint (%s to %s)." % (today.isoformat(), plan["start"], plan["end"]))
        return 0
    subject, text, html_body = out
    if test_date:
        subject = "[Test] " + subject

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write("<!doctype html><meta charset=\"utf-8\"><title>" + esc(subject) + "</title>" + html_body)
        say("Wrote the email to " + args.out + " (nothing sent). Subject: " + subject)
        return 0

    address = os.environ.get("GMAIL_ADDRESS", "").strip()
    password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not address or not password:
        return failed("GMAIL_ADDRESS or GMAIL_APP_PASSWORD is not set.")

    # The day is marked as sent first. If the site can't save that, every hourly run would send the email again, so only
    # the runs that waited for the send time still send it.
    keep, problem = bool(key) and not args.state and not test_date, None
    if keep:
        problem = record(key, state.get("rev", 0), {"last": today.isoformat(), "at": dt.datetime.now(dt.timezone.utc).isoformat()})
        if problem and scheduled() and dt.datetime.now(IST).time() >= dt.time(7, 0):
            return failed("Not sent: the site could not save that it goes out (%s)." % problem)
    try:
        send(subject, text, html_body, address, password)
    except (smtplib.SMTPException, OSError) as e:
        if keep and not problem:
            record(key, state.get("rev", 0), sent or {"last": ""})  # not sent after all: a later run tries again
        refused = isinstance(e, smtplib.SMTPAuthenticationError)
        return failed("Gmail refused the sign-in. Check the app password." if refused else "Could not send: %s." % type(e).__name__)
    say("Sent a test plan for another date." if test_date else "Sent today's plan.")
    if not test_date:
        output("sent", "yes")  # lets the keepalive job run (see the workflow)
    if problem:
        say("The site could not save that it went (%s)." % problem)
    return 0


if __name__ == "__main__":
    sys.exit(main())
