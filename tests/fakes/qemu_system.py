"""A stand-in for qemu-system-*: daemonizes, writes a pidfile, answers QMP.

FAKE_QEMU_FAIL=1 makes it fail to start. FAKE_QEMU_STUBBORN=1 makes it ignore
system_powerdown, like an OS that hangs on shutdown.
"""

import json
import os
import socket
import sys
import time

args = sys.argv[1:]


def option(name):
    return args[args.index(name) + 1]


qmp = option("-qmp").removeprefix("unix:").split(",")[0]
pidfile = option("-pidfile")
console = option("-serial").removeprefix("file:")
vm_dir = os.path.dirname(pidfile)
with open(os.path.join(vm_dir, "launches.jsonl"), "a") as f:
    f.write(json.dumps(args) + "\n")

if os.environ.get("FAKE_QEMU_FAIL"):
    with open(console, "w") as f:
        f.write("Synchronous Exception at 0x0\n")
    print("qemu-system: failed to initialize hvf", file=sys.stderr)
    sys.exit(1)

read, write = os.pipe()
if os.fork():  # parent: exit once the child is ready, like -daemonize
    os.close(write)
    os.read(read, 1)
    sys.exit(0)

os.setsid()
devnull = os.open(os.devnull, os.O_RDWR)
for fd in (0, 1, 2):  # let the caller's pipes close
    os.dup2(devnull, fd)
with open(pidfile, "w") as f:
    f.write(str(os.getpid()))
if os.path.exists(qmp):
    os.unlink(qmp)
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(qmp)
server.listen()
os.write(write, b"x")

while True:
    conn, _ = server.accept()
    stream = conn.makefile("rwb")
    stream.write(b'{"QMP": {"version": {}, "capabilities": []}}\n')
    stream.flush()
    for line in stream:
        command = json.loads(line)["execute"]
        if command == "query-status":
            reply = {"return": {"status": "running", "running": True}}
        else:
            reply = {"return": {}}
        stream.write(json.dumps(reply).encode() + b"\n")
        stream.flush()
        if command == "quit" or (
            command == "system_powerdown" and not os.environ.get("FAKE_QEMU_STUBBORN")
        ):
            conn.close()
            server.close()
            os.unlink(qmp)
            time.sleep(0.05)
            sys.exit(0)
    conn.close()
