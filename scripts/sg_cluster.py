"""Ephemeral PostgreSQL for local synthetic tests. No caller-supplied connection."""
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import socket
import subprocess
from tempfile import TemporaryDirectory

from sg_inventory import ROOT, offline_env


@contextmanager
def isolated(pg_bin):
    binaries = {}
    for name in ("initdb", "pg_ctl", "postgres"):
        exe = pg_bin.resolve() / (name + (".exe" if os.name == "nt" else ""))
        if not exe.is_file():
            raise FileNotFoundError(name)
        binaries[name] = exe
    parent = ROOT / "build/offline"
    parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=parent, prefix="pg-") as tmp:
        env = offline_env()

        def run(name, *args):
            subprocess.run([binaries[name], *args], cwd=tmp, env=env, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        password = secrets.token_urlsafe(32)
        pw = Path(tmp) / "init.tmp"
        pw.write_text(password + "\n", encoding="ascii")
        run("initdb", "-D", "cluster", "-U", "sg_local", "--no-locale", "-E", "UTF8",
            "-A", "scram-sha-256", "--pwfile=init.tmp", "--no-sync")
        pw.unlink()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        options = f"-h 127.0.0.1 -p {port} -F"
        if os.name != "nt":
            options += " -c unix_socket_directories=''"
        try:
            run("pg_ctl", "-D", "cluster", "-l", "local.log", "-o", options, "-w", "start")
            yield dict(env, PGPASSWORD=password,
                       SG_TEST_DATABASE_URL=f"postgresql://sg_local@127.0.0.1:{port}/postgres")
        finally:
            if (Path(tmp) / "cluster/postmaster.pid").is_file():
                run("pg_ctl", "-D", "cluster", "-m", "fast", "-w", "stop")
