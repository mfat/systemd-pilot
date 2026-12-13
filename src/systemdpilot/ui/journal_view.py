"""The journal page: problems found in the system log, then the log itself."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from gi.repository import Adw, Gio, GLib, GObject, Graphene, Gtk

from ..core.journal import (
    ERROR,
    PRESETS,
    PRESETS_BY_ID,
    WARNING,
    WARNING_PRIORITY,
    Issue,
    find_issues,
    matches_query,
    oldest_time,
    until_before,
    warm,
)
from ..core.manager import ACCESS_MISSING, ACCESS_PENDING, SystemdManager
from ..core.models import LogEntry, LogResult, Scope, short_unit_name
from ..core.ssh import SSHRunner
from ..i18n import _, ngettext
from . import prompts, widgets, words
from .journal_range import RangeDialog, journal_time, range_text, short_range_text
from .operations import Operations, describe
from .tasks import run_in_thread
from .widgets import FilterRow, Option, OptionDropDown

# Newest entries fetched, of any priority; then as many older errors and warnings,
# so problems are found across the whole range. Lower over SSH, where the transfer is slow.
LOCAL_LIMIT = 5000
REMOTE_LIMIT = 1500
PAGE = 300  # rows shown in the simple timeline before “Show More”
CHUNK = 40  # timeline rows created per idle tick so the first open stays responsive
# The shortest line a wrapped card label takes. Without one, widgets.label's WORD_CHAR
# wrapping lets GTK measure each message one character per line, which GTK 4.14 (the
# one the AppImage bundles) does slowly enough to stall opening the journal for seconds.
CARD_MIN_CHARS = 20
# Following: how often to look for new entries (ms), and the most read at a time. A
# full read means more are waiting, so the journal is read again instead.
FOLLOW_INTERVAL, REMOTE_FOLLOW_INTERVAL = 1500, 3000
FOLLOW_LINES = 200

# The range pickers share one row over the list, so their buttons say it short.
# value, option label, button text, journalctl --since
SINCE = (
    ("1h", _("Last hour"), _("1 hour"), "1 hour ago"),
    ("24h", _("Last 24 hours"), _("24 hours"), "24 hours ago"),
    ("today", _("Today"), _("Today"), "today"),
    ("7d", _("Last 7 days"), _("7 days"), "7 days ago"),
    ("any", _("Any time"), _("Any time"), ""),
    # Its start and end are picked in a dialog.
    ("custom", _("Custom range…"), _("Custom"), ""),
)
# value, option label, help, button text, --boot
BOOTS = (
    ("all", _("All boots"), _("Don’t limit by startup"), _("All boots"), None),
    ("0", _("This boot"), _("Since the computer last started"), _("This boot"), 0),
    ("-1", _("Previous boot"), _("The time before the last restart"), _("Last boot"), -1),
    ("-2", _("Two boots ago"), _("The time before that"), _("2 boots ago"), -2),
)
# value, option label, help, button text, kernel only
SOURCES = (
    ("all", _("Everything"), _("Units, programs and the kernel"), _("Everything"), False),
    ("kernel", _("Kernel only"), _("Hardware, drivers and memory messages"), _("Kernel"), True),
)
# value, sidebar label, dot (or icon), timeline title; in the order of the services' filters
FILTERS = (
    ("all", _("All entries"), "systemdpilot-bell-symbolic", _("All entries")),
    ("problems", _("Needs attention"), "systemdpilot-dialog-warning-symbolic", None),  # problems only, no timeline
    ("errors", _("Errors"), "failed", _("Errors")),
    ("warnings", _("Warnings"), "warning", _("Warnings")),
)
# Filters that keep only the problem cards of one severity, and what to say when there are none.
CARD_FILTERS = {
    "errors": (ERROR, _("No errors found in this range")),
    "warnings": (WARNING, _("No warnings found in this range")),
}
PRESET_TEXT = {
    "coredump": (_("Core Dumps & Segfaults"), _("Crashed programs, aborted processes, stack traces")),
    "oom": (_("Out of Memory"), _("Kernel OOM kills, cgroup memory exhaustion")),
    "storage": (_("Storage & Drive Errors"), _("Failing sectors, read-only remounts, SMART warnings")),
    "sudo": (_("Sudo & Privileges"), _("Failed password prompts, escalation attempts")),
    "ssh": (_("SSH & Remote Access"), _("Accepted and rejected logins, brute-force attempts")),
    "mac": (_("SELinux & AppArmor Denials"), _("Blocked by security confinement, not file permissions")),
    "gpu": (_("Compositor & GPU Resets"), _("Display freezes, GPU lockups, page-flip timeouts")),
    "audio": (_("Audio Glitches"), _("PipeWire and ALSA dropouts, buffer underruns")),
    "flatpak": (_("Flatpak & Portals"), _("Portal denials, missing D-Bus interfaces")),
    "network": (_("Network & DNS"), _("DHCP timeouts, DNS drops, Wi-Fi association failures")),
    "usb": (_("USB & Peripherals"), _("Disconnects, resets, dock and hub problems")),
    "boot": (_("Boot Problems"), _("Units that failed or timed out during this boot")),
    "packages": (_("Package Updates"), _("Installs, upgrades and failed transactions")),
}
PRESET_ICONS = {
    "coredump": "systemdpilot-computer-fail-symbolic",
    "oom": "systemdpilot-process-stop-symbolic",
    "storage": "systemdpilot-drive-harddisk-symbolic",
    "sudo": "systemdpilot-dialog-password-symbolic",
    "ssh": "systemdpilot-network-server-symbolic",
    "mac": "systemdpilot-security-high-symbolic",
    "gpu": "systemdpilot-video-display-symbolic",
    "audio": "systemdpilot-audio-speakers-symbolic",
    "flatpak": "systemdpilot-application-x-addon-symbolic",
    "network": "systemdpilot-network-wireless-symbolic",
    "usb": "systemdpilot-media-removable-symbolic",
    "boot": "systemdpilot-system-reboot-symbolic",
    "packages": "systemdpilot-system-software-install-symbolic",
}
PRESET_ROW = "preset:"  # the value of a preset's row in the sidebar, before its id

_FILTER_MATCH: dict[str, Callable[[int, LogEntry, dict], bool]] = {
    "problems": lambda i, _e, flagged: i in flagged,
    "errors": lambda _i, e, _f: e.priority <= 3,
    "warnings": lambda _i, e, _f: e.priority == 4,
    "all": lambda _i, _e, _f: True,
}


def _pick(table, value):
    return next((row for row in table if row[0] == value), table[0])


def card_label(text: str, *css: str, **props) -> Gtk.Label:
    return widgets.label(text, *css, wrap=True, width_chars=CARD_MIN_CHARS, **props)


def issue_text(issue: Issue) -> tuple[str, str]:
    """(title, explanation) for a problem."""
    names = ", ".join(issue.names[:3])
    count = len(issue.entries)
    if issue.kind == "crash":
        title = ngettext("A program crashed", "Programs crashed", max(1, len(issue.names)))
        explanation = (
            _("{names} stopped unexpectedly. A crash report may have been saved.").format(names=names)
            if names
            else _("A program stopped unexpectedly.")
        )
    elif issue.kind == "oom":
        title = _("The system ran out of memory")
        explanation = (
            _("Memory ran low, so {names} was stopped to recover. Unsaved work in it may be lost.").format(names=names)
            if names
            else _("Memory ran low, so a program was stopped to recover. Unsaved work in it may be lost.")
        )
    elif issue.kind == "ssh":
        title = _("Failed login attempts")
        explanation = ngettext(
            "{n} failed SSH login from {names}.", "{n} failed SSH logins from {names}.", count
        ).format(n=count, names=names or _("unknown addresses"))
        explanation += " " + _("If you don’t recognise these addresses, block them or turn off password logins.")
    elif issue.kind == "storage":
        title = _("Storage errors")
        explanation = _("The kernel reported disk errors. Back up important data and check the drive’s health.")
    elif issue.kind == "unit-failed":
        name = short_unit_name(issue.unit)
        failures = sum(1 for e in issue.entries if "Failed with result" in e.message)
        title = _("{unit} keeps failing").format(unit=name) if failures > 1 else _("{unit} failed").format(unit=name)
        explanation = (
            _("It stopped with an error ({result}).").format(result=", ".join(issue.names))
            if issue.names
            else _("It stopped with an error.")
        )
    elif issue.kind == "errors":
        title = _("{source} reported errors").format(source=short_unit_name(issue.source))
        explanation = issue.latest.message
    else:
        title = _("Repeated warnings from {source}").format(source=short_unit_name(issue.source))
        explanation = issue.latest.message
    return title, explanation


def issue_badge(issue: Issue) -> str:
    """The problem in a word or two, without the names, for the badge on its entries."""
    if issue.kind == "unit-failed":
        failures = sum(1 for e in issue.entries if "Failed with result" in e.message)
        return _("Keeps failing") if failures > 1 else _("Failed")
    badges = {
        "crash": _("Crashed"),
        "oom": _("Out of memory"),
        "ssh": _("Failed login"),
        "storage": _("Storage error"),
        "errors": _("Errors"),
    }
    return badges.get(issue.kind, _("Repeated warnings"))


# The icon for an entry's level, by its text css class; other levels get an information icon.
LEVEL_ICONS = {"error": "systemdpilot-dialog-error-symbolic", "warning": "systemdpilot-dialog-warning-symbolic"}


class IssueRow(Gtk.ListBoxRow):
    """A problem card. Selecting it shows its entries, and its service, in the details column."""

    def __init__(self, issue: Issue):
        super().__init__()
        self.issue = issue
        title, explanation = issue_text(issue)
        error = issue.severity == ERROR
        box = Gtk.Box(spacing=14, margin_top=14, margin_bottom=14, margin_start=16, margin_end=16)
        icon = "systemdpilot-dialog-error-symbolic" if error else "systemdpilot-dialog-warning-symbolic"
        box.append(Gtk.Image(icon_name=icon, valign=Gtk.Align.START, css_classes=["error" if error else "warning"]))

        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, hexpand=True)
        heading = Gtk.Box(spacing=8)
        heading.append(card_label(title, "unit-title", hexpand=True))
        badge = Gtk.Label(label=_("Error") if error else _("Warning"), valign=Gtk.Align.CENTER)
        badge.set_css_classes(["badge", "error" if error else "warning"])
        heading.append(badge)
        texts.append(heading)
        if explanation:
            explanation = explanation.partition("\n")[0]
            texts.append(card_label(explanation, "issue-explanation"))
        texts.append(card_label(issue_meta(issue), "dim-label", "caption"))
        box.append(texts)

        box.append(
            Gtk.Image(icon_name="systemdpilot-go-next-symbolic", css_classes=["dim-label"], valign=Gtk.Align.CENTER)
        )
        self.set_child(box)
        self.update_property([Gtk.AccessibleProperty.LABEL], [title])


class EntryRow(Gtk.ListBoxRow):
    """A timeline entry, laid out like a problem card: where it came from, its message, when."""

    def __init__(self, entry: LogEntry, issue: Issue | None):
        super().__init__()
        self.entry = entry
        box = Gtk.Box(spacing=14, margin_top=14, margin_bottom=14, margin_start=16, margin_end=16)
        level_word, level_css = words.level(entry.priority)
        icon = LEVEL_ICONS.get(level_css, "systemdpilot-dialog-information-symbolic")
        box.append(Gtk.Image(icon_name=icon, valign=Gtk.Align.START, css_classes=[level_css or "dim-label"]))

        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, hexpand=True)
        heading = Gtk.Box(spacing=8)
        source = entry.identifier or entry.unit or _("Unknown source")
        heading.append(card_label(source, "unit-title", hexpand=True))
        if issue:
            badge = widgets.label(
                issue_badge(issue),
                "badge",
                "error" if issue.severity == ERROR else "warning",
                valign=Gtk.Align.CENTER,
                tooltip_text=issue_text(issue)[0],
            )
            heading.append(badge)
        texts.append(heading)
        first, _sep, rest = entry.message.partition("\n")
        texts.append(card_label(first + (" …" if rest.strip() else ""), "issue-explanation"))
        when = entry.timestamp.strftime("%b %d, %H:%M:%S") if entry.timestamp else ""
        meta = " · ".join(part for part in (when, f"PID {entry.pid}" if entry.pid else "", level_word) if part)
        texts.append(card_label(meta, "dim-label", "caption"))
        box.append(texts)
        box.append(
            Gtk.Image(icon_name="systemdpilot-go-next-symbolic", css_classes=["dim-label"], valign=Gtk.Align.CENTER)
        )
        self.set_child(box)
        self.update_property([Gtk.AccessibleProperty.LABEL], [f"{source}: {first}"])


def issue_meta(issue: Issue) -> str:
    """Where a problem comes from, how often it was seen and when last."""
    count = len(issue.entries)
    return " · ".join(
        (
            issue.unit or issue.source,
            ngettext("{n} entry", "{n} entries", count).format(n=count),
            _("last seen {ago}").format(ago=words.ago(issue.latest.timestamp)) if issue.latest.timestamp else "",
        )
    ).strip(" ·")


class JournalView(Gtk.Box):
    """The problems and the timeline, for the middle column; :attr:`sidebar` holds their filters.

    Emits ``open-unit`` (unit name, scope value), ``changed`` when the summary or problem count
    changes, ``selected`` (an :class:`Issue` or :class:`LogEntry`, or None when it
    is no longer listed) and ``activated`` (the same) when a row is clicked.
    """

    __gtype_name__ = "SystemdPilotJournalView"
    __gsignals__ = {
        "open-unit": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "selected": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "activated": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
    }

    def __init__(self, operations: Operations):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.operations = operations
        self._manager: SystemdManager | None = None
        self._access = ""  # ACCESS_* when entries are hidden, else ""
        self._elevated = False  # read as root through sudo (remote hosts)
        self._banner_action: Callable[[], None] | None = None
        self._generation = 0
        self._result: LogResult | None = None
        self._older_from: datetime | None = None  # entries before this are only errors and warnings
        self._capped = False  # the range has more errors and warnings than were fetched
        self._boot_id = ""
        self._query = ""
        self._known_units: set[tuple[Scope, str]] = set()
        self._shown = PAGE
        self.issues: list[Issue] = []
        self.loaded = False
        self._loading = False
        self._stale = False
        self._needs_render = True  # False after a UI render matches the current analysis
        self._render_gen = 0  # cancels in-flight chunked timeline paints
        self._jump_to_timeline = False  # a filter was chosen: bring its entries into view
        self._custom: tuple[datetime, datetime | None] | None = None  # the custom range: start, and end or now
        self._limit = LOCAL_LIMIT  # newest entries fetched by the last load
        self._added = 0  # entries put on top by following since the last load
        self._cursor = ""  # following: new entries are those after this one
        self._follow_source = 0
        self._polling = False  # a fetch of new entries is under way
        self._timeline: Gtk.ListBox | None = None  # the timeline's list, while it shows entries
        self._cards: Gtk.Widget | None = None  # the problems, or that there are none, over the timeline
        self._problems: Gtk.ListBox | None = None  # the problems' list, while it shows some
        self.selected: Issue | LogEntry | None = None  # shown in the details column
        # Cached filter work: recomputed when the entry set, query or preset changes.
        self._analysis_key: tuple | None = None
        self._ranged: list[LogEntry] = []
        self._flagged: dict = {}
        self._filter_counts: dict[str, int] = {}
        self._counts_ready = False

        actions = Gio.SimpleActionGroup()
        defaults = {"filter": "problems", "since": "24h", "boot": "all", "source": "all", "preset": ""}
        for name, default in defaults.items():
            action = Gio.SimpleAction.new_stateful(name, GLib.VariantType.new("s"), GLib.Variant("s", default))
            action.connect("change-state", self._on_option, name)
            actions.add_action(action)
        self._actions = actions
        self.insert_action_group("journal", actions)

        # The filters and presets live in the window sidebar. Presets are filters
        # too, in the same list: choosing one shows the entries it finds.
        self.sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_bottom=12)
        self.sidebar.insert_action_group("journal", actions)
        self.filter_list = Gtk.ListBox(css_classes=["navigation-sidebar"])
        self._filter_rows: dict[str, FilterRow] = {}
        for value, label, mark, _title in FILTERS:
            icon = mark if mark.endswith("-symbolic") else ""
            row = FilterRow(value, label, None if icon else mark, icon)
            self._filter_rows[value] = row
            self.filter_list.append(row)
        for preset in PRESETS:
            title, help_text = PRESET_TEXT[preset.id]
            row = FilterRow(PRESET_ROW + preset.id, title, icon_name=PRESET_ICONS[preset.id], tooltip_text=help_text)
            self._filter_rows[row.value] = row
            self.filter_list.append(row)
        self.filter_list.set_header_func(self._filter_header)
        self.filter_list.select_row(self._filter_rows["problems"])
        self.filter_list.connect("row-selected", self._on_filter_row_selected)
        self.sidebar.append(self.filter_list)

        # The range the entries come from.
        self._since = OptionDropDown(
            [Option(v, label, "", f"--since “{flag}”" if flag else "", short) for v, label, short, flag in SINCE[:-1]]
            + [Option("custom", SINCE[-1][1], _("Pick a start and an end"), "--since --until", SINCE[-1][2])]
        )
        # Choosing the custom range again changes it.
        self._since.connect("reselected", lambda _d, value: value == "custom" and self._ask_range())
        self._boot = OptionDropDown(
            [
                Option(v, label, help, f"-b {b}" if b else ("-b" if b == 0 else ""), short)
                for v, label, help, short, b in BOOTS
            ]
        )
        self._source = OptionDropDown(
            [Option(v, label, help, "-k" if kernel else "", short) for v, label, help, short, kernel in SOURCES]
        )
        # Pinned over the list, as it decides what every filter finds: one row, as wide as the list.
        pickers = Gtk.Box(spacing=4, margin_top=12, margin_bottom=4, margin_start=12, margin_end=12)
        pickers.append(self._since)
        pickers.append(self._boot)
        pickers.append(self._source)
        self._follow = Gtk.ToggleButton(icon_name="systemdpilot-media-playback-start-symbolic", valign=Gtk.Align.CENTER)
        self._follow.connect("toggled", self._on_follow_toggled)
        self.connect("destroy", lambda *_: self._stop_follow())
        pickers.append(self._follow)
        for name, dropdown, tooltip in (
            ("since", self._since, _("Time")),
            ("boot", self._boot, _("Startup")),
            ("source", self._source, _("Source")),
        ):
            dropdown.set_tooltip_text(tooltip)
            dropdown.set_hexpand(True)
            dropdown.connect("notify::selected", self._on_picked, name)
        self.append(pickers)

        self._banner = Adw.Banner()
        self._banner.connect("button-clicked", lambda *_: self._banner_action and self._banner_action())
        self.append(self._banner)

        self.stack = Gtk.Stack(vexpand=True, hhomogeneous=False, transition_type=Gtk.StackTransitionType.CROSSFADE)
        spinner = Gtk.Spinner(
            spinning=True, width_request=32, height_request=32, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER
        )
        self.stack.add_named(spinner, "loading")

        self._simple = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=22,
            margin_top=8,
            margin_bottom=24,
            margin_start=24,
            margin_end=24,
            hexpand=True,
        )
        self._simple_scroll = Gtk.ScrolledWindow(child=self._simple, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.stack.add_named(self._simple_scroll, "simple")

        self._status = Adw.StatusPage()
        self.stack.add_named(self._status, "status")
        self.append(self.stack)

        self._update_pickers()

    # -- public API -------------------------------------------------------

    def set_manager(self, manager: SystemdManager | None) -> None:
        """Show another machine's journal; it is loaded by :meth:`reload`."""
        if manager is self._manager:
            return
        self._manager = manager
        self._generation += 1
        self._result = None
        self._cursor = ""
        if self._follow_source:
            self._start_follow()  # at the new machine's pace
        self._boot_id = ""
        self._access = ""
        self._elevated = False
        self.issues = []
        self.entry_count = 0
        self.loaded = False
        self._loading = False
        self._stale = False
        self._analysis_key = None
        self._needs_render = True
        self._render_gen += 1
        self._select(None)
        self.emit("changed")

    def mark_stale(self) -> None:
        """Note that a later visit should refetch; do not refetch in the background."""
        if self.loaded:
            self._stale = True

    def ensure_loaded(self) -> None:
        """Fetch in the background for the issues badge, without building the page widgets."""
        if not self.loaded and not self._loading:
            self.reload(ui=False)

    def show(self) -> None:
        """Open the journal page: fetch if needed, or refresh if services changed it."""
        if self._stale or not self.loaded:
            self.reload(ui=True)
        elif self._needs_render:
            self._refresh()

    def reload(self, *, ui: bool = True) -> None:
        manager = self._manager
        if manager is None:
            return
        self._generation += 1
        generation = self._generation
        self._loading = True
        self._stale = False
        if ui and self._result is None:
            self.stack.set_visible_child_name("loading")
        since, until = _pick(SINCE, self._state("since"))[3], ""
        if self._state("since") == "custom" and self._custom:
            since = journal_time(self._custom[0])
            until = journal_time(self._custom[1]) if self._custom[1] else ""
        boot = _pick(BOOTS, self._state("boot"))[4]
        kernel = _pick(SOURCES, self._state("source"))[4]
        need_boot_id = not self._boot_id
        elevated = self._elevated
        limit = REMOTE_LIMIT if isinstance(manager.runner, SSHRunner) else LOCAL_LIMIT
        self._limit = limit

        def fetch():
            boot_id = manager.boot_id() if need_boot_id else None
            query = {"since": since, "boot": boot, "kernel": kernel, "lines": limit, "privileged": elevated}
            result = manager.journal(until=until, **query)
            older_from, capped = None, False
            cutoff = oldest_time(result.entries) if len(result.entries) >= limit else None
            if cutoff is not None:
                # The newest entries end before the range does: the rest of it, errors and warnings only.
                older = manager.journal(until=until_before(cutoff), priority=WARNING_PRIORITY, **query)
                if older.entries:
                    result = LogResult(result.entries + older.entries, result.warning)
                    older_from, capped = cutoff, len(older.entries) >= limit
            # Hidden entries: say why, and whether the user can do something about it.
            access = manager.journal_access() if result.warning else ""
            warm(result.entries)  # here, not when the page scans them
            # Following starts after the newest entry; with none in range, after the newest of all.
            cursor = next((e.cursor for e in result.entries if e.cursor), "")
            if not cursor and not until:
                cursor = manager.journal_cursor(privileged=elevated)
            return result, older_from, capped, boot_id, access, cursor

        def done(result):
            if generation != self._generation:
                return
            self._loading = False
            self._result, self._older_from, self._capped, boot_id, self._access, self._cursor = result
            if boot_id is not None:
                self._boot_id = boot_id
            self.loaded = True
            self._stale = False
            self._shown = PAGE
            self._added = 0
            self._analysis_key = None
            self._refresh(ui=ui)

        def failed(error):
            if generation != self._generation:
                return
            self._loading = False
            self._result = None
            self._analysis_key = None
            self.issues = []
            if ui:
                self._status.set_icon_name("systemdpilot-dialog-warning-symbolic")
                self._status.set_title(_("Could Not Read the Journal"))
                self._status.set_description(GLib.markup_escape_text(describe(error)))
                self.stack.set_visible_child_name("status")
            self.emit("changed")

        if not elevated:
            run_in_thread(fetch, on_done=done, on_error=failed)
            return

        def finished():
            # Cancelled or failed (the error was shown): go back to what the user can read.
            if generation == self._generation and self._loading:
                self._elevated = False
                self.reload(ui=ui)

        # Asks for the sudo password when needed, once per connection.
        self.operations.run(
            manager,
            fetch,
            on_success=done,
            on_finish=finished,
            error_heading=_("Could Not Read the Journal as Administrator"),
        )

    def set_query(self, query: str) -> None:
        self._query = query.strip().lower()
        self._shown = PAGE
        self._refresh()

    def set_known_units(self, keys: set[tuple[Scope, str]]) -> None:
        self._known_units = keys

    def knows_unit(self, name: str, user: bool) -> bool:
        return (Scope.USER if user else Scope.SYSTEM, name) in self._known_units

    @property
    def boot_id(self) -> str:
        return self._boot_id

    # -- internals --------------------------------------------------------

    def _filter_header(self, row, before):
        first_preset = row.value.startswith(PRESET_ROW) and not before.value.startswith(PRESET_ROW)
        if first_preset and row.get_header() is None:
            heading = widgets.label(
                _("Common problems"), "dim-label", "caption-heading", margin_top=12, margin_bottom=6, margin_start=12
            )
            row.set_header(heading)

    def _selected_filter_row(self) -> FilterRow:
        preset = self._state("preset")
        return self._filter_rows[PRESET_ROW + preset if preset else self._state("filter")]

    def _on_filter_row_selected(self, _listbox, row):
        if row is None or row is self._selected_filter_row():
            return
        if row.value.startswith(PRESET_ROW):
            self._actions.activate_action("preset", GLib.Variant("s", row.value.removeprefix(PRESET_ROW)))
        else:
            self._actions.activate_action("filter", GLib.Variant("s", row.value))

    def _select(self, item: Issue | LogEntry | None) -> None:
        if item is not self.selected:
            self.selected = item
            self.emit("selected", item)

    def _on_row_selected(self, listbox, row):
        # One selection across the problems and the timeline.
        if row is None:
            return
        other = self._timeline if listbox is self._problems else self._problems
        if other is not None and other is not listbox:
            other.unselect_all()
        self._select(getattr(row, "issue", None) or getattr(row, "entry", None))

    def _on_row_activated(self, _listbox, row):
        item = getattr(row, "issue", None) or getattr(row, "entry", None)
        if item is not None:
            self.emit("activated", item)

    def _state(self, name: str) -> str:
        return self._actions.lookup_action(name).get_state().get_string()

    def _on_option(self, action, value, name):
        if name == "preset" and value.get_string() == action.get_state().get_string():
            value = GLib.Variant("s", "")  # choosing the active preset again removes it
        if name == "since" and value.get_string() == "custom" and not self._custom:
            self._ask_range()  # applies once a range is picked
            return
        action.set_state(value)
        # One choice in the sidebar: a preset shows all the entries it finds, a filter replaces the preset.
        if name == "preset" and value.get_string():
            self._actions.lookup_action("filter").set_state(GLib.Variant("s", "all"))
        elif name == "filter":
            self._actions.lookup_action("preset").set_state(GLib.Variant("s", ""))
        self.filter_list.select_row(self._selected_filter_row())
        self._update_pickers()
        if name in ("since", "boot", "source"):
            self.reload()
        else:
            # The filters change the timeline below the problems; without this, a click changes nothing in view.
            self._jump_to_timeline = name in ("filter", "preset")
            self._shown = PAGE
            self._refresh()

    def _on_picked(self, dropdown, _pspec, name):
        if dropdown.value != self._state(name):
            self._actions.activate_action(name, GLib.Variant("s", dropdown.value))

    def _update_pickers(self) -> None:
        for name, dropdown in (("since", self._since), ("boot", self._boot), ("source", self._source)):
            dropdown.set_value(self._state(name))
        custom = self._state("since") == "custom" and self._custom is not None
        self._since.set_button_text("custom", short_range_text(*self._custom) if self._custom else "")
        self._since.set_tooltip_text(range_text(*self._custom) if custom else _("Time"))
        can_follow = self._can_follow()
        self._follow.set_sensitive(can_follow)
        if not can_follow:
            self._follow.set_active(False)
        self._follow.set_tooltip_text(
            _("Show New Entries as They Are Logged") if can_follow else _("This range has no new entries")
        )

    def _ask_range(self) -> None:
        """Pick the custom range; cancelled, the time picker goes back to what it showed."""

        def apply(since, until):
            self._custom = (since, until)
            if self._state("since") == "custom":
                self._update_pickers()
                self.reload()
            else:
                self._actions.activate_action("since", GLib.Variant("s", "custom"))

        dialog = RangeDialog(*(self._custom or (None, None)), apply)
        dialog.connect("closed", lambda *_: self._update_pickers())
        dialog.present(self.get_root())

    def _refresh(self, *, ui: bool = True) -> None:
        if self._result is None:
            return
        self._analyse()

        if not ui:
            # Badge path: issues only — skip chip/preset counts and widget builds.
            self.emit("changed")
            return

        self._update_counts()
        self._update_banner()
        flt = self._state("filter")
        preset = PRESETS_BY_ID.get(self._state("preset"))
        shows = self._shows()
        shown = [(i, e) for i, e in enumerate(self._ranged) if shows(i, e)]
        self._render_simple(shown, self._flagged, flt, PRESET_TEXT[preset.id][0] if preset else "")
        self._needs_render = False
        self.emit("changed")

    def _shows(self) -> Callable[[int, LogEntry], bool]:
        """Whether the timeline lists an entry, given its index in the entries in range and itself."""
        preset = PRESETS_BY_ID.get(self._state("preset"))
        if preset:
            boot_id = self._boot_id
            return lambda _index, entry: preset.matches(entry, boot_id)
        match, flagged = _FILTER_MATCH[self._state("filter")], self._flagged
        return lambda index, entry: match(index, entry, flagged)

    def _analyse(self) -> None:
        query = self._query
        # Searching or a new fetch: re-scan. Filter and preset changes reuse this, so
        # the problems, and every count in the sidebar, are of the whole range.
        analysis_key = (id(self._result), query, self._boot_id)
        if analysis_key != self._analysis_key:
            self._analysis_key = analysis_key
            ranged = [e for e in self._result.entries if matches_query(e, query)]
            self.issues, flagged = find_issues(ranged)
            self._ranged = ranged
            self._flagged = flagged
            self._counts_ready = False
            self._needs_render = True

    def _count(self, entries: list[LogEntry]) -> dict[str, int]:
        """How many of ``entries`` each sidebar row finds, but for Needs attention."""
        counts = dict.fromkeys(self._filter_rows, 0)
        counts["all"] = len(entries)
        boot_id = self._boot_id
        for entry in entries:
            if entry.priority <= 3:
                counts["errors"] += 1
            elif entry.priority == 4:
                counts["warnings"] += 1
            for p in PRESETS:
                if p.matches(entry, boot_id):
                    counts[PRESET_ROW + p.id] += 1
        return counts

    def _update_counts(self, new: int = 0) -> None:
        """Count what each sidebar row finds; with ``new``, add the first ``new`` entries in range to the last count."""
        if not self._counts_ready or new:
            if self._counts_ready:
                counts = self._count(self._ranged[:new])
                self._filter_counts = {k: v + counts.get(k, 0) for k, v in self._filter_counts.items()}
            else:
                self._filter_counts = self._count(self._ranged)
            # Problems, as on the cards and the bell, not their entries.
            self._filter_counts["problems"] = len(self.issues)
            self._counts_ready = True

        for value, row in self._filter_rows.items():
            row.set_count(self._filter_counts.get(value, 0))

    # -- following --------------------------------------------------------

    def _can_follow(self) -> bool:
        """Whether entries logged from now on can be in range: not if it ends, or is of an earlier boot."""
        if self._state("since") == "custom" and self._custom and self._custom[1]:
            return False
        boot = _pick(BOOTS, self._state("boot"))[4]
        return boot is None or boot == 0

    def _on_follow_toggled(self, button: Gtk.ToggleButton) -> None:
        if button.get_active():
            self._start_follow()
        else:
            self._stop_follow()

    def _start_follow(self) -> None:
        self._stop_follow()
        remote = self._manager is not None and isinstance(self._manager.runner, SSHRunner)
        self._follow_source = GLib.timeout_add(REMOTE_FOLLOW_INTERVAL if remote else FOLLOW_INTERVAL, self._follow_tick)

    def _stop_follow(self) -> None:
        if self._follow_source:
            GLib.source_remove(self._follow_source)
            self._follow_source = 0

    def _follow_tick(self) -> bool:
        manager = self._manager
        # Only while the page is in view, and has a list that the new entries go on top of.
        if (
            manager is None
            or self._polling
            or self._loading
            or self._result is None
            or self._needs_render
            or not self.get_mapped()
            or not self._can_follow()
        ):
            return GLib.SOURCE_CONTINUE
        generation, cursor, elevated = self._generation, self._cursor, self._elevated
        boot = _pick(BOOTS, self._state("boot"))[4]
        kernel = _pick(SOURCES, self._state("source"))[4]
        self._polling = True

        def fetch():
            if not cursor:  # the journal was empty
                return manager.journal_cursor(privileged=elevated), None
            new = manager.journal_after(cursor, boot=boot, kernel=kernel, lines=FOLLOW_LINES, privileged=elevated)
            warm(new.entries)
            return cursor, new

        def done(result):
            self._polling = False
            if generation != self._generation:
                return
            self._cursor, new = result
            if new is None or not new.entries:
                return
            self._cursor = new.entries[0].cursor or cursor
            # More are waiting, or following has added as many as a load: load the range again.
            if len(new.entries) >= FOLLOW_LINES or self._added + len(new.entries) > self._limit:
                self.reload()
            else:
                self._add_new(new.entries)

        def failed(error):
            self._polling = False
            if generation != self._generation:
                return
            self._follow.set_active(False)
            self.operations.toast(_("Stopped showing new entries: {error}").format(error=describe(error)))

        run_in_thread(fetch, on_done=done, on_error=failed)
        return GLib.SOURCE_CONTINUE

    def _add_new(self, entries: list[LogEntry]) -> None:
        """Put ``entries`` (newest first), logged after all the others, on top of the page."""
        self._result = LogResult(entries + self._result.entries, self._result.warning)
        self._added += len(entries)
        counted = self._counts_ready
        self._analyse()
        self._counts_ready = counted  # the counts so far still hold; the new entries are added to them
        added = sum(1 for e in entries if matches_query(e, self._query))
        self._update_counts(added)
        flt, timeline = self._state("filter"), self._timeline
        first = timeline.get_row_at_index(0) if timeline is not None else None
        top_boot = getattr(first, "boot_id", "")
        cards_change = flt != "all" and any(i in self._flagged for i in range(added))
        if added and (
            (cards_change and timeline is None)  # only the problems are shown: show them again
            or (timeline is None and flt != "problems")  # the timeline said there are no entries
            or (timeline is not None and any(e.boot_id != top_boot for e in entries))  # a new boot
        ):
            self._refresh()
            return

        self._needs_render = False
        self.emit("changed")
        if timeline is None:
            return
        grown = 0  # how much taller the page above the entries in view has become
        if added and cards_change and self._cards is not None:
            # The problems change, but the timeline under them only gains rows: rebuild just the problems.
            old = self._cards
            self._cards = self._build_cards(flt)
            self._simple.insert_child_after(self._cards, old)
            width = self._simple.get_width()
            grown = self._cards.measure(Gtk.Orientation.VERTICAL, width)[1] - old.get_height()
            self._simple.remove(old)
        rows = []
        shows = self._shows()
        for index, entry in enumerate(self._ranged[:added]):
            if shows(index, entry):
                row = EntryRow(entry, self._flagged.get(index))
                timeline.insert(row, len(rows) + (1 if top_boot else 0))
                rows.append(row)
        adjustment = self._simple_scroll.get_vadjustment()
        if not (rows or grown) or adjustment.get_value() <= 0:
            return  # at the top, the new entries show there
        # Scrolled down: keep what is in view where it is.
        height = grown + sum(r.measure(Gtk.Orientation.VERTICAL, timeline.get_width())[1] for r in rows)
        adjustment.configure(
            adjustment.get_value() + height,
            adjustment.get_lower(),
            adjustment.get_upper() + height,
            adjustment.get_step_increment(),
            adjustment.get_page_increment(),
            adjustment.get_page_size(),
        )

    # -- hidden entries ---------------------------------------------------

    def _update_banner(self) -> None:
        warning, button, action = "", "", None
        remote = isinstance(self._manager.runner, SSHRunner) if self._manager else False
        if self._result.warning and remote:
            warning = _("Only entries this user may read are shown.")
            button, action = _("View as Administrator"), self._view_as_admin
        elif self._result.warning and self._access == ACCESS_PENDING:
            warning = _("Log out and back in to see all entries.")
        elif self._result.warning and self._access == ACCESS_MISSING:
            warning = _("You’re only seeing your own entries.")
            button, action = _("Allow Access…"), self._ask_grant_access
        elif self._result.warning:
            warning = self._result.warning
        elif self._capped:
            warning = _("Not every error and warning in this range is shown. Choose a shorter range to see older ones.")
        self._banner_action = action
        self._banner.set_title(GLib.markup_escape_text(warning))
        self._banner.set_button_label(button or None)
        self._banner.set_revealed(bool(warning))

    def _view_as_admin(self) -> None:
        self._elevated = True
        self.reload()

    def _ask_grant_access(self) -> None:
        prompts.confirm(
            self,
            _("Allow Access to All Logs?"),
            _(
                "Your account will be added to the “systemd-journal” group, so you can read the logs of the "
                "whole system without a password. Logs can include other users’ activity. "
                "This applies after you log out and back in."
            ),
            _("_Allow Access"),
            self._grant_access,
        )

    def _grant_access(self) -> None:
        manager = self._manager
        if manager is None:
            return

        def granted(_result):
            if manager is self._manager:
                self._access = ACCESS_PENDING
                self._update_banner()
            self.operations.toast(_("Access granted. Log out and back in to see all entries."))

        self.operations.run(
            manager, manager.grant_journal_access, on_success=granted, error_heading=_("Could Not Allow Access")
        )

    def _render_simple(self, shown, flagged, flt, preset_title="") -> None:
        self._render_gen += 1
        gen = self._render_gen
        widgets.clear(self._simple)
        self._timeline = self._problems = self._cards = None
        # Needs attention lists the problems, All entries the timeline; Errors and Warnings both, of their level.
        show_cards, show_timeline = flt != "all", flt != "problems"
        if not show_timeline:
            shown = []
        selected = self.selected
        # A problem stays selected if it is still listed (see _build_cards); an entry, if it is in view.
        if isinstance(selected, Issue) and not show_cards:
            selected = None
            self._select(None)
        elif selected is not None and not isinstance(selected, Issue):
            if not any(e is selected for _i, e in shown[: self._shown]):
                selected = None
                self._select(None)
        if show_cards:
            self._cards = self._build_cards(flt)
            self._simple.append(self._cards)

        timeline = None
        if show_timeline:
            timeline = widgets.Section(preset_title or _pick(FILTERS, flt)[3], _("Newest first"))
            self._wire(timeline.list)
            self._simple.append(timeline.box)
        self.stack.set_visible_child_name("simple")
        if self._jump_to_timeline:
            self._jump_to_timeline = False
            if timeline is not None and show_cards:
                self._scroll_to(timeline.box, gen)
            else:
                self._simple_scroll.get_vadjustment().set_value(0)  # only one list: start at its top

        if timeline is None:
            return
        if not shown:
            message = widgets.no_results(self._query) if self._query else _("No entries")
            timeline.list.append(widgets.placeholder_row(message))
            return
        self._timeline = timeline.list

        # Paint the timeline in chunks so switching to Journal does not stall.
        state = {"pos": 0, "target": min(len(shown), self._shown), "last_boot": None, "older": False}
        # Errors and Warnings list only those anyway; elsewhere, say where the other entries stop.
        older_from = self._older_from if flt == "all" or preset_title else None

        def add_chunk():
            if gen != self._render_gen:
                return GLib.SOURCE_REMOVE
            end = min(state["pos"] + CHUNK, state["target"])
            for index, entry in shown[state["pos"] : end]:
                if older_from and not state["older"] and entry.timestamp and entry.timestamp < older_from:
                    timeline.list.append(self._older_row())
                    state["older"] = True
                if entry.boot_id and entry.boot_id != state["last_boot"]:
                    timeline.list.append(self._boot_row(entry.boot_id))
                    state["last_boot"] = entry.boot_id
                row = EntryRow(entry, flagged.get(index))
                timeline.list.append(row)
                if entry is selected:
                    timeline.list.select_row(row)
            state["pos"] = end
            if state["pos"] < state["target"]:
                return GLib.SOURCE_CONTINUE
            if len(shown) > state["target"]:
                more = Gtk.Button(
                    label=_("Show More"),
                    halign=Gtk.Align.CENTER,
                    css_classes=["flat"],
                    margin_top=6,
                    margin_bottom=6,
                )
                more_row = Gtk.ListBoxRow(child=more, activatable=False, selectable=False)
                more.connect("clicked", lambda _b: show_more(more_row))
                timeline.list.append(more_row)
            return GLib.SOURCE_REMOVE

        def show_more(more_row):
            # Added below the rows already there, so the list stays where it was scrolled.
            # Focus moves to the last entry first: left on the removed button, it would
            # jump to the top of the page, and the view would follow it there.
            last = more_row.get_prev_sibling()
            if last is not None:
                last.grab_focus()
            timeline.list.remove(more_row)
            self._shown += PAGE
            state["target"] = min(len(shown), self._shown)
            GLib.idle_add(add_chunk)

        GLib.idle_add(add_chunk)

    def _wire(self, listbox: Gtk.ListBox) -> None:
        listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        listbox.connect("row-selected", self._on_row_selected)
        listbox.connect("row-activated", self._on_row_activated)

    def _build_cards(self, flt: str) -> Gtk.Widget:
        """The problems that ``flt`` lists, or that there are none; sets ``_problems``.

        A selected problem stays selected: after a new scan it is a new object with the same id.
        """
        severity, none_found = CARD_FILTERS.get(flt, (None, _("No problems found in this range")))
        issues = [i for i in self.issues if severity in (None, i.severity)]
        selected = self.selected
        if isinstance(selected, Issue):
            selected = next((i for i in issues if i.id == selected.id), None)
            self._select(selected)
        self._problems = None
        if not issues:
            ok = Gtk.Box(spacing=12, css_classes=["ok-banner"])
            ok.append(widgets.dot("running"))
            ok.append(widgets.label(none_found, "success", "unit-title"))
            return ok
        n = len(issues)
        section = widgets.Section(
            ngettext("{n} problem needs your attention", "{n} problems need your attention", n).format(n=n),
            _("Found by scanning the journal for errors and repeated warnings"),
            title_css="error",
        )
        self._problems = section.list
        self._wire(section.list)
        for issue in issues:
            row = IssueRow(issue)
            section.list.append(row)
            if issue is selected:
                section.list.select_row(row)
        return section.box

    def _scroll_to(self, widget: Gtk.Widget, gen: int) -> None:
        """Scroll the timeline's heading to the top, without first painting the top of the page.

        ``widget`` is made at least a page tall, or a short list would stop at
        the bottom. Its place is measured before the first layout, since the new
        page would otherwise show its first frame scrolled to the top. Then, as
        a fallback, keep correcting until it gets there, for a few seconds at most.
        """
        adjustment = self._simple_scroll.get_vadjustment()
        page = adjustment.get_page_size()
        width = self._simple.get_width()
        if page and width:
            widget.set_size_request(-1, int(page))
            above = 0
            child = self._simple.get_first_child()
            while child is not widget:
                above += child.measure(Gtk.Orientation.VERTICAL, width)[1] + self._simple.get_spacing()
                child = child.get_next_sibling()
            # The page keeps this once laid out, as the timeline is now tall enough to allow it.
            adjustment.configure(
                above,
                adjustment.get_lower(),
                max(adjustment.get_upper(), above + page),
                adjustment.get_step_increment(),
                adjustment.get_page_increment(),
                page,
            )
        deadline = {}

        def tick(_scroll, clock):
            now = clock.get_frame_time()
            if gen != self._render_gen or now > deadline.setdefault("at", now + 3 * 1_000_000):
                return GLib.SOURCE_REMOVE
            if not widget.get_height():
                return GLib.SOURCE_CONTINUE  # not allocated until the next frame
            ok, point = widget.compute_point(self._simple, Graphene.Point())
            if not ok:
                return GLib.SOURCE_REMOVE
            page = int(adjustment.get_page_size())
            if widget.get_height() < page:
                widget.set_size_request(-1, page)
                return GLib.SOURCE_CONTINUE  # taller from the next frame
            adjustment.set_value(point.y)
            return GLib.SOURCE_REMOVE if adjustment.get_value() >= point.y - 1 else GLib.SOURCE_CONTINUE

        self._simple_scroll.add_tick_callback(tick)

    def _older_row(self) -> Gtk.ListBoxRow:
        box = Gtk.Box(spacing=10, css_classes=["boot-header"])
        box.append(Gtk.Image(icon_name="systemdpilot-dialog-information-symbolic"))
        box.append(widgets.label(_("Older entries: errors and warnings only")))
        return Gtk.ListBoxRow(child=box, activatable=False, selectable=False)

    def _boot_row(self, boot_id: str) -> Gtk.ListBoxRow:
        box = Gtk.Box(spacing=10, css_classes=["boot-header"])
        box.append(Gtk.Image(icon_name="systemdpilot-computer-symbolic"))
        current = boot_id == self._boot_id
        box.append(widgets.label(_("This boot") if current else _("Earlier boot · {id}").format(id=boot_id[:8])))
        row = Gtk.ListBoxRow(child=box, activatable=False, selectable=False)
        row.boot_id = boot_id  # new entries of this boot go below it when following
        return row
