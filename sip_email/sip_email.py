# !/usr/bin/env python

"""
This plugin sends email to google gmail
Runs under Python3.

to set up a a local SMTP debugging server in a separate terminal instance:
sudo python -m smtpd -c DebuggingServer -n localhost:1025
"""

# standard library imports
import json
import re
import smtplib
import ssl
import time
from collections import deque
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from operator import itemgetter

import gv  # Get access to SIP's settings
import web

# local module imports
from blinker import signal
from core import schedule_report
from helpers import (
    get_duration,
    prog_name,
    read_log,
    seconds_to_time_str,
    time_str_to_seconds,
)
from i18n import _
from sip import template_render
from urls import urls  # Get access to SIP's URLs
from webpages import ProtectedPage

# Add a new url to open the data entry page.
# fmt: off
urls.extend(
    [
        "/emls", "plugins.sip_email.settings",
        "/emljson", "plugins.sip_email.settings_json",
        "/emlu", "plugins.sip_email.update",
        "/emltst", "plugins.sip_email.send_test_email",
    ]
)
# fmt: on

# Add this plugin to the home page plugins menu
gv.plugin_menu.append([_("Email settings"), "/emls"])

sent = 0
send_lst = []
status = ""
stn_sum = 0
p_name = ""
pnum = 0
Lt = time.localtime(gv.now)


class EmailConfigurationError(Exception):
    """Raised when the e-mail plug-in is not configured."""


################################################################################
# Local constants:                                                             #
################################################################################

SIGNAL_TIMEOUT = 2


################################################################################
# Helper functions:                                                            #
################################################################################


class SignalBarrier:
    def __init__(
        self,
        gate_name: str,
        process_name: str,
        window: float,
        callback,
        on_timeout=None,
    ) -> None:
        self.gate_sig = signal(gate_name)
        self.process_sig = signal(process_name)
        self.window = window
        self.callback = callback
        self.on_timeout = on_timeout

        self.gate_data = None
        self.gate_timestamp = None
        self.pending_processes = deque()  # Stores (timestamp, sender, kwargs)

        self.gate_sig.connect(self._on_gate, weak=False)
        self.process_sig.connect(self._on_process, weak=False)

    def _prune_pending(self, now):
        """Remove buffered process_sig events older than the window."""
        expired = []
        while (
            self.pending_processes
            and (now - self.pending_processes[0][0]) > self.window
        ):
            _, sender, kwargs = self.pending_processes.popleft()
            expired.append((sender, kwargs))
        if expired and self.on_timeout:
            self.on_timeout(expired)

    def _on_gate(self, sender, **kwargs):
        now = time.monotonic()
        self.gate_data = (sender, kwargs)
        self.gate_timestamp = now

        # Discard any buffered process_sig events that arrived too early
        self._prune_pending(now)

        # Immediately process all valid process_sig events that arrived just before gate_sig
        while self.pending_processes:
            _, proc_sender, proc_kwargs = self.pending_processes.popleft()
            self.callback(
                {
                    self.gate_sig: self.gate_data,
                    self.process_sig: (proc_sender, proc_kwargs),
                }
            )

    def _on_process(self, sender, **kwargs):
        now = time.monotonic()

        # Gate is already open and within window -> process immediately
        if (
            self.gate_timestamp is not None
            and (now - self.gate_timestamp) <= self.window
        ):
            self.callback(
                {
                    self.gate_sig: self.gate_data,
                    self.process_sig: (sender, kwargs),
                }
            )
        # Gate is closed or expired -> clear stale gate and buffer this event
        else:
            if self.gate_timestamp is not None:
                self._reset_gate()
            self._prune_pending(now)
            self.pending_processes.append((now, sender, kwargs))

    def _reset_gate(self):
        self.gate_data = None
        self.gate_timestamp = None


def get_email_options():
    """Returns options data from file if it exists
        or creates a new file with empty values.
    ."""
    global send_lst
    try:
        with open("./data/sip_email.json", "r") as f:  # Read the settings from file
            email_dat = json.load(f)
    except OSError:  #  if file not found
        email_dat = {
            "sendList": "",
            "emlSender": "",
            "appPwd": "",
            "sendTo": "",
            "smtpServer": "smtp.gmail.com",
            "smtpPort": 465,
        }
        with open("./data/sip_email.json", "w") as f:
            json.dump(email_dat, f, indent=4, sort_keys=True)
    email_dat["status"] = ""
    email_dat["appPwd"] = "".join(email_dat["appPwd"].split()) # Remove whitespaces
    send_lst = email_dat["sendList"]
    return email_dat


