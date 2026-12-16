#!/usr/bin/python3
"""Tuxsitter - panel indicator for the child account (remaining time, warnings, extra time,
cover screen when time is up)."""
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402
from i18n import _, N_  # noqa: E402

import gi  # noqa: E402
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gtk, Gdk, GLib  # noqa: E402

# Which panel icon to use: XApp on desktops with an XApp panel applet (Cinnamon, MATE, Xfce),
# AppIndicator everywhere else (Ubuntu's GNOME shows AppIndicators, but not XApp icons on Wayland).
XAPP_DESKTOPS = ("CINNAMON", "X-CINNAMON", "MATE", "XFCE")


def wants_xapp(desktop):
    return any(d.upper() in XAPP_DESKTOPS for d in (desktop or "").split(":"))


def load_xapp():
    try:
        gi.require_version("XApp", "1.0")
        from gi.repository import XApp as mod
        return mod
    except (ValueError, ImportError):
        return None


def load_appindicator():
    for ns in ("AyatanaAppIndicator3", "AppIndicator3"):
        try:
            gi.require_version(ns, "0.1")
            return getattr(__import__("gi.repository", fromlist=[ns]), ns)
        except (ValueError, ImportError):
            pass
    return None


XApp = AppIndicator = None
if wants_xapp(os.environ.get("XDG_CURRENT_DESKTOP")):
    XApp = load_xapp()
if XApp is None:
    AppIndicator = load_appindicator()
if XApp is None and AppIndicator is None:
    XApp = load_xapp()
try:
    gi.require_version("Notify", "0.7")
    from gi.repository import Notify
    Notify.init("Tuxsitter")
except (ValueError, ImportError):
    Notify = None

WARN_AT = (15 * 60, 5 * 60, 60)
REASONS = {
    "limit": N_("Your screen time for today is used up."),
    "window": N_("This is not screen time right now."),
    "locked": N_("The computer is locked for today."),
}


def reason_text(reason, default=""):
    return _(REASONS[reason]) if reason in REASONS else default

CSS = b"""
.ks-count { font-size: 30pt; font-weight: bold; }
.ks-title { font-size: 15pt; font-weight: bold; }
.ks-cover-title { font-size: 22pt; font-weight: bold; }
"""


def notify(title, body, urgent=False):
    if Notify is None:
        return
    try:
        n = Notify.Notification.new(title, body, "tuxsitter")
        if urgent:
            n.set_urgency(Notify.Urgency.CRITICAL)
        n.show()
    except GLib.Error:
        pass


def lbl(text, css=None, wrap=True):
    l = Gtk.Label(label=text, xalign=0.5, justify=Gtk.Justification.CENTER)
    l.set_line_wrap(wrap)
    l.set_max_width_chars(46)
    if css:
        l.get_style_context().add_class(css)
    return l


class ExtraTimeBox(Gtk.Box):
    """Enter the parent PIN -> extra time."""

    def __init__(self, on_done):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.on_done = on_done
        h = Gtk.Box(spacing=6, homogeneous=True)
        self.radios = {}
        grp = None
        for m in (15, 30, 60):
            rb = Gtk.RadioButton.new_with_label_from_widget(grp, "+%s" % C.fmt_duration(m * 60))
            rb.set_mode(False)
            grp = grp or rb
            self.radios[m] = rb
            h.pack_start(rb, True, True, 0)
        self.radios[30].set_active(True)
        self.pin = Gtk.Entry(placeholder_text=_("Parent PIN"), visibility=False,
                             input_purpose=Gtk.InputPurpose.PIN, max_length=8, xalign=0.5)
        self.pin.connect("activate", self.submit)
        btn = Gtk.Button(label=_("Unlock"))
        btn.get_style_context().add_class("suggested-action")
        btn.connect("clicked", self.submit)
        self.msg = lbl("")
        self.pack_start(h, False, False, 0)
        self.pack_start(self.pin, False, False, 0)
        self.pack_start(btn, False, False, 0)
        self.pack_start(self.msg, False, False, 0)

    def submit(self, *_args):
        minutes = next(m for m, rb in self.radios.items() if rb.get_active())
        try:
            r = C.request({"cmd": "extra", "pin": self.pin.get_text(), "minutes": minutes})
        except (OSError, ValueError):
            r = None
        self.pin.set_text("")
        if r and r.get("ok"):
            self.msg.set_text("")
            notify(_("Extra time"), _("+{time} unlocked.").format(time=C.fmt_duration(minutes * 60)))
            self.on_done()
        else:
            self.msg.set_text(C.error_text(r))


