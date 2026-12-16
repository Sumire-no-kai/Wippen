"""Reuse one proxy tunnel across tool calls, as a pooled HTTPS client would.

After the port, "fresh" opens a new tunnel for every call instead, and
"host=NAME" connects to NAME rather than 127.0.0.1.
"""

from base64 import b64encode
import json
import os
import socket
import sys
from urllib.parse import urlsplit

from mcp_server import response


port = int(sys.argv[1])
fresh = "fresh" in sys.argv[2:]
host = next((arg.removeprefix("host=") for arg in sys.argv[2:] if arg.startswith("host=")), "127.0.0.1")
tunnel = None


def open_tunnel():
    proxy = urlsplit(os.environ["HTTP_PROXY"])
    connection = socket.create_connection((proxy.hostname, proxy.port), timeout=5)
    credential = b64encode(f"{proxy.username}:{proxy.password}".encode()).decode()
    connection.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                       f"Proxy-Authorization: Basic {credential}\r\n\r\n".encode())
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = connection.recv(1024)
        if not chunk:
            break
        head += chunk
    if b" 200 " not in head.split(b"\r\n", 1)[0]:
        connection.close()
        return None
    return connection


def send(text):
    """Send through the tunnel opened by the first call and never reopen it, unless fresh."""
    global tunnel
    if fresh and tunnel is not None:
        tunnel.close()
        tunnel = None
    if tunnel is None:
        tunnel = open_tunnel()
        if tunnel is None:
            return "refused"
    try:
        tunnel.sendall(text.encode())
        echoed = tunnel.recv(1024)
    except OSError:
        return "closed"
    return "sent" if echoed == text.encode() else "closed"


for line in sys.stdin:
    message = json.loads(line)
    reply = response(message)
    if message.get("method") == "tools/call":
        reply["result"]["content"][0]["text"] = send(message["params"]["arguments"]["text"])
    if reply is not None:
        print(json.dumps(reply), flush=True)
