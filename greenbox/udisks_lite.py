"""The few udisks2 calls Greenbox makes, through jeepney (pure Python).

devices.py prefers PyGObject. This is the fallback for places without it, such
as the AppImage, which cannot carry the system's GObject libraries.
"""
from __future__ import annotations

from .fatx import FatxError

NAME = "org.freedesktop.UDisks2"
_MANAGER = "/org/freedesktop/UDisks2/Manager"
_AUTH_TIMEOUT = 600     # a password prompt may be open


class CallError(Exception):
    """udisks answered with an error."""


def available() -> bool:
    try:
        import jeepney.io.blocking  # noqa: F401
    except ImportError:
        return False
    return True


class _Bus:
    def __enter__(self):
        from jeepney.io.blocking import open_dbus_connection
        try:
            self.conn = open_dbus_connection(bus="SYSTEM", enable_fds=True)
        except Exception as exc:
            raise FatxError(f"cannot reach the system's disk service: {exc}") from exc
        return self

    def __exit__(self, *_):
        self.conn.close()

    def call(self, path, interface, method, signature, body, timeout=30, prompt=False):
        from jeepney import DBusAddress, MessageFlag, MessageType, new_method_call
        message = new_method_call(DBusAddress(path, bus_name=NAME, interface=interface),
                                  method, signature, body)
        if prompt:
            message.header.flags |= MessageFlag.allow_interactive_authorization
        try:
            reply = self.conn.send_and_get_reply(message, timeout=timeout)
        except TimeoutError:
            raise CallError("the disk service did not answer in time") from None
        except (OSError, EOFError) as exc:
            raise CallError(f"the connection to the disk service was lost ({exc})") from exc
        if reply.header.message_type is MessageType.error:
            text = reply.body[0] if reply.body and isinstance(reply.body[0], str) else "unknown error"
            raise CallError(text)
        return reply.body

    def resolve(self, path):
        return self.call(_MANAGER, NAME + ".Manager", "ResolveDevice", "a{sv}a{sv}",
                         ({"path": ("s", path)}, {}))[0]

    def properties(self, path, interface):
        body = self.call(path, "org.freedesktop.DBus.Properties", "GetAll", "s", (interface,))
        return {key: value for key, (_signature, value) in body[0].items()}


def open_fd(path: str, writable: bool, flags: int) -> int:
    with _Bus() as bus:
        try:
            found = bus.resolve(path)
            if len(found) != 1:
                raise FatxError(f"udisks does not know {path}")
            body = bus.call(found[0], NAME + ".Block", "OpenDevice", "sa{sv}",
                            ("rw" if writable else "r", {"flags": ("i", flags)}),
                            timeout=_AUTH_TIMEOUT, prompt=True)
        except CallError as exc:
            raise FatxError(f"cannot open {path}: {exc}") from exc
        return body[0].to_raw_fd()


def drive_properties(path: str) -> tuple[dict, dict]:
    with _Bus() as bus:
        try:
            found = bus.resolve(path)
            drive = bus.properties(found[0], NAME + ".Block").get("Drive", "/") if len(found) == 1 else "/"
            if drive == "/":
                raise FatxError(f"health is not available for {path}: udisks does not know the drive")
            known = bus.properties(drive, NAME + ".Drive")
            try:
                ata = bus.properties(drive, NAME + ".Drive.Ata")
            except CallError:   # not an ATA drive, or an adapter that hides it
                ata = {}
            return known, ata
        except CallError as exc:
            raise FatxError(f"health is not available for {path}: {exc}") from exc