class ExtraDialog(Gtk.Window):
    def __init__(self):
        super().__init__(title=_("More time"))
        self.set_position(Gtk.WindowPosition.CENTER)
        self.set_resizable(False)
        self.set_keep_above(True)
        self.set_icon_name("tuxsitter")
        b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=20)
        b.pack_start(lbl(_("More time"), "ks-title"), False, False, 0)
        b.pack_start(lbl(_("Ask your parents - they can unlock extra time here with their PIN.")),
                     False, False, 0)
        b.pack_start(ExtraTimeBox(self.destroy), False, False, 0)
        self.add(b)
        self.show_all()


class EndWindow(Gtk.Window):
    """Shown when time is up - with a countdown until logout."""

    def __init__(self, tray):
        super().__init__(title=_("Time is up"))
        self.tray = tray
        self.set_position(Gtk.WindowPosition.CENTER_ALWAYS)
        self.set_keep_above(True)
        self.set_deletable(False)
        self.set_resizable(False)
        self.set_icon_name("tuxsitter")
        self.stick()
        b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=24)
        self.reason = lbl("", "ks-title")
        self.count = lbl("", "ks-count")
        self.info = lbl("")
        b.pack_start(self.reason, False, False, 0)
        b.pack_start(self.count, False, False, 0)
        b.pack_start(self.info, False, False, 0)
        exp = Gtk.Expander(label=_("Parents: unlock more time"))
        exp.add(ExtraTimeBox(self.tray.refresh))
        b.pack_start(exp, False, False, 6)
        self.add(b)
        self.deadline = None

    def update(self, st):
        self.reason.set_text(reason_text(st.get("reason"), _("Your time is up.")))
        self.deadline = time.monotonic() + (st.get("ending_in") or 0)
        nxt = C.next_text(st)
        txt = _("Save your work now - you will be logged out shortly.")
        if nxt:
            txt += "\n" + _("Next screen time: {when}.").format(when=nxt)
        self.info.set_text(txt)
        self.tick()

    def tick(self):
        if self.deadline is None:
            return
        left = max(0, int(self.deadline - time.monotonic()))
        self.count.set_text("0:%02d" % left if left < 60 else "%d:%02d" % divmod(left, 60))


def can_cover():
    """The cover screen needs X11: on Wayland a client cannot grab keyboard and mouse, so the
    child could simply switch away. There the usual countdown and logout are used."""
    display = Gdk.Display.get_default()
    return display is not None and display.__gtype__.name == "GdkX11Display"