def email(subject: str, message_str: str):  #  Send an email message
    """Send email"""
    email_dat = get_email_options()
    # fmt: off
    if not (email_dat["emlSender"]
        and email_dat["appPwd"] 
        and email_dat["sendTo"] 
        ):
    # fmt: on
        raise ValueError("E-mail plug-in is not properly configured!")

    mail_from = email_dat["emlSender"]  # Gmail address
    app_pwd = email_dat["appPwd"]  # Gmail app password
    mail_to = email_dat["sendTo"]  # Recipient address (can be same as mail_from)
    smtp_server = email_dat["smtpServer"] # SMTP server
    port = email_dat["smtpPort"] # SMTP port

    msg = EmailMessage()
    msg.set_content(message_str)
    msg["Subject"] = subject
    msg["From"] = mail_from
    msg["To"] = mail_to      

    app_pwd = "".join(app_pwd.split()) # Remove whitespaces
    plugin_name = "SIP Email plugin"
    try:
        context = ssl.create_default_context() # Create a secure SSL context
        with smtplib.SMTP_SSL(smtp_server, port, context=context) as server:
            server.login(mail_from, app_pwd)
   #         server.sendmail(mail_from, mail_to, message_str.as_string())
            server.send_message(msg)
    except smtplib.SMTPException as err:
        print(f"{plugin_name}: SMTP error: {err}")
    except OSError as err:
        print(f"{plugin_name}: Network error: {err}")


################################################################################
# Message functions:                                                                   #
################################################################################


def send_restart_notice():  # Notice 1
    if "1" in send_lst:
        global sent
        if not sent:
            subject = "SIP has restarted"
            message = f"SIP restarted on {time.strftime('%d.%m.%Y at %H:%M:%S', time.localtime(time.time()))} \n"
            message += "This could indicate a loss of power or other problem. \n\n"
            message += "In case running or scheduled programs were interrupted please check SIP's log page.\n"
            message += (
                "The last 5 log entries are shown below for quick reference. \n\n"
            )
            message += "Date\t\tStartTime\tDuration\tProgram\tStation\n"
            try:
                with open("./data/log.json") as logf:
                    i = 0
                    while i < 5:
                        line_dict = json.loads(logf.readline())
                        message += f"{line_dict['date']}\t{line_dict['start']}\t{line_dict['duration']}\t\t{line_dict['program']}\t{gv.snames[line_dict['station']]}\n"
                        i += 1
            except OSError:
                pass
            email(subject, message)
            sent = 1


def email_program_started(results):  # Notice 2
    if not "2" in send_lst:
        return

    __, proc_kwargs = results[_program_started_barrier.process_sig]
    pnum = proc_kwargs["pnum"]

    if not pnum:
        return

    # Use station schedules from now today and tomorrow
    event_s = gv.now
    one_day = timedelta(days=1)
    today = date.today()
    tomorrow = today + one_day
    end_of_day_s = int(
        datetime.combine(today, datetime.max.time(), tzinfo=gv.tz_info).timestamp()
    )
    options = {"scope": "active-upcoming", "pNames": "False"}
    schedule = []
    p_schedule = []
    p_cycle = 0
    overnight = False
    gap = False
    masid = gv.sd["mas"] - 1 if gv.sd["mas"] else None
    previous_stop = 0
    station_delay = max(gv.sd["sdt"], 0)

    for day in [today, tomorrow]:
        options["date"] = day.isoformat()
        json_report = schedule_report(options)
        schedule = json.loads(json_report).get("schedule", [])
        schedule.sort(key=itemgetter(0, 1))

        for period in schedule:
            start, stop, sid, p_pnum, cycle, *__ = period
            if p_pnum != pnum or sid == masid:  # Skip other programs or master
                continue

            start_s = start[0]
            # Detect next programs occurence, check for gap between stop of previous period with start of this one
            if previous_stop and previous_stop < start_s - station_delay:
                gap = True
                break

            stop_s = stop[0] if stop is not None else float("inf")

            p_schedule.append([start_s, stop_s, sid])
            previous_stop = stop_s
            p_cycle = max(cycle, p_cycle)
            if stop_s > end_of_day_s and stop is not None:  # Program runs overnight
                overnight = True

        if gap or not overnight:
            break

    p_schedule.sort(key=itemgetter(0, 1))

    # remove duplicate
    seen = set()
    u_schedule = []
    for s in p_schedule:
        key = tuple(s)
        if key not in seen:
            seen.add(key)
            u_schedule.append(s)

    if not len(u_schedule):  # No schedule for this program !?
        return

    event_dt = datetime.fromtimestamp(event_s, tz=gv.tz_info)
    event_date_str = event_dt.date().isoformat()
    event_time_str = event_dt.strftime("%H:%M")

    # Message title and header
    p_name = prog_name(pnum, False)
    if p_name:
        subject = f"SIP {p_name} program started."
        message = (
            f"The {p_name} program started {event_date_str} at {event_time_str}.\n"
        )
    else:
        subject = f"SIP program {pnum} started."
        message = f"Program {pnum} started {event_date_str} at {event_time_str}.\n"

    if gv.pd[pnum - 1]["cycle_min"]:  # Add cycle number for reccuring programs
        p_cycle_str = str(p_cycle) if p_cycle else "---"
        message += f"Reccuring cycle {p_cycle_str}\n"
    message += "\nScheduled in this program:\n"

    # Message content
    p_date_str = event_date_str
    for period in u_schedule:
        start_s, stop_s, sid = period
        duration, continuous = get_duration(start_s, stop_s)
        start_dt = datetime.fromtimestamp(start_s, tz=gv.tz_info)
        start_date_str = start_dt.date().isoformat()
        start_time_str = start_dt.strftime("%H:%M:%S")

        if p_date_str != start_date_str:
            p_date_str = start_date_str
            message += f"\n** Starting {p_date_str}\n"

        if continuous:
            message += (
                f"- station {gv.snames[sid]}: from {start_time_str} indefinitely\n"
            )
        else:
            duration_str = seconds_to_time_str(duration)
            message += f"- station {gv.snames[sid]}: from {start_time_str} for {duration_str}\n"

    email(subject, message)


