"""Local Project Catalog demo. Administer the SQLite database via CLI and serve read-only requests on loopback."""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import sys
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

IDENTIFIER = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
FIELDS = {"id", "name", "repositories", "dev", "mcpServers"}


def _initialize(db: Path) -> None:
    if not db.exists():
        db.touch(mode=0o600)
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(Path(__file__).with_name("project_schema.sql").read_text(encoding="utf-8"))


def _check_login(url: str, username: str) -> None:
    if not username.strip() or not username.isprintable() or len(username) > 128:
        raise ValueError
    if not url.isprintable() or re.search(r"[\s\\?#]", url):
        raise ValueError
    parsed = urlsplit(url)
    if not parsed.hostname or parsed.username is not None or parsed.port == 0 or parsed.netloc.endswith(":"):
        raise ValueError
    if parsed.scheme == "https":
        return
    if parsed.scheme != "http":
        raise ValueError
    if parsed.hostname != "localhost" and not ipaddress.ip_address(parsed.hostname).is_loopback:
        raise ValueError


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _admin(conn: sqlite3.Connection, args: argparse.Namespace) -> None:
    conn.execute("PRAGMA foreign_keys = ON")
    if args.action == "put":
        config = json.loads(args.file.read_text(encoding="utf-8"))
        if (not isinstance(config, dict) or set(config) != FIELDS or not isinstance(config["id"], str)
                or not re.fullmatch(IDENTIFIER, config["id"]) or not isinstance(config["name"], str)
                or not config["name"].strip() or not isinstance(config["repositories"], list)
                or not isinstance(config["dev"], dict) or set(config["dev"]) != {"env"}
                or not isinstance(config["dev"]["env"], dict)
                or not isinstance(config["mcpServers"], dict)):
            raise ValueError
        conn.execute("INSERT INTO projects VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                     "name=excluded.name, config=excluded.config",
                     (config["id"], config["name"], json.dumps(config, allow_nan=False)))
        return

    if not re.fullmatch(IDENTIFIER, args.subject):
        raise ValueError
    if args.action == "issue":
        token = secrets.token_urlsafe(32)
        # A failed exclusive file create rolls back the credential rotation.
        conn.execute("INSERT INTO credentials VALUES (?, ?) ON CONFLICT(subject) DO UPDATE SET digest=excluded.digest",
                     (args.subject, _digest(token)))
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as out:
            out.write(token + "\n")
        return

    if not re.fullmatch(IDENTIFIER, args.project):
        raise ValueError
    key = (args.subject, args.project)
    if args.action == "grant":
        conn.execute("INSERT OR IGNORE INTO memberships VALUES (?, ?)", key)
    elif args.action == "revoke":
        conn.execute("DELETE FROM memberships WHERE subject=? AND project=?", key)
    elif args.action == "clear-login":
        conn.execute("DELETE FROM dev_logins WHERE subject=? AND project=?", key)
    elif args.action == "login":
        _check_login(args.url, args.username)
        conn.execute("INSERT INTO dev_logins VALUES (?, ?, 'dev', ?, ?) ON CONFLICT(subject, project) "
                     "DO UPDATE SET login_url=excluded.login_url, username=excluded.username",
                     (*key, args.url, args.username))


def _get(db: Path, path: str, authorization: list[str]) -> tuple[int, dict]:
    match = re.fullmatch(r"(?i:Bearer) ([A-Za-z0-9_-]+)", authorization[0]) if len(authorization) == 1 else None
    if not match:
        return 401, {"error": "Bearer token required."}
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("BEGIN")  # One snapshot for both authentication and project membership.
        row = conn.execute("SELECT subject FROM credentials WHERE digest=?", (_digest(match[1]),)).fetchone()
        if not row:
            return 401, {"error": "Invalid bearer token."}
        subject = row[0]
        visible = " FROM projects p JOIN memberships m ON m.project=p.id WHERE m.subject=?"
        if path == "/v1/projects":
            rows = conn.execute("SELECT p.id, p.name" + visible + " ORDER BY p.id", (subject,))
            return 200, {"subject": subject, "projects": [{"id": key, "name": name} for key, name in rows]}
        project = re.fullmatch(rf"/v1/projects/({IDENTIFIER})/config", path)
        if project:
            row = conn.execute("SELECT p.config" + visible + " AND p.id=?", (subject, project[1])).fetchone()
            if row:
                config = json.loads(row[0])
                # Older shared configurations could carry arbitrary DEV fields. Only the membership owns a login.
                config["dev"] = {"env": config["dev"]["env"]}
                login = conn.execute("SELECT environment, login_url, username FROM dev_logins "
                                     "WHERE subject=? AND project=?", (subject, project[1])).fetchone()
                if login:
                    config["dev"]["login"] = {"environment": login[0], "url": login[1], "username": login[2]}
                return 200, {**config, "subject": subject}
        return 404, {"error": "Project or route not found."}


def make_server(db: Path, port: int = 0) -> ThreadingHTTPServer:
    """Bind the catalog only to IPv4 loopback. Each request checks the current database."""
    db = db.resolve()
    _initialize(db)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Request targets may contain private values.

        def do_GET(self):
            try:
                status, payload = _get(db, self.path, self.headers.get_all("Authorization", []))
            except (sqlite3.Error, ValueError):
                status, payload = 503, {"error": "Project catalog unavailable."}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            if status == 401:
                self.send_header("WWW-Authenticate", "Bearer")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("serve", "put", "grant", "revoke", "issue", "login", "clear-login"):
        command = actions.add_parser(action)
        command.add_argument("--db", type=Path, required=True)
        if action == "serve":
            command.add_argument("--port", type=int, required=True)
        elif action == "put":
            command.add_argument("--file", type=Path, required=True)
        else:
            command.add_argument("--subject", required=True)
            if action == "issue":
                command.add_argument("--out", type=Path, required=True, help="New file. Rotates old token.")
            else:
                command.add_argument("--project", required=True)
                if action == "login":
                    command.add_argument("--url", required=True)
                    command.add_argument("--username", required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "serve":
            with make_server(args.db, args.port) as server:
                print(f"http://127.0.0.1:{server.server_port}", flush=True)
                server.serve_forever()
        else:
            _initialize(args.db)
            with closing(sqlite3.connect(args.db)) as conn, conn:
                _admin(conn, args)
    except KeyboardInterrupt:
        return 0
    except FileExistsError:
        print("Token file already exists. Choose a new output path.", file=sys.stderr)
    except sqlite3.IntegrityError:
        print("Add the project and grant membership before setting a DEV login.", file=sys.stderr)
    except (ValueError, RecursionError, OverflowError):
        print("Check the project configuration, identifiers, DEV login or port.", file=sys.stderr)
    except (OSError, sqlite3.Error):
        print("Catalog operation failed. Check database, file paths and port availability.", file=sys.stderr)
    else:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