class CoverWindow(Gtk.Window):
    """Time is up (cover mode): covers the whole screen and takes keyboard and mouse.
    Apps and games keep running behind it; the parent PIN unlocks more time."""

    def __init__(self, tray):
        super().__init__(title=_("Time is up"))
        self.tray = tray
        self.grabbed = False
        self.set_decorated(False)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_icon_name("tuxsitter")
        self.stick()
        self.fullscreen()
        self.get_style_context().add_class("ks-cover")
        self.connect("delete-event", lambda *_args: True)          # Alt+F4 does nothing
        self.connect("focus-out-event", lambda *_args: GLib.idle_add(self.bring_back) and False)
        self.connect("grab-broken-event", self.on_grab_broken)
        self.connect("map-event", lambda *_args: self.grab() and False)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_halign(Gtk.Align.CENTER)
        box.set_valign(Gtk.Align.CENTER)
        box.set_size_request(380, -1)
        self.reason = lbl("", "ks-cover-title")
        self.info = lbl("")
        box.pack_start(Gtk.Image.new_from_icon_name("tuxsitter", Gtk.IconSize.DIALOG), False, False, 0)
        box.pack_start(self.reason, False, False, 0)
        box.pack_start(self.info, False, False, 0)
        box.pack_start(lbl(_("More time can be unlocked with the parent PIN.")), False, False, 8)
        self.extra = ExtraTimeBox(self.tray.refresh)
        box.pack_start(self.extra, False, False, 0)
        out = Gtk.Button(label=_("Log out"))
        out.set_relief(Gtk.ReliefStyle.NONE)
        out.connect("clicked", self.on_logout)
        box.pack_start(out, False, False, 16)
        self.add(box)

    def update(self, st):
        self.reason.set_text(reason_text(st.get("reason"), _("Your time is up.")))
        txt = _("Everything keeps running in the background.")
        nxt = C.next_text(st)
        if nxt:
            txt += "\n" + _("Next screen time: {when}.").format(when=nxt)
        self.info.set_text(txt)

    def grab(self):
        win = self.get_window()
        if win is None or self.grabbed:
            return False
        seat = Gdk.Display.get_default().get_default_seat()
        # fails while another program (e.g. a game) still holds the mouse - retried every second
        r = seat.grab(win, Gdk.SeatCapabilities.ALL, True, None, None, None, None)
        self.grabbed = (r == Gdk.GrabStatus.SUCCESS)
        if self.grabbed:
            self.extra.pin.grab_focus()
        return False

    def on_grab_broken(self, *_args):
        self.grabbed = False
        return False

    def bring_back(self):
        self.grabbed = False
        self.present()
        self.grab()
        return False

    def tick(self):
        if not self.grabbed or not self.is_active():
            self.bring_back()

    def on_logout(self, *_args):
        sid = os.environ.get("XDG_SESSION_ID")
        subprocess.Popen(["loginctl", "terminate-session", sid] if sid else
                         ["loginctl", "terminate-user", str(os.getuid())])


