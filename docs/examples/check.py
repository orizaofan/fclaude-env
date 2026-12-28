"""Show only a small set of local, non-identifying runtime fields."""
import os
import platform
import socket

print("OS:", platform.freedesktop_os_release()["PRETTY_NAME"])
print("Architecture:", platform.machine())
print("Working directory:", os.getcwd())
print("User ID:", os.getuid())
print("Network interfaces:", ", ".join(name for _, name in socket.if_nameindex()))
print("Mac /Users mounted:", os.path.ismount("/Users"))
print("SSH agent forwarded:", bool(os.environ.get("SSH_AUTH_SOCK")))
