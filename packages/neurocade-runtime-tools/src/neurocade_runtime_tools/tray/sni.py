"""StatusNotifierItem and DBusMenu over a plain D-Bus connection.

Desktop panels (GNOME with the AppIndicator extension that Ubuntu enables by
default, KDE Plasma, XFCE, Cinnamon, ...) show icons that register with
``org.kde.StatusNotifierWatcher``. The item exports two objects:

* ``/StatusNotifierItem`` (``org.kde.StatusNotifierItem``): icon, tooltip and
  a pointer to the menu.
* ``/MenuBar`` (``com.canonical.dbusmenu``): the menu tree; the panel renders
  it and reports clicks back as ``Event`` calls.

Everything runs on one thread around :meth:`StatusNotifier.process`. Outgoing
calls never block waiting for their reply: the watcher calls back into the
item while it handles ``RegisterStatusNotifierItem``, and a blocking call would
discard those requests.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from jeepney import DBusAddress, HeaderFields, MessageType, new_error, new_method_call, new_method_return, new_signal
from jeepney.bus_messages import message_bus
from jeepney.io.blocking import DBusConnection, open_dbus_connection
from jeepney.low_level import Message

WATCHER_NAME = "org.kde.StatusNotifierWatcher"
WATCHER = DBusAddress("/StatusNotifierWatcher", bus_name=WATCHER_NAME, interface=WATCHER_NAME)
NOTIFICATIONS = DBusAddress(
    "/org/freedesktop/Notifications",
    bus_name="org.freedesktop.Notifications",
    interface="org.freedesktop.Notifications",
)
ITEM_PATH = "/StatusNotifierItem"
ITEM_INTERFACE = "org.kde.StatusNotifierItem"
MENU_PATH = "/MenuBar"
MENU_INTERFACE = "com.canonical.dbusmenu"
PROPERTIES = "org.freedesktop.DBus.Properties"
INTROSPECTABLE = "org.freedesktop.DBus.Introspectable"
LAYOUT_SIGNATURE = "(ia{sv}av)"

REQUEST_NAME_DO_NOT_QUEUE = 4
REQUEST_NAME_PRIMARY_OWNER = 1

# Hosts use their own interface definitions; introspection only serves
# debugging tools such as `gdbus introspect`.
ITEM_INTROSPECTION = f"""<node>
  <interface name="{ITEM_INTERFACE}">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <signal name="NewToolTip"/>
  </interface>
</node>
"""
MENU_INTROSPECTION = f"""<node>
  <interface name="{MENU_INTERFACE}">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <method name="GetLayout">
      <arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
      <arg type="u" direction="out"/><arg type="{LAYOUT_SIGNATURE}" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" direction="in"/><arg type="as" direction="in"/><arg type="a(ia{{sv}})" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="in"/><arg type="u" direction="in"/>
    </method>
    <method name="EventGroup"><arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/></method>
    <method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
    <method name="AboutToShowGroup">
      <arg type="ai" direction="in"/><arg type="ai" direction="out"/><arg type="ai" direction="out"/>
    </method>
    <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
  </interface>