def email_program_started_timeout(stale_data):
    print(
        "WARNING: SIP email plugin - Program started event timed out waiting for Schedule report update"
    )


# Combine signals for program started data processing - needs schedule reporter be ready for update
_program_started_barrier = SignalBarrier(
    "schedule_updated",
    "program_started",
    SIGNAL_TIMEOUT,
    email_program_started,
    email_program_started_timeout,
)


def email_program_completed(results):  # Notice 3
    if not "3" in send_lst:
        return

    __, proc_kwargs = results[_program_completed_barrier.process_sig]
    pnum = proc_kwargs["pnum"]

    if not pnum:
        return

    event_s = gv.now

    one_day = timedelta(days=1)
    today = date.today()
    yesterday = today - one_day
    p_schedule = []
    records = read_log()  # Collect the ended station schedules from the logs
    masid = gv.sd["mas"] - 1 if gv.sd["mas"] else None

    for period in records:
        start_date_str = period["date"]
        start_d = date(*map(int, period["date"].split("-")))
        if start_d not in [today, yesterday]:  # Skip older logs from now on
            break

        p_pnum = int(period.get("program_index", None))
        if p_pnum != pnum:  # Skip other programs
            continue

        sid = period["station"]
        if sid == masid:  # Skip master
            continue

        start_time_str = period["start"]
        start_s = int(
            datetime.strptime(
                start_date_str + " " + start_time_str, "%Y-%m-%d %H:%M:%S"
            ).timestamp()
        )
        duration_str = period["duration"]
        duration = time_str_to_seconds(duration_str)
        stop_s = start_s + duration

        adjustment = period["adjustment"]

        start_d = datetime.fromtimestamp(start_s, tz=gv.tz_info).date()
        p_schedule.append(
            [
                start_s,
                stop_s,
                start_date_str,
                start_time_str,
                duration_str,
                adjustment,
                sid,
            ]
        )

    if not len(p_schedule):  # No schedule for this program !?
        return

    # Sort backward by stop, start time (LIFO)
    p_schedule.sort(key=itemgetter(1, 0), reverse=True)

    # Retain contiguous / overlapping periods
    p_schedule_group = []
    previous_start = 0
    station_delay = max(gv.sd["sdt"], 0)

    for period in p_schedule:
        start_s, stop_s, *__ = period
        if (
            previous_start != 0 and previous_start > stop_s + station_delay
        ):  # Gap between periods
            break
        p_schedule_group.append(period)
        previous_start = (
            min(previous_start, start_s) if previous_start != 0 else start_s
        )

    # Sort by start time
    p_schedule_group.sort(key=itemgetter(0, 1))

    event_dt = datetime.fromtimestamp(event_s, tz=gv.tz_info)
    event_date_str = event_dt.date().isoformat()
    event_time_str = event_dt.strftime("%H:%M")

    # Message title and header
    p_name = prog_name(pnum)
    if p_name:
        subject = f"SIP {p_name} program completed."
        message = (
            f"The {p_name} program completed {event_date_str} at {event_time_str}.\n\n"
        )
    else:
        subject = f"SIP program {pnum} completed."
        message = f"Program {pnum} completed {event_date_str} at {event_time_str}.\n\n"
    message += "Stations logged in this program:\n"

    # Message content
    p_date_str = event_date_str
    for period in p_schedule_group:
        *__, start_date_str, start_time_str, duration_str, adjustment, sid = period
        if p_date_str != start_date_str:
            p_date_str = start_date_str
            message += f"\nStarted {p_date_str}\n"
        message += f"- station {gv.snames[sid]}: from {start_time_str} for {duration_str} ({adjustment}%)\n"

    email(subject, message)