class Tray:
    def __init__(self):
        self.status = {}
        self.warned = set()
        self.warn_day = None
        self.end_win = None
        self.cover_win = None
        self.icon = None
        self.menu = Gtk.Menu()
        self.m_time = Gtk.MenuItem(label="…")
        self.m_time.set_sensitive(False)
        self.m_window = Gtk.MenuItem(label="")
        self.m_window.set_sensitive(False)
        m_extra = Gtk.MenuItem(label=_("Ask for more time…"))
        m_extra.connect("activate", lambda *_args: ExtraDialog())
        for it in (self.m_time, self.m_window, Gtk.SeparatorMenuItem(), m_extra):
            self.menu.append(it)
        self.menu.show_all()
        self.refresh()
        GLib.timeout_add_seconds(5, self.refresh)
        GLib.timeout_add(1000, self.tick)

    # ---- panel icon ------------------------------------------------------
    def ensure_icon(self):
        if self.icon is not None:
            return
        if XApp is not None:
            self.icon = XApp.StatusIcon()
            self.icon.set_icon_name("tuxsitter-symbolic")
            self.icon.set_primary_menu(self.menu)
            self.icon.set_secondary_menu(self.menu)
            self.kind = "xapp"
        elif AppIndicator is not None:
            self.icon = AppIndicator.Indicator.new("tuxsitter", "tuxsitter-symbolic",
                                                   AppIndicator.IndicatorCategory.APPLICATION_STATUS)
            self.icon.set_status(AppIndicator.IndicatorStatus.ACTIVE)
            self.icon.set_menu(self.menu)
            self.kind = "appind"
        else:
            self.icon = Gtk.StatusIcon.new_from_icon_name("tuxsitter")
            self.icon.connect("popup-menu", lambda i, b, t: self.menu.popup(None, None, None, None, b, t))
            self.icon.connect("activate", lambda *_args: self.menu.popup(None, None, None, None, 0,
                                                                     Gtk.get_current_event_time()))
            self.kind = "gtk"

    def set_label(self, text, tooltip):
        self.ensure_icon()
        if self.kind == "xapp":
            self.icon.set_label(text)
            self.icon.set_tooltip_text(tooltip)
            self.icon.set_visible(True)
        elif self.kind == "appind":
            self.icon.set_label(text, "0:00")
        else:
            self.icon.set_tooltip_text(tooltip)

    def hide(self):
        if self.icon is None:
            return
        if self.kind == "xapp":
            self.icon.set_visible(False)
        elif self.kind == "appind":
            self.icon.set_status(AppIndicator.IndicatorStatus.PASSIVE)
        else:
            self.icon.set_visible(False)

    # ---- Status -------------------------------------------------------------
    def refresh(self):
        try:
            # "cover": tells the service that the cover screen is up, so it does not log out
            st = C.request({"cmd": "status", "cover": self.cover_win is not None}, timeout=3)
        except (OSError, ValueError):
            st = None
        if not st or not st.get("managed"):
            self.status = {}
            self.hide()
            self.close_end()
            self.close_cover()
            return True
        if self.icon is not None and self.kind == "appind":
            self.icon.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.status = st
        rem = st.get("remaining")
        if rem is None:
            short, longtxt = "∞", _("Unlimited today")
        elif rem <= 0:
            short, longtxt = "0:00", reason_text(st.get("reason"), _("No time left"))
        else:
            short = C.fmt_duration(rem, short=True)
            if st.get("limited_by") == "window" and st.get("until"):
                longtxt = _("{time} left today (until {until})").format(time=C.fmt_duration(rem), until=st["until"])
            else:
                longtxt = _("{time} left today").format(time=C.fmt_duration(rem))
        self.m_time.set_label(longtxt)
        win = st.get("window")
        self.m_window.set_label(_("Allowed from {start} to {end}").format(start=win[0], end=win[1]) if win else _("No time-of-day limit"))
        self.set_label(short, longtxt)
        self.warnings(rem)
        if st.get("cover") and can_cover():
            self.close_end()
            if self.cover_win is None:
                self.cover_win = CoverWindow(self)
                self.cover_win.update(st)
                self.cover_win.show_all()
            self.cover_win.update(st)
        else:
            self.close_cover()
        if st.get("ending_in") is not None and self.cover_win is None:
            if self.end_win is None:
                self.end_win = EndWindow(self)
                self.end_win.show_all()
                notify(_("Time is up"), reason_text(st.get("reason")), urgent=True)
            self.end_win.update(st)
            self.end_win.present()
        else:
            self.close_end()
        return True

    def close_cover(self):
        if self.cover_win is not None:
            self.cover_win.destroy()
            self.cover_win = None

    def close_end(self):
        if self.end_win is not None:
            self.end_win.destroy()
            self.end_win = None

    def warnings(self, rem):
        day = time.strftime("%Y-%m-%d")
        if day != self.warn_day:
            self.warn_day, self.warned = day, set()
        if rem is None:
            return
        for w in WARN_AT:
            if rem <= w and w not in self.warned:
                # do not replay all older warnings at start-up
                self.warned.update(x for x in WARN_AT if rem <= x)
                if rem > 0:
                    notify(_("{time} left").format(time=C.fmt_duration(rem)),
                           _("Your screen time is almost over. Save your things in time."),
                           urgent=(w <= 60))
                break
        # extra time granted -> re-arm the warnings
        self.warned = {w for w in self.warned if rem <= w}

    def tick(self):
        if self.end_win is not None:
            self.end_win.tick()
        if self.cover_win is not None:
            self.cover_win.tick()
        return True


def main():
    if os.geteuid() == 0:
        return
    prov = Gtk.CssProvider()
    prov.load_from_data(CSS)
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), prov,
                                             Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    # only one instance per session
    import socket
    global _single
    _single = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        _single.bind("\0tuxsitter-tray-%d" % os.getuid())
    except OSError:
        return
    Tray()
    Gtk.main()


if __name__ == "__main__":
    main()
