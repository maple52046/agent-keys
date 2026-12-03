import os
import socket
import socketserver
import subprocess
import sys
import textwrap
import threading
import time

from support import ROOT, SECRET, IsolatedTestCase

from agent_keys import proxy, tunnel

# Stands in for `ssh -N -L 127.0.0.1:L:127.0.0.1:R host`: forwards local port L to local port R.
FORWARDING_SSH = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import os, socket, sys, threading
    args = sys.argv[1:]
    spec = args[args.index("-L") + 1]
    _, lport, _, rport = spec.split(":")
    with open(os.environ["FAKE_SSH_PIDFILE"], "w") as fh:
        fh.write(str(os.getpid()))
    def pump(a, b):
        try:
            while data := a.recv(65536):
                b.sendall(data)
        except OSError:
            pass
        finally:
            b.close()
    server = socket.create_server(("127.0.0.1", int(lport)))
    while True:
        client, _ = server.accept()
        upstream = socket.create_connection(("127.0.0.1", int(rport)))
        threading.Thread(target=pump, args=(client, upstream), daemon=True).start()
        threading.Thread(target=pump, args=(upstream, client), daemon=True).start()
    """
)

# Connects through $HTTPS_PROXY to the echo server and prints what came back.
TUNNEL_CHECK = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import os, socket
    host, port = os.environ["HTTPS_PROXY"].removeprefix("http://").split(":")
    with socket.create_connection((host, int(port))) as sock:
        sock.sendall(("CONNECT 127.0.0.1:%s HTTP/1.1\\r\\n\\r\\n" % os.environ["ECHO_PORT"]).encode())
        status = sock.recv(1024).split(b"\\r\\n")[0].decode()
        sock.sendall(b"ping")
        print(status, sock.recv(1024).decode(), os.environ.get("CURSOR_API_KEY", ""))
    """
)


class _Echo(socketserver.BaseRequestHandler):
    def handle(self):
        while data := self.request.recv(1024):
            self.request.sendall(data)


class ProxyTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.echo = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Echo)
        self.echo.daemon_threads = True
        threading.Thread(target=self.echo.serve_forever, daemon=True).start()
        self.addCleanup(self.echo.server_close)
        self.addCleanup(self.echo.shutdown)
        self.echo_port = self.echo.server_address[1]
        self.proxy_port = tunnel.free_local_port()
        self.proxy = subprocess.Popen(
            [sys.executable, str(ROOT / "bin" / "agent-keys"), "proxy", "serve", "--port", str(self.proxy_port),
             "--allow", "127.0.0.1:*", "--allow", "*.example.com"],
            stderr=subprocess.DEVNULL,
        )  # fmt: skip
        self.addCleanup(self.proxy.wait)
        self.addCleanup(self.proxy.terminate)
        for _ in range(50):
            if tunnel.listening(self.proxy_port):
                break
            time.sleep(0.1)

    def connect(self, request: bytes) -> tuple[str, socket.socket]:
        sock = socket.create_connection(("127.0.0.1", self.proxy_port))
        self.addCleanup(sock.close)
        sock.sendall(request)
        return sock.recv(1024).split(b"\r\n")[0].decode(), sock

    def test_rules(self):
        rules = ["llm.example.com", "*.cursor.sh:443", "10.0.0.1:*"]
        self.assertTrue(proxy.allowed("llm.example.com", 443, rules))
        self.assertFalse(proxy.allowed("llm.example.com", 80, rules))
        self.assertTrue(proxy.allowed("API2.cursor.sh", 443, rules))
        self.assertTrue(proxy.allowed("10.0.0.1", 8443, rules))
        self.assertFalse(proxy.allowed("evil.com", 443, rules))

    def test_connect_allowed_denied_and_bad_method(self):
        status, sock = self.connect(f"CONNECT 127.0.0.1:{self.echo_port} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        self.assertEqual(status, "HTTP/1.1 200 Connection established")
        sock.sendall(b"hello")
        self.assertEqual(sock.recv(1024), b"hello")
        self.assertEqual(self.connect(b"CONNECT evil.com:443 HTTP/1.1\r\n\r\n")[0], "HTTP/1.1 403 Forbidden")
        self.assertEqual(self.connect(b"GET http://x/ HTTP/1.1\r\n\r\n")[0], "HTTP/1.1 405 Method Not Allowed")

    def test_runas_via_forwards_and_closes_the_tunnel(self):
        for name, text in (("ssh", FORWARDING_SSH), ("tunnelcheck", TUNNEL_CHECK)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        self.init_store()
        self.add_cred("bob-cursor", "cursor")
        pidfile = self.tmp / "ssh.pid"
        proc = self.runas(
            "--via", f"hub:{self.proxy_port}", "bob-cursor", "tunnelcheck",
            env={"FAKE_SSH_PIDFILE": str(pidfile), "ECHO_PORT": str(self.echo_port)},
        )  # fmt: skip
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"HTTP/1.1 200 Connection established ping {SECRET}")
        ssh_pid = int(pidfile.read_text())
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(ssh_pid, 0)

    def test_on_with_proxy(self):
        from test_remote import FAKE_SSH

        (self.bin / "ssh").write_text(FAKE_SSH)
        (self.bin / "ssh").chmod(0o755)
        os.environ.update(FAKE_SSH_LOG=str(self.tmp / "log"), FAKE_REMOTE_HOME=str(self.tmp))
        self.init_store()
        self.add_cred("bob-cursor", "cursor")
        proc = self.runas("--on", "far", f"--proxy={self.proxy_port}", "bob-cursor", "probe")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proxy_url = self.probe_output(proc)["env"].get("HTTPS_PROXY", "")
        self.assertRegex(proxy_url, r"^http://127\.0\.0\.1:\d+$")
        unused = tunnel.free_local_port()
        proc = self.runas("--on", "far", f"--proxy={unused}", "bob-cursor", "probe")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no agent-keys proxy", proc.stderr)

    def test_proxy_routes_use_canonical_provider_urls(self):
        from test_remote import FAKE_SSH

        (self.bin / "ssh").write_text(FAKE_SSH)
        (self.bin / "ssh").chmod(0o755)
        os.environ.update(FAKE_SSH_LOG=str(self.tmp / "log"), FAKE_REMOTE_HOME=str(self.tmp))
        self.init_store()
        self.add_provider("gw")
        self.add_cred("alice-gw", "gw")
        self.cli("node", "add", "far", "--trust", "push", "--ssh", "far")
        self.cli("var", "set", "--node", "far", "gw", "gateway", "https://127.0.0.1:59527")
        self.cli("var", "set", "gw", "gateway", "https://127.0.0.1:1111")
        direct = self.probe_output(self.runas("--on", "far", "alice-gw", "claude"))
        self.assertEqual(direct["settings"]["env"]["ANTHROPIC_BASE_URL"], "https://127.0.0.1:59527/anthropic")
        proxied = self.probe_output(self.runas("--on", "far", f"--proxy={self.proxy_port}", "alice-gw", "claude"))
        self.assertEqual(proxied["settings"]["env"]["ANTHROPIC_BASE_URL"], "https://127.0.0.1:1111/anthropic")
        (self.bin / "ssh").write_text(FORWARDING_SSH)
        env = {"FAKE_SSH_PIDFILE": str(self.tmp / "ssh.pid")}
        via = self.probe_output(self.runas("--via", f"hub:{self.proxy_port}", "alice-gw", "claude", env=env))
        self.assertEqual(via["settings"]["env"]["ANTHROPIC_BASE_URL"], "https://llm-gateway.example.com/anthropic")

    def test_option_conflicts(self):
        self.init_store()
        self.add_cred("bob-cursor", "cursor")
        self.assertEqual(self.runas("--proxy", "bob-cursor", "probe").returncode, 2)
        self.assertEqual(self.runas("--on", "h", "--tmux", "t", "--proxy", "bob-cursor", "probe").returncode, 2)
        self.assertEqual(self.runas("--on", "h", "--via", "x", "bob-cursor", "probe").returncode, 2)