def email_program_completed_timeout(stale_data):
    print(
        "WARNING: SIP email plugin - Program completed event timed out waiting for station Log update"
    )


# Combine signals for program completed data processing - needs new station logs data be ready to read
_program_completed_barrier = SignalBarrier(
    "station_log_added",
    "program_completed",
    SIGNAL_TIMEOUT,
    email_program_completed,
    email_program_completed_timeout,
)


def email_rain_delay_expired(name, **kw):  # Notice 4
    if "4" in send_lst:
        subject = "SIP Rain delay has expired"
        message = f"SIP's manually set rain delay expired on {time.strftime('%d.%m.%Y at %H:%M:%S', time.localtime(time.time()))}.\n"
        message += "Scheduled irrigation programs are now active."
        email(subject, message)


_delay_expired = signal("rain_delay_change")
_delay_expired.connect(email_rain_delay_expired)


def email_rain_sensor(name, **kw):  # Notice 5 and 6
    if "5" in send_lst or "6" in send_lst:
        if gv.sd["rs"] and "5" in send_lst:
            subject = "SIP rain sensor on"
            message = f"SIP's rain sensor detected rain 0n {time.strftime('%d.%m.%Y at %H:%M:%S', time.localtime(time.time()))}.\n"
            message += "Stations controlled by rain sensor are now on hold"
            email(subject, message)
        elif not gv.sd["rs"] and "6" in send_lst:
            subject = "SIP rain sensor off"
            message = f"SIP's rain sensor stopped suppressing stations on {time.strftime('%d.%m.%Y at %H:%M:%S', time.localtime(time.time()))}.\n"
            message += "Station controlled by rain sensor are now active"
            email(subject, message)


_rain_sensor = signal("rain_changed")
_rain_sensor.connect(email_rain_sensor)


def plugin_alert(name, **kw):  # Notice 7
    """
    Sends an alert generated by another plugin
    and received via a blinker signal
    """
    if "7" in send_lst:
        if kw["subj"]:
            subject = kw["subj"]
        else:
            subject = "SIP alert!"
        if kw["msg"]:
            message = kw["msg"]
        else:
            message = (
                "SIP plugin "
                + name
                + " has reported a problem. Please check your system"
            )
        email(subject, message)


_plugin_alarm = signal("email_alert")  # expected blinker signal name from plugin
_plugin_alarm.connect(
    plugin_alert
)  # Run plugin_alert() to send email when signal is received.


################################################################################
# Web pages:                                                                   #
################################################################################


class settings(ProtectedPage):
    """Load an html page for entering email settings."""

    def GET(self):
        opts = get_email_options()
        if status:
            opts["status"] = status
        return template_render.sip_email(opts)  # type: ignore


class update(ProtectedPage):
    """Save user input to email.json file."""

    def GET(self):
        global status
        status = ""
        qdict = web.input()
        qdict["appPwd"] = "".join(qdict["appPwd"].split()) # Remove whitespaces
        with open("./data/sip_email.json", "w") as f:  # write the settings to file
            json.dump(qdict, f, indent=4, sort_keys=True)
        raise web.seeother("/emls")


class send_test_email(ProtectedPage):
    """Send test email"""

    def GET(self):
        global status
        status = ""
        regex = re.compile(
            r"([A-Za-z0-9]+[.-_])*[A-Za-z0-9]+@[A-Za-z0-9-]+(\.[A-Z|a-z]{2,})+"
        )
        opts = get_email_options()
        mail_from = opts["emlSender"]
        mail_to = opts["sendTo"]

        if not re.fullmatch(regex, mail_from):
            status = "Sender email address appears to be invalid\n"
        if not re.fullmatch(regex, mail_to):
            status = "Send-to email address appears to be invalid\n"

        subject = "SIP test message"
        message = "The sip_email plugin is set up and working properly"

        try:
            email(subject, message)
        except Exception as e:
            status += "email failed " + str(e)
        else:
            status = "Test message was sent"
        raise web.seeother("/emls")


get_email_options()
send_restart_notice()
