"""Elect one GUI process per profile and forward subsequent launches to it."""

import ctypes as C
from ctypes import wintypes as W
from hashlib import sha256
import time

from PyQt6.QtCore import QObject, QTimer, pyqtSignal
from PyQt6.QtNetwork import QAbstractSocket, QLocalServer, QLocalSocket

from .system import api, kernel32


SHOW_SETTINGS = b"show-settings\n"
ACK = b"ok"
ABSENT_SERVER = (QLocalSocket.LocalSocketError.ServerNotFoundError,
                 QLocalSocket.LocalSocketError.ConnectionRefusedError)
ERROR_ALREADY_EXISTS = 183
create_mutex = api(kernel32, "CreateMutexW", W.HANDLE, C.c_void_p, W.BOOL, W.LPCWSTR)
close_handle = api(kernel32, "CloseHandle", W.BOOL, W.HANDLE)


class SingleInstance(QObject):
    show_settings = pyqtSignal()

    def __init__(self, app_dir):
        super().__init__()
        profile = str(app_dir.resolve()).casefold().encode("utf-8")
        self.name = "MoonLyrics-" + sha256(profile).hexdigest()
        self.mutex = None
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self.accept_connections)

    def claim_profile(self):
        # Windows permits multiple QLocalServers on the same pipe. The mutex
        # elects one listener and the OS releases its handle if it crashes.
        C.set_last_error(0)
        handle = create_mutex(None, False, "Global\\" + self.name)
        if not handle:
            raise C.WinError(C.get_last_error())
        if C.get_last_error() == ERROR_ALREADY_EXISTS:
            close_handle(handle)
            return False
        self.mutex = handle
        return True

    def start(self, timeout=1000):
        """Return True for the primary or False after notifying an existing one."""
        deadline = time.monotonic() + timeout / 1000
        while True:
            remaining = max(1, round((deadline - time.monotonic()) * 1000))
            if self.claim_profile():
                try:
                    if self.notify_primary(remaining):
                        self.close()
                        return False
                    if not self.server.listen(self.name):
                        if self.server.serverError() == QAbstractSocket.SocketError.AddressInUseError:
                            QLocalServer.removeServer(self.name)
                            if self.server.listen(self.name):
                                return True
                        raise OSError(self.server.errorString())
                    return True
                except Exception:
                    self.close()
                    raise
            if self.notify_primary(remaining):
                return False
            if time.monotonic() >= deadline:
                raise OSError("Could not connect to the running MoonLyrics instance")
            time.sleep(.02)

    def notify_primary(self, timeout):
        deadline = time.monotonic() + timeout / 1000
        socket = QLocalSocket()
        socket.connectToServer(self.name)
        if not socket.waitForConnected(timeout):
            if socket.error() in ABSENT_SERVER:
                return False
            raise OSError(socket.errorString())
        if socket.write(SHOW_SETTINGS) != len(SHOW_SETTINGS):
            raise OSError(socket.errorString())
        socket.flush()
        reply = bytearray()
        while len(reply) < len(ACK):
            if not socket.bytesAvailable():
                remaining = max(0, round((deadline - time.monotonic()) * 1000))
                if not socket.waitForReadyRead(remaining):
                    raise OSError("MoonLyrics did not acknowledge the settings request")
            reply.extend(socket.read(len(ACK) - len(reply)))
        socket.disconnectFromServer()
        if reply != ACK:
            raise OSError("MoonLyrics returned an invalid settings acknowledgment")
        return True

    def accept_connections(self):
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            socket.setReadBufferSize(len(SHOW_SETTINGS))
            socket.disconnected.connect(socket.deleteLater)
            socket.readyRead.connect(lambda connection=socket: self.read_message(connection))
            expiry = QTimer(socket)
            expiry.setSingleShot(True)
            expiry.timeout.connect(socket.disconnectFromServer)
            expiry.start(1500)
            self.read_message(socket)
            if socket.state() == QLocalSocket.LocalSocketState.UnconnectedState:
                socket.deleteLater()

    def read_message(self, socket):
        if not socket.canReadLine() and socket.bytesAvailable() < len(SHOW_SETTINGS):
            return
        if bytes(socket.readLine()) == SHOW_SETTINGS:
            socket.readyRead.disconnect()
            socket.write(ACK)
            socket.flush()
            self.show_settings.emit()
        else:
            socket.disconnectFromServer()

    def close(self):
        self.server.close()
        for socket in self.server.findChildren(QLocalSocket):
            socket.abort()
        if self.mutex:
            close_handle(self.mutex)
            self.mutex = None