</node>
"""


@dataclass
class MenuItem:
    """One entry of the menu. ``id`` 0 is reserved for the invisible root."""

    id: int
    label: str = ""
    enabled: bool = True
    separator: bool = False
    children: list[MenuItem] = field(default_factory=list)
    on_click: Callable[[], None] | None = None

    def properties(self) -> dict[str, tuple[str, Any]]:
        """Every property, defaults included.

        GNOME's AppIndicator extension only applies the properties a layout
        update contains to an item id it already shows; a property left out
        keeps its previous value. Sending defaults is what re-enables an item
        or turns a submenu back into a plain entry.
        """
        if self.separator:
            return {"type": ("s", "separator"), "visible": ("b", True)}
        return {
            "type": ("s", "standard"),
            "label": ("s", self.label),
            "enabled": ("b", self.enabled),
            "visible": ("b", True),
            "children-display": ("s", "submenu" if self.children else ""),
        }


@dataclass(frozen=True)
class Pixmap:
    width: int
    height: int
    argb32: bytes


def open_session_bus() -> DBusConnection:
    """Connect to the session bus, also when only its socket is known.

    Launchers started outside a graphical terminal may lack
    DBUS_SESSION_BUS_ADDRESS although systemd provides the bus at the
    standard socket, which is how tray.sh detects a desktop session.
    """
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS") or (
        f"unix:path={os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'}/bus"
    )
    return open_dbus_connection(bus=address)


def name_has_owner(conn: DBusConnection, name: str, timeout: float = 2.0) -> bool:
    """Synchronous check; use only before the item is exported."""
    reply = conn.send_and_get_reply(new_method_call(message_bus, "NameHasOwner", "s", (name,)), timeout=timeout)
    return bool(reply.body and reply.body[0])


def request_name(conn: DBusConnection, name: str, timeout: float = 2.0) -> bool:
    """Own ``name`` without queueing; False when another process owns it."""
    reply = conn.send_and_get_reply(
        new_method_call(message_bus, "RequestName", "su", (name, REQUEST_NAME_DO_NOT_QUEUE)),
        timeout=timeout,
    )
    if reply.header.message_type == MessageType.error:
        raise RuntimeError(f"RequestName({name}) failed: {reply.body}")
    return reply.body[0] == REQUEST_NAME_PRIMARY_OWNER


class StatusNotifier:
    """Exports one status icon with a menu on an open session-bus connection."""

    def __init__(
        self,
        conn: DBusConnection,
        *,
        item_id: str,
        title: str,
        pixmaps: Sequence[Pixmap],
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.conn = conn
        self.item_id = item_id
        self.title = title
        self.pixmaps = [(pixmap.width, pixmap.height, pixmap.argb32) for pixmap in pixmaps]
        self.log = log or (lambda message: print(message, file=sys.stderr, flush=True))
        self.tooltip = ""
        self.revision = 1
        self.root = MenuItem(0)
        self.items: dict[int, MenuItem] = {0: self.root}
        self.service_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        self._pending: dict[int, Callable[[Message], None]] = {}
        # Click handlers run after the reply, so a slow action never makes the
        # panel's Event call time out.
        self._after_reply: list[Callable[[], None]] = []

    # -- outgoing ---------------------------------------------------------

    def call(self, message: Message, on_reply: Callable[[Message], None] | None = None) -> None:
        """Send a method call; ``on_reply`` runs later from :meth:`process`."""
        serial = next(self.conn.outgoing_serial)
        if on_reply is not None:
            self._pending[serial] = on_reply
        self.conn.send(message, serial=serial)

    def _signal(self, path: str, interface: str, member: str, signature: str | None = None, body: tuple = ()) -> None:
        self.conn.send(new_signal(DBusAddress(path, interface=interface), member, signature, body))

    def start(self) -> None:
        """Claim the item name, follow watcher restarts and register."""
        if not request_name(self.conn, self.service_name):
            raise RuntimeError(f"could not own {self.service_name}")
        match = f"type='signal',sender='org.freedesktop.DBus',member='NameOwnerChanged',arg0='{WATCHER_NAME}'"
        self.call(new_method_call(message_bus, "AddMatch", "s", (match,)))
        self.register()

    def register(self) -> None:
        def registered(reply: Message) -> None:
            if reply.header.message_type == MessageType.error:
                # Without a watcher yet, the icon registers once one appears.
                self.log(f"Status icon not registered yet: {reply.body}")

        self.call(new_method_call(WATCHER, "RegisterStatusNotifierItem", "s", (self.service_name,)), registered)

    def notify(self, summary: str, body: str) -> None:
        """Show a desktop notification, if a notification server runs."""

        def delivered(reply: Message) -> None:
            if reply.header.message_type == MessageType.error:
                self.log(f"{summary}: {body}")

        self.call(
            new_method_call(NOTIFICATIONS, "Notify", "susssasa{sv}i", ("NeuroCade", 0, "", summary, body, [], {}, -1)),
            delivered,
        )

    def set_tooltip(self, tooltip: str) -> None:
        if tooltip == self.tooltip:
            return
        self.tooltip = tooltip
        self._signal(ITEM_PATH, ITEM_INTERFACE, "NewToolTip")

    def set_menu(self, children: list[MenuItem]) -> None:
        """Replace the whole menu and tell the panel to fetch it again."""
        self.root = MenuItem(0, children=children)
        self.items = {}
        stack = [self.root]
        while stack:
            item = stack.pop()
            if item.id in self.items:
                raise ValueError(f"duplicate menu item id {item.id}")
            self.items[item.id] = item
            stack.extend(item.children)
        self.revision += 1
        self._signal(MENU_PATH, MENU_INTERFACE, "LayoutUpdated", "ui", (self.revision, 0))

    # -- incoming ---------------------------------------------------------

    def process(self, timeout: float | None) -> None:
        """Handle at most one incoming message, waiting up to ``timeout``."""
        try:
            message = self.conn.receive(timeout=timeout)
        except TimeoutError:
            return
        kind = message.header.message_type
        if kind in (MessageType.method_return, MessageType.error):
            callback = self._pending.pop(message.header.fields.get(HeaderFields.reply_serial, -1), None)
            if callback is not None:
                callback(message)
        elif kind == MessageType.method_call:
            self._dispatch(message)
        elif kind == MessageType.signal and message.header.fields.get(HeaderFields.member) == "NameOwnerChanged":
            name, _old_owner, new_owner = message.body
            if name == WATCHER_NAME and new_owner:
                # The panel restarted (e.g. GNOME Shell reloaded): register again.
                self.register()

    def _dispatch(self, message: Message) -> None:
        fields = message.header.fields
        path = fields.get(HeaderFields.path)
        interface = fields.get(HeaderFields.interface)
        member = fields.get(HeaderFields.member)
        try:
            reply = self._handle(path, interface, member, message.body, message)
        except _DBusError as error:
            reply = new_error(message, error.name, "s", (str(error),))
        except Exception as error:  # never let a bad request end the icon
            self.log(f"Error handling {interface}.{member} on {path}: {error!r}")
            reply = new_error(message, "org.freedesktop.DBus.Error.Failed", "s", (str(error),))
        self.conn.send(reply)
        callbacks, self._after_reply = self._after_reply, []
        for callback in callbacks:
            callback()

    def _handle(self, path: str, interface: str | None, member: str, args: tuple, message: Message) -> Message:
        if interface in (INTROSPECTABLE, None) and member == "Introspect":
            xml = {ITEM_PATH: ITEM_INTROSPECTION, MENU_PATH: MENU_INTROSPECTION}.get(path)
            if xml is None:
                raise _DBusError("org.freedesktop.DBus.Error.UnknownObject", f"No object at {path}")
            return new_method_return(message, "s", (xml,))
        if path == ITEM_PATH:
            if interface == PROPERTIES:
                return _properties_reply(ITEM_INTERFACE, self.item_properties(), member, args, message)
            # Activate is deliberately unsupported: GNOME then opens the menu
            # on the first click instead of waiting to tell a double click.
            raise _DBusError("org.freedesktop.DBus.Error.UnknownMethod", f"No method {interface}.{member}")
        if path == MENU_PATH:
            return self._handle_menu(interface, member, args, message)
        raise _DBusError("org.freedesktop.DBus.Error.UnknownObject", f"No object at {path}")

    def item_properties(self) -> dict[str, tuple[str, Any]]:
        return {
            "Category": ("s", "ApplicationStatus"),
            "Id": ("s", self.item_id),
            "Title": ("s", self.title),
            "Status": ("s", "Active"),
            "WindowId": ("i", 0),
            "IconName": ("s", ""),
            "IconPixmap": ("a(iiay)", self.pixmaps),
            "ToolTip": ("(sa(iiay)ss)", ("", [], self.title, self.tooltip)),
            "ItemIsMenu": ("b", True),
            "Menu": ("o", MENU_PATH),
        }

    # -- /MenuBar ---------------------------------------------------------

    def _layout(self, item: MenuItem, depth: int, names: Sequence[str]) -> tuple[int, dict[str, tuple[str, Any]], list]:
        children = []
        if depth != 0:
            children = [(LAYOUT_SIGNATURE, self._layout(child, depth - 1, names)) for child in item.children]
        return item.id, _filtered(item, names), children

    def _click(self, item_id: int, event_id: str) -> bool:
        item = self.items.get(item_id)
        if item is None:
            return False
        if event_id == "clicked" and item.enabled and item.on_click is not None:
            self._after_reply.append(item.on_click)
        return True

    def _handle_menu(self, interface: str | None, member: str, args: tuple, message: Message) -> Message:
        if interface == PROPERTIES:
            values = {"Version": ("u", 3), "TextDirection": ("s", "ltr"), "Status": ("s", "normal")}
            return _properties_reply(MENU_INTERFACE, values, member, args, message)
        if interface not in (MENU_INTERFACE, None):
            raise _DBusError("org.freedesktop.DBus.Error.UnknownInterface", f"No interface {interface}")
        if member == "GetLayout":
            parent_id, depth, names = args
            parent = self.items.get(parent_id)
            if parent is None:
                raise _DBusError("org.freedesktop.DBus.Error.InvalidArgs", f"No menu item {parent_id}")
            return new_method_return(message, f"u{LAYOUT_SIGNATURE}", (self.revision, self._layout(parent, depth, names)))
        if member == "GetGroupProperties":
            ids, names = args
            selected = [self.items[i] for i in ids if i in self.items] if ids else list(self.items.values())
            return new_method_return(message, "a(ia{sv})", ([(item.id, _filtered(item, names)) for item in selected],))
        if member == "Event":
            item_id, event_id, _data, _timestamp = args
            self._click(item_id, event_id)
            return new_method_return(message)
        if member == "EventGroup":
            (events,) = args
            errors = [item_id for item_id, event_id, _data, _ts in events if not self._click(item_id, event_id)]
            return new_method_return(message, "ai", (errors,))
        if member == "AboutToShow":
            return new_method_return(message, "b", (False,))
        if member == "AboutToShowGroup":
            (ids,) = args
            return new_method_return(message, "aiai", ([], [i for i in ids if i not in self.items]))
        raise _DBusError("org.freedesktop.DBus.Error.UnknownMethod", f"No method {member}")


def _properties_reply(own_interface: str, values: dict[str, tuple[str, Any]], member: str, args: tuple, message: Message) -> Message:
    if member == "GetAll":
        return new_method_return(message, "a{sv}", (values if args[0] in (own_interface, "") else {},))
    if member == "Get":
        requested_interface, name = args
        if requested_interface not in (own_interface, "") or name not in values:
            raise _DBusError("org.freedesktop.DBus.Error.UnknownProperty", f"No property {name}")
        return new_method_return(message, "v", (values[name],))
    raise _DBusError("org.freedesktop.DBus.Error.PropertyReadOnly", "Properties are read-only")


def _filtered(item: MenuItem, names: Sequence[str]) -> dict[str, tuple[str, Any]]:
    props = item.properties()
    return {key: value for key, value in props.items() if key in names} if names else props


class _DBusError(Exception):
    def __init__(self, name: str, text: str) -> None:
        super().__init__(text)
        self.name = name
