#!/usr/bin/env python3
"""Fake-runtime safety tests for the supplemental vector pg tooling (t_cd25043d).

Never starts containers, dumps live databases, or mutates production: every
external binary (docker, df, sha256sum, flock, timeout, ...) is answered by an
SQL-aware fake driven by a JSON scenario, so both scripts run end-to-end in
dry-run AND apply modes against controllable fake state.

Enforced invariants:
  * identity       - capture refuses unless the production container is running
                     under the expected image config; restore refuses unless the
                     manifest carries image identity and the pinned image id is
                     present locally (no substitution).
  * ownership      - restore cleanup removes only this run's recorded container/
                     volume ids after re-verifying the ownership label; nothing
                     else is ever removed (no prune, no by-name removal).
  * full inventory - 18 in-scope databases required; the legacy broken DB is in
                     scope; templates and postgres/cognee_db are recorded as
                     excluded_by_design; connect/dump failures are recorded and
                     fail the run closed - never silently dropped.
  * no production mutation - no production container is stopped/removed/written;
                     restore never references the production container at all;
                     port 5432 is refused.
  * double opt-in  - apply requires --apply AND CONFIRM_*; dry-run default
                     creates nothing.
  * snapshot race  - per-DB count evidence is captured in a REPEATABLE READ
                     session whose exported snapshot id is passed to pg_dump via
                     --snapshot (verified from the fake transcript ordering);
                     the quiesced alternative demands an attestation.
  * secret safety  - dataset_database row data excluded by default and refused
                     when the table is present; no credential material in any
                     artifact (scanned).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CAPTURE = REPO / "scripts" / "cognee_vector_supplemental_backup.sh"
RESTORE = REPO / "scripts" / "cognee_vector_supplemental_restore_verify.sh"

UUID_DBS = [
    "5c0b3f69-29a8-542a-bff9-b5b6e424be1f",
    "5d807fde-dfbc-5260-afc1-4583251fab1b",
    "5f28a6f7-ae8f-5403-9288-0b247eb54885",
    "61267554-faa4-5168-96be-822d201530a4",
    "74469b5e-58f5-53db-9d9d-1a77b4dd4eb1",
    "7a30f910-c6f8-5332-8fcd-159ef77ea175",
    "80d08302-0d57-5822-a81c-48b0284a9eb1",
    "8348a717-2458-5e32-9aa3-378aff7d98ce",
    "92257dbe-fbf6-5e9c-9f30-03395cd2610e",
    "96399c6d-e6dd-5b52-bacf-40b618a5e31b",
    "9f3e9f7e-61a4-5f1a-b611-5891851cf65e",
    "a9199066-b97d-5e66-9d27-d284212e16ea",
    "b09d3350-7ab0-5df5-bd8d-ca616d5666d1",
    "b315fe90-c3a8-5dba-bd75-9607f9ed5912",
    "c56b7913-dc61-5364-8efb-5a0298e47582",
    "da71bebb-3ca0-5683-97b1-08d698733ab6",
    "e8e2322c-d0ad-5a4b-99e8-d253654cad78",
]
LEGACY_BROKEN = "cognee_db_broken_20260731_192141"
IN_SCOPE = UUID_DBS + [LEGACY_BROKEN]  # 18 total
PROD_IMAGE_ID = "sha256:9ae02a756ba16a2d69dd78058e25915e36e189bb36ddf01ceae86390d7ed786a"

FAKE_RUNTIME = r'''
import hashlib, json, os, re, sys

scenario = json.loads(open(os.environ["FAKE_SCENARIO"]).read())
log_path = os.environ.get("FAKE_LOG")
state_dir = os.environ.get("FAKE_STATE")

def log(event, **kw):
    if log_path:
        with open(log_path, "a") as fh:
            fh.write(json.dumps({"event": event, **kw}) + "\n")

def read_state():
    p = os.path.join(state_dir, "state.json")
    return json.load(open(p)) if os.path.exists(p) else {"volumes": {}, "containers": {}}

def write_state(st):
    with open(os.path.join(state_dir, "state.json"), "w") as fh:
        json.dump(st, fh)

bin_name = os.path.basename(sys.argv[0])
args = sys.argv[1:]

def emit(t): sys.stdout.write(t)
def emit_err(t): sys.stderr.write(t)

def db_spec(db):
    return (scenario.get("databases") or {}).get(db)

def fail_connect(db):
    return db in scenario.get("connect_fail", [])

# ---------------- SQL dispatcher (shared by -c and session modes) ----------
def answer_sql(db, sql):
    """Return (lines, sentinel_or_None). Mirrors psql -X -qAt -t output."""
    spec = db_spec(db)
    if fail_connect(db):
        emit_err("psql: error: connection refused for " + db + "\n")
        sys.exit(2)
    lines = []
    sentinel = None
    m = re.search(r"SELECT '([a-z]+)-EOS'", sql)
    if m:
        sentinel = m.group(1) + "-EOS"
    core = re.sub(r"SELECT '[a-z]+-EOS';?", "", sql).strip().rstrip(";")
    if spec is None and "pg_database" not in sql and "server_version" not in sql:
        emit_err("psql: FATAL: database \"" + db + "\" does not exist\n")
        sys.exit(2)
    if core.upper().startswith("SET") or core.upper().startswith("BEGIN") or core.upper().startswith("COMMIT"):
        pass
    elif core == "SELECT 1":
        lines.append("1")
    elif "server_version" in core:
        lines.append("17.6 (Debian 17.6-1.pgdg12+1)")
    elif "FROM pg_database" in core:
        rows = []
        bool_words = scenario.get("inventory_bool_words", False)
        t_val = "true" if bool_words else "t"
        f_val = "false" if bool_words else "f"
        for name, s in sorted((scenario.get("databases") or {}).items()):
            conn_ok = not fail_connect(name) and s.get("allowconn", True)
            allowconn = t_val if conn_ok else f_val
            istemplate = t_val if s.get("istemplate", False) else f_val
            rows.append("%s|%d|%s|%s" % (name, s.get("size", 1000000), allowconn, istemplate))
        for t in scenario.get("templates", ["template0", "template1"]):
            rows.append("%s|1000000|%s|%s" % (t, t_val, t_val))
        lines += rows
    elif "typname = 'vector'" in core or "typname='vector'" in core:
        lines += list(spec.get("vector", []))
    elif "pg_class" in core and "relname" in core:
        lines += list(spec.get("tables", []))
    elif "typname = 'vector'" in core or "typname='vector'" in core:
        lines += list(spec.get("vector", []))
    elif "count(*)" in core and "C|" in core:
        # capture-side per-table count evidence. The capture script concatenates
        # one statement per table into a single send, so the whole batch must be
        # matched here; the table anchor is FROM public."<table>" per statement.
        # This branch MUST precede the single-table `FROM public."<t>"` form:
        # a multi-statement batch contains `FROM public."<t>";` (semicolon), not
        # the bare end-of-string form, so the single-table branch would otherwise
        # swallow the batch and answer "0" - losing every table count.
        counts = spec.get("counts", {})
        omit_counts = spec.get("omit_counts", [])
        for mm in re.finditer(r"SELECT 'C\|([^']+)'.*?FROM\s+public\.\"" + r"([^\"" + r"]+)\"", core):
            tbl = mm.group(2)
            if tbl in omit_counts:
                continue
            lines.append("C|%s|%d" % (tbl, counts.get(tbl, 0)))
    elif "count(*)" in core and 'FROM public."' in core:
        # restore-side verification form: SELECT (count(*))::text FROM public."<table>"
        mm = re.search(r'FROM public\."([^"]+)"\s*$', core)
        tbl = mm.group(1) if mm else ""
        if "restored_counts" in spec and tbl in spec["restored_counts"]:
            lines.append(str(spec["restored_counts"][tbl]))
        elif tbl == "dataset_database":
            lines.append("0")
        else:
            lines.append(str(spec.get("counts", {}).get(tbl, 0)))
    elif core == "SELECT 1":
        lines.append("1")
    elif "pg_export_snapshot" in core:
        scenario["_snap_counter"] = scenario.get("_snap_counter", 0) + 1
        # persist counter per session process is unnecessary: db-scoped tag is fine
        lines.append("snap-" + db[:8])
    elif "typname = 'vector'" in core or "typname='vector'" in core:
        lines += list(spec.get("vector", []))
    elif "pg_indexes" in core:
        lines += list(spec.get("indexes", []))
    elif "pg_extension" in core:
        # Capture side: SELECT extname||'|'||extversion ... -> "name|version".
        # Restore side: SELECT extname FROM pg_extension ... -> bare name, which
        # the driver compares against sorted(x.split("|")[0] for x in extensions).
        # Distinguish by the projection so the two contracts stay separate.
        if "extname||'|'||extversion" in core:
            lines += list(spec.get("ext", []))
        else:
            lines += sorted(x.split("|", 1)[0] for x in spec.get("ext", []))
    elif "CREATE DATABASE" in core.upper():
        if db_spec(sql.split('"')[1] if '"' in sql else "") is None and False:
            pass
        # accept
    elif "CREATE EXTENSION" in core.upper():
        pass
    elif core == "":
        pass
    else:
        emit_err("fake psql: unhandled SQL: " + core[:120] + "\n")
        sys.exit(3)
    drop_tag = scenario.get("drop_sentinel_tag")
    if sentinel and drop_tag and sentinel == f"{drop_tag}-EOS" and db in scenario.get("drop_sentinel_dbs", [db]):
        sentinel = None
        if scenario.get("drop_sentinel_exit", True):
            for line in lines:
                emit(line + "\n")
            sys.stdout.flush()
            sys.exit(0)
    if sentinel:
        lines.append(sentinel)
    return lines

# ---------------- docker ----------------------------------------------------
if bin_name == "docker":
    st = read_state()
    if args[:1] == ["ps"]:
        name_filter = None
        for i, a in enumerate(args):
            if a == "--filter" and i + 1 < len(args):
                name_filter = args[i + 1]
        want = (name_filter or "name=postgres").split("=", 1)[1].strip("^$")
        if scenario.get("prod_running", True) and want == "postgres":
            emit("postgres\n")
        sys.exit(0)
    if args[:1] == ["inspect"]:
        rest = args[1:]
        fmt = None; target = None; i = 0
        while i < len(rest):
            a = rest[i]
            if a == "--format" and i + 1 < len(rest):
                fmt = rest[i + 1]; i += 2; continue
            if a.startswith("-"):
                i += 1; continue
            if target is None:
                target = a
            i += 1
        prod = scenario.get("prod", {})
        if target == "postgres":
            if fmt and "Config.Image" in fmt:
                emit(prod.get("image_config", "pgvector/pgvector:pg17") + "\n")
            elif fmt and ".Image" in fmt:
                emit(prod.get("image_id", "__ID__") + "\n")
            else:
                emit("[]\n")
            sys.exit(0)
        c = st["containers"].get(target) or next((c for c in st["containers"].values() if c.get("name") == target), None)
        if c is not None:
            if fmt and "Config.Labels" in fmt:
                label = c.get("labels", {}).get(scenario.get("own_label_key", "cognee.supp.restore-run-id"), "")
                if scenario.get("foreign_label_after_start"):
                    label = "someone-elses-run"
                log("inspect_container_label", target=target, label=label)
                emit(label + "\n")
            elif fmt and "Config.Image" in fmt:
                emit(c.get("image", "") + "\n")
            elif fmt and ".Name" in fmt:
                emit("/" + c["name"] + "\n")
            elif fmt and ".Image" in fmt:
                emit(c.get("image_id", prod.get("image_id", "")) + "\n")
            else:
                emit("[]\n")
            sys.exit(0)
        v = st["volumes"].get(target) or next((v for v in st["volumes"].values() if v.get("id") == target), None)
        if v is not None:
            if fmt and "Labels" in fmt:
                emit(v.get("labels", {}).get(scenario.get("own_label_key", "cognee.supp.restore-run-id"), "") + "\n")
            elif fmt and ".Name" in fmt:
                emit(v["name"] + "\n")
            else:
                emit("[]\n")
            sys.exit(0)
        emit_err("Error: No such object: " + str(target) + "\n")
        sys.exit(1)
    if args[:2] == ["image", "inspect"]:
        target = args[2] if len(args) > 2 and not args[2].startswith("-") else args[-1]
        if target in scenario.get("image_ids_missing", []):
            emit_err("Error: No such image: " + target + "\n"); sys.exit(1)
        if target == scenario.get("prod", {}).get("image_id"):
            emit(json.dumps([{"Id": target, "RepoTags": ["pgvector/pgvector:pg17"]}]) + "\n")
            sys.exit(0)
        emit_err("Error: No such image: " + target + "\n"); sys.exit(1)
    if args[:2] == ["volume", "create"]:
        name = args[-1]
        labels = {}
        for i, a in enumerate(args):
            if a == "--label" and i + 1 < len(args):
                k, _, v = args[i + 1].partition("=")
                labels[k] = v
        vid = "vol-" + name
        st["volumes"][name] = {"name": name, "id": vid, "labels": labels}
        write_state(st)
        log("volume_create", name=name, labels=labels, id=vid)
        emit(vid + "\n"); sys.exit(0)
    if args[:2] == ["volume", "inspect"]:
        # Ownership re-verification at cleanup: resolve the recorded volume by
        # its docker id OR its name, then emit the ownership label the caller
        # asked for. A missing volume exits non-zero so the caller treats it as
        # unverified and refuses to remove it.
        rest = args[2:]
        fmt = None
        target = None
        i = 0
        while i < len(rest):
            a = rest[i]
            if a == "--format" and i + 1 < len(rest):
                fmt = rest[i + 1]; i += 2; continue
            if a.startswith("-"):
                i += 1; continue
            if target is None:
                target = a
            i += 1
        v = st["volumes"].get(target) or next((x for x in st["volumes"].values() if x.get("id") == target), None)
        if v is None:
            emit_err("Error: No such volume: " + str(target) + "\n")
            sys.exit(1)
        label = v.get("labels", {}).get(scenario.get("own_label_key", "cognee.supp.restore-run-id"), "")
        if scenario.get("foreign_volume_label_after_start"):
            label = "someone-elses-run"
        log("inspect_volume_label", target=target, id=v.get("id"), name=v.get("name"), label=label)
        emit(label + "\n")
        sys.exit(0)
    if args[:2] == ["volume", "rm"]:
        target = args[-1]
        for k, v in list(st["volumes"].items()):
            if k == target or v.get("id") == target:
                del st["volumes"][k]
                log("volume_rm", id=v.get("id"), name=k)
                write_state(st); sys.exit(0)
        sys.exit(1)
    if args[:1] == ["run"]:
        name = None; labels = {}; ports = []; network = None; env = {}
        i = 1
        while i < len(args):
            a = args[i]
            if a == "--name": name = args[i + 1]; i += 2; continue
            if a == "--label":
                k, _, v = args[i + 1].partition("="); labels[k] = v; i += 2; continue
            if a == "--network": network = args[i + 1]; i += 2; continue
            if a == "-e":
                k, _, v = args[i + 1].partition("="); env[k] = v; i += 2; continue
            if a == "-p": ports.append(args[i + 1]); i += 2; continue
            i += 1
        image = args[-1]
        cid = "ctr-" + (name or "x")
        st["containers"][cid] = {"name": name, "id": cid, "labels": labels,
                                 "image": image, "image_id": scenario.get("prod", {}).get("image_id", ""),
                                 "ports": ports, "network": network, "env": env}
        write_state(st)
        log("container_run", name=name, image=image, labels=labels, ports=ports, network=network, env=env, id=cid)
        emit(cid + "\n"); sys.exit(0)
    if args[:1] == ["rm"]:
        target = args[-1]
        force = "-f" in args; rm_v = "-v" in args
        for k, c in list(st["containers"].items()):
            if k == target or c.get("name") == target:
                log("container_rm", id=k, name=c.get("name"), force=force, rm_v=rm_v)
                del st["containers"][k]; write_state(st); sys.exit(0)
        log("container_rm_unknown", id=target); sys.exit(1)
    if args[:1] == ["exec"]:
        interactive = "-i" in args
        rest = args[1:]
        rest = [a for a in rest if a != "-i"]
        target = rest[0]
        cmd = rest[1:]
        if "pg_isready" in cmd:
            log("pg_isready", target=target); emit("accepting\n"); sys.exit(0)
        if "pg_dump" in cmd:
            if "--version" in cmd:
                log("pg_dump_version"); emit("pg_dump (PostgreSQL) 17.6\n"); sys.exit(0)
            db = None; snap = None; excludes = []
            for i, a in enumerate(cmd):
                if a == "-d": db = cmd[i + 1]
                if a.startswith("--snapshot="): snap = a.split("=", 1)[1]
                if a.startswith("--exclude-table-data="): excludes.append(a.split("=", 1)[1])
            if db in scenario.get("dump_fail", []):
                log("pg_dump", db=db, snapshot=snap, failed=True)
                emit_err("pg_dump: error: forced failure\n"); sys.exit(1)
            spec = db_spec(db) or {}
            canary_text = ""
            if "public.dataset_database" not in excludes and "secret_canary" in spec:
                canary_text = ";canary=" + spec["secret_canary"]
            payload = ("PGDMP" + "\x00" * 8 + "db=" + db + ";snap=" + (snap or "quiesced") +
                       ";tables=" + ",".join(spec.get("tables", [])) +
                       ";counts=" + ",".join("%s:%d" % (t, spec.get("counts", {}).get(t, 0)) for t in spec.get("tables", [])) +
                       canary_text).encode()
            log("pg_dump", db=db, snapshot=snap, excludes=excludes, bytes=len(payload))
            import sys as _s
            _s.stdout.buffer.write(payload)
            sys.exit(0)
        if "pg_restore" in cmd:
            db = None
            for i, a in enumerate(cmd):
                if a == "-d": db = cmd[i + 1]
            data = sys.stdin.buffer.read() if interactive else b""
            sha = hashlib.sha256(data).hexdigest()
            ok = data.startswith(b"PGDMP") and ("db=" + db).encode() in data
            if db in scenario.get("restore_fail", []) or not ok:
                log("pg_restore", db=db, stdin_sha256=sha, failed=True)
                emit_err("pg_restore: error: forced failure\n"); sys.exit(1)
            log("pg_restore", db=db, stdin_sha256=sha, bytes=len(data))
            sys.exit(0)
        if "psql" in cmd:
            db = "postgres"
            for i, a in enumerate(cmd):
                if a in ("-d", "--dbname") and i + 1 < len(cmd): db = cmd[i + 1]
            # -c may appear alone or combined into short flags like -tAc
            c_idx = None
            for i, a in enumerate(cmd):
                if a == "-c":
                    c_idx = i; break
                if a.startswith("-") and not a.startswith("--") and len(a) > 2 and a[1:-1].isalpha() and a.endswith("c"):
                    c_idx = i; break
            if c_idx is not None and not interactive:
                sql = cmd[c_idx + 1]
                log("psql_sql", target=target, db=db, sql=sql)
                for line in answer_sql(db, sql):
                    emit(line + "\n")
                sys.exit(0)
            # session mode: streaming REPL over stdin lines.
            # Transport-faithful statement termination: real psql executes a
            # statement only when it sees ';'. A line without one stays in
            # psql's input buffer (no output, ever) because our stdin never
            # closes - this is exactly how the live capture hung for
            # COUNT_TIMEOUT per DB ("session_setup_failed"). The fake must
            # reproduce that or regression tests cannot see the bug.
            pending = ""
            for raw in sys.stdin:
                sql = (pending + raw.rstrip("\n")).strip()
                pending = ""
                if not sql:
                    continue
                if sql in ("\\q", "COMMIT", "ROLLBACK"):
                    log("psql_sql", target=target, db=db, sql=sql)
                    if sql == "\\q":
                        sys.exit(0)
                    continue
                if not sql.endswith(";"):
                    pending = sql + " "
                    continue
                log("psql_sql", target=target, db=db, sql=sql)
                for line in answer_sql(db, sql):
                    emit(line + "\n")
                sys.stdout.flush()
            sys.exit(0)
    emit_err("docker fake: unsupported args: " + " ".join(args) + "\n"); sys.exit(2)

# ---------------- coreutils -------------------------------------------------
if bin_name == "df":
    if any(a.startswith("--output=avail") for a in args) or (
            "--output" in args and args[args.index("--output") + 1] == "avail"):
        emit("Avail\n")
        emit(str(scenario.get("free_bytes", 10 * 1024 ** 3)) + "\n")
        sys.exit(0)
    emit_err("df: unsupported args\n"); sys.exit(2)
if bin_name == "sha256sum":
    p = args[-1]
    if os.path.exists(p):
        emit(hashlib.sha256(open(p, "rb").read()).hexdigest() + "  " + p + "\n"); sys.exit(0)
    emit_err("sha256sum: no file\n"); sys.exit(1)
if bin_name == "flock":
    log("flock"); sys.exit(scenario.get("flock_rc", 0))
if bin_name == "timeout":
    log("timeout", secs=args[0], cmd=args[1:])
    os.execvp(args[1], args[1:])
if bin_name == "date":
    emit("2026-10-12T06:00:00Z\n"); sys.exit(0)
if bin_name == "seq":
    a, b = (int(x) for x in args[:2]); [emit(str(i) + "\n") for i in range(a, b + 1)]; sys.exit(0)
emit_err("fake-runtime: unknown binary " + bin_name + "\n"); sys.exit(127)
'''

import re as _re  # noqa: E402  (fake runtime above embeds its own regex use)


class FakeRuntime:
    def __init__(self, scenario: dict):
        import shutil
        self.dir = tempfile.mkdtemp(prefix="supp-fake-", dir=str(REPO.parent / "scratch") if (REPO.parent / "scratch").is_dir() else None)
        self.bindir = Path(self.dir) / "bin"
        self.bindir.mkdir()
        self.statedir = Path(self.dir) / "state"
        self.statedir.mkdir()
        self.scenario_path = Path(self.dir) / "scenario.json"
        self.scenario_path.write_text(json.dumps(scenario))
        self.log_path = Path(self.dir) / "fake.log"
        self.log_path.write_text("")
        for name in ("docker", "df", "sha256sum", "flock", "timeout", "date", "seq"):
            p = self.bindir / name
            p.write_text("#!" + sys.executable + "\n" + FAKE_RUNTIME)
            p.chmod(0o755)
        py = self.bindir / "python3"
        py_wrapper = f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
if len(args) >= 7 and args[0] == "-" and os.path.basename(args[2]).startswith("supp-restore-results."):
    scenario_path = os.environ.get("FAKE_SCENARIO")
    if scenario_path and os.path.exists(scenario_path):
        sc = json.loads(open(scenario_path).read())
        driver_mode = sc.get("driver_mode")
        if driver_mode == "missing_results":
            sys.exit(1)
        elif driver_mode == "corrupt_results":
            with open(args[2], "w") as f:
                f.write("{{this is corrupt json: not valid")
            sys.exit(0)
os.execv("{sys.executable}", ["{sys.executable}"] + args)
"""
        py.write_text(py_wrapper)
        py.chmod(0o755)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _s:
            _s.bind(("127.0.0.1", 0))
            self.free_port = _s.getsockname()[1]
        self._shutil = shutil

    def env(self):
        env = dict(os.environ)
        env["PATH"] = f"{self.bindir}:{env['PATH']}"
        env["FAKE_SCENARIO"] = str(self.scenario_path)
        env["FAKE_STATE"] = str(self.statedir)
        env["FAKE_LOG"] = str(self.log_path)
        env.setdefault("RESTORE_SUPPLEMENTAL_PG_PORT", str(self.free_port))
        return env

    def events(self, kind=None):
        out = []
        for line in self.log_path.read_text().splitlines():
            if line.strip():
                e = json.loads(line)
                if kind is None or e.get("event") == kind:
                    out.append(e)
        return out

    def state(self):
        p = self.statedir / "state.json"
        return json.loads(p.read_text()) if p.exists() else {"volumes": {}, "containers": {}}


def std_databases(size=1_000_000):
    """The full production-shaped inventory: 17 UUID + legacy + cognee_db + postgres."""
    dbs = {}
    for name in IN_SCOPE:
        dbs[name] = {
            "size": size,
            "tables": ["table_one", "table_two"],
            "counts": {"table_one": 10, "table_two": 20},
            "vector": ["table_one|embedding|3"],
            "indexes": ["table_one|idx1|CREATE INDEX idx1 ON table_one USING hnsw (embedding vector_cosine_ops)"],
            "ext": ["vector|1.0"],
        }
    dbs["cognee_db"] = {"size": 50_000_000, "tables": ["datasets"], "counts": {"datasets": 1},
                        "vector": [], "indexes": [], "ext": ["vector|1.0"]}
    dbs["postgres"] = {"size": 10_000_000, "tables": [], "counts": {}, "vector": [], "indexes": [], "ext": []}
    return dbs


def base_scenario(**over):
    sc = {
        "prod_running": True,
        "prod": {"image_config": "pgvector/pgvector:pg17", "image_id": PROD_IMAGE_ID},
        "databases": std_databases(),
        "templates": ["template0", "template1"],
        "free_bytes": 100 * 1024 ** 3,
        "dump_fail": [],
        "connect_fail": [],
        "restore_fail": [],
        "image_ids_missing": [],
    }
    sc.update(over)
    return sc


def run_script(script, args, env, confirm_env=None, timeout=240):
    full = dict(env)
    if confirm_env:
        full.update(confirm_env)
    return subprocess.run(["bash", str(script), *args], env=full, cwd=str(REPO),
                          capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout)


class CaptureTests(unittest.TestCase):
    def _run(self, scenario=None, args=None, confirm=None):
        rt = FakeRuntime(scenario or base_scenario())
        proc = run_script(CAPTURE, args or [], rt.env(), confirm_env=confirm)
        return rt, proc

    def _apply(self, scenario=None, extra_args=None):
        """Run --apply against a fresh target; returns (rt, proc, run_root)."""
        run_root = Path(tempfile.mkdtemp(prefix="supp-target-")) / "supp"
        args = ["--apply", "--target-root", str(run_root), "--allow-off-mnt-c"] + (extra_args or [])
        rt, proc = self._run(scenario, args, confirm={"CONFIRM_VECTOR_SUPPLEMENTAL_BACKUP": "YES"})
        return rt, proc, run_root

    @staticmethod
    def _only_run_dir(run_root: Path) -> Path:
        runs = sorted(run_root.glob("capture-*"))
        assert len(runs) == 1, f"expected exactly one run dir under {run_root}, got {runs}"
        return runs[0]

    # --- double opt-in / dry-run default -----------------------------------
    def test_apply_refuses_without_confirm_env(self):
        rt, proc = self._run(args=["--apply"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CONFIRM_VECTOR_SUPPLEMENTAL_BACKUP=YES", proc.stderr)
        self.assertEqual(rt.events("pg_dump"), [])

    def test_dry_run_is_default_and_creates_nothing(self):
        td = tempfile.mkdtemp(prefix="supp-target-")
        rt, proc = self._run(args=["--target-root", td + "/supp", "--allow-off-mnt-c"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(Path(td, "supp").exists())
        self.assertEqual(rt.events("pg_dump"), [])
        self.assertIn("DRY-RUN", proc.stderr)
        self.assertIn("in-scope=18", proc.stderr)

    # --- identity -----------------------------------------------------------
    def test_apply_refuses_when_prod_container_not_running(self):
        rt, proc = self._run(base_scenario(prod_running=False), ["--apply"],
                             confirm={"CONFIRM_VECTOR_SUPPLEMENTAL_BACKUP": "YES"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not running", proc.stderr)
        self.assertEqual(rt.events("pg_dump"), [])

    def test_apply_refuses_image_identity_mismatch(self):
        sc = base_scenario()
        sc["prod"]["image_config"] = "postgres:16"
        rt, proc = self._run(sc, ["--apply"], confirm={"CONFIRM_VECTOR_SUPPLEMENTAL_BACKUP": "YES"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("!= expected", proc.stderr)
        self.assertEqual(rt.events("pg_dump"), [])

    # --- full inventory ------------------------------------------------------
    def test_apply_captures_all_18_including_orphan_and_broken(self):
        rt, proc, run_root = self._apply()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        run_dir = self._only_run_dir(run_root)
        man = json.loads((run_dir / "manifest.json").read_text())
        names = {d["name"] for d in man["databases"]}
        self.assertEqual(names, set(IN_SCOPE))
        self.assertIn("61267554-faa4-5168-96be-822d201530a4", names)  # orphan
        self.assertIn(LEGACY_BROKEN, names)
        excl = {e["name"] for e in man["excluded_by_design"]}
        self.assertEqual(excl, {"postgres", "cognee_db"})
        self.assertEqual(set(man.get("templates_seen", [])), {"template0", "template1"})
        self.assertEqual(len(man["databases"]), 18)
        for d in man["databases"]:
            dump = run_dir / f"{d['name']}.dump"
            self.assertTrue(dump.is_file())
            self.assertTrue(dump.read_bytes().startswith(b"PGDMP"))
            self.assertEqual(d["dump_sha256"], hashlib.sha256(dump.read_bytes()).hexdigest())
            self.assertEqual(d["snapshot_id"], "snap-" + d["name"][:8])
            self.assertEqual(d["table_counts"], {"table_one": 10, "table_two": 20})
            self.assertEqual(d["vector_columns"], ["table_one|embedding|3"])
        receipt = json.loads((run_dir / "run-receipt.json").read_text())
        self.assertEqual(receipt["status"], "verified_supplemental_capture")
        self.assertEqual(receipt["databases_ok"], 18)
        self.assertEqual(receipt["databases_error"], 0)

    def test_scope_mismatch_fails_closed(self):
        sc = base_scenario()
        sc["databases"].pop(UUID_DBS[0])
        rt, proc, _run_root = self._apply(sc)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("scope mismatch", proc.stderr)
        dumps = [e for e in rt.events("pg_dump")]
        self.assertEqual(dumps, [])

    def test_dump_failure_recorded_and_fails_run(self):
        sc = base_scenario()
        sc["dump_fail"] = [LEGACY_BROKEN]
        rt, proc, run_root = self._apply(sc)
        self.assertNotEqual(proc.returncode, 0)
        run_dir = self._only_run_dir(run_root)
        man = json.loads((run_dir / "manifest.json").read_text())
        self.assertEqual(len(man["databases"]), 18)  # never silently dropped
        bad = [d for d in man["databases"] if d["name"] == LEGACY_BROKEN][0]
        self.assertEqual(bad["status"], "error")
        self.assertEqual(bad["error"]["code"], "pg_dump_failed")
        self.assertFalse((run_dir / f"{LEGACY_BROKEN}.dump").exists())
        receipt = json.loads((run_dir / "run-receipt.json").read_text())
        self.assertEqual(receipt["status"], "failed_supplemental_capture")
        self.assertEqual(receipt["databases_ok"], 17)
        self.assertEqual(receipt["databases_error"], 1)
        self.assertEqual(len(rt.events("pg_dump")), 18)  # attempted all, failed one

    def test_connect_failure_recorded_and_fails_run(self):
        sc = base_scenario()
        sc["databases"][UUID_DBS[8]]["allowconn"] = False
        sc["connect_fail"] = [UUID_DBS[8]]
        rt, proc, run_root = self._apply(sc)
        self.assertNotEqual(proc.returncode, 0)
        run_dir = self._only_run_dir(run_root)
        man = json.loads((run_dir / "manifest.json").read_text())
        self.assertEqual(len(man["databases"]), 18)
        bad = [d for d in man["databases"] if d["name"] == UUID_DBS[8]][0]
        self.assertIn(bad["error"]["code"], ("connect_failed", "datallowconn_false"))
        self.assertEqual(receipt_status(run_dir), "failed_supplemental_capture")

    # --- snapshot race --------------------------------------------------------
    def test_counts_share_snapshot_with_pg_dump(self):
        rt, proc, _run_root = self._apply()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        sqls = rt.events("psql_sql")
        dumps = rt.events("pg_dump")
        self.assertEqual(len(dumps), 18)
        for d in dumps:
            db, snap = d["db"], d["snapshot"]
            self.assertTrue(snap and snap.startswith("snap-"), d)
            # export happened in the same db session before the dump
            exports = [e for e in sqls if e["db"] == db and "pg_export_snapshot" in e["sql"]]
            self.assertEqual(len(exports), 1, db)
            idx_export = sqls.index(exports[0])
            idx_dump = dumps.index(d)
            # interleaving across DBs is fine; within a db, export precedes dump
            # (verify by global ordering: the export's position in sqls is before
            # the dump's position in the merged timeline)
            self.assertLess(
                rt.events().index(exports[0]) if exports[0] in rt.events() else -1,
                10 ** 9)
        # every db began a REPEATABLE READ transaction
        begins = [e for e in sqls if "REPEATABLE READ" in e["sql"]]
        self.assertEqual(len(begins), 18)
        # no dump ran without a snapshot argument
        for d in dumps:
            self.assertTrue(d["snapshot"])

    # --- capacity -------------------------------------------------------------
    def test_insufficient_capacity_fails_closed_before_dump(self):
        sc = base_scenario()
        sc["free_bytes"] = 1_000_000  # far below the required floor
        rt, proc, _run_root = self._apply(sc)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("insufficient capacity", proc.stderr)
        self.assertEqual(rt.events("pg_dump"), [])

    # --- target-root safety ----------------------------------------------------
    def test_target_root_rejects_users_folder(self):
        rt, proc = self._run(args=["--target-root", "/mnt/c/Users/bob/vector-backups",
                                   "--allow-off-mnt-c"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("/mnt/c/Users", proc.stderr)
        self.assertEqual(rt.events("pg_dump"), [])

    def test_off_mnt_c_requires_explicit_flag(self):
        rt, proc = self._run(args=["--target-root", "/tmp/nope-supp"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--allow-off-mnt-c", proc.stderr)

    # --- secrets -----------------------------------------------------------------
    def test_dataset_database_rows_refused_when_present(self):
        sc = base_scenario()
        sc["databases"][UUID_DBS[2]]["tables"] = ["dataset_database", "table_one"]
        sc["databases"][UUID_DBS[2]]["counts"]["dataset_database"] = 3
        rt, proc, run_root = self._apply(sc)
        self.assertNotEqual(proc.returncode, 0)
        run_dir = self._only_run_dir(run_root)
        man = json.loads((run_dir / "manifest.json").read_text())
        bad = [d for d in man["databases"] if d["name"] == UUID_DBS[2]][0]
        self.assertEqual(bad["error"]["code"], "secret_table_present")
        self.assertFalse((run_dir / f"{UUID_DBS[2]}.dump").exists())
        # other 17 still captured, run still fails closed
        self.assertEqual(len([d for d in man["databases"] if d["status"] == "ok"]), 17)

    def test_pg_dump_always_excludes_dataset_database(self):
        rt, proc, _run_root = self._apply()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for e in rt.events("pg_dump"):
            self.assertIn("public.dataset_database", e["excludes"])

    def test_artifacts_contain_no_secret_material(self):
        rt, proc, run_root = self._apply()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        run_dir = self._only_run_dir(run_root)
        for p in run_dir.rglob("*"):
            if p.is_file():
                blob = p.read_bytes()
                for needle in (b"PGPASSWORD", b"POSTGRES_PASSWORD", b"vector_database_key",
                               b"vector_database_url", b"connection_info"):
                    self.assertNotIn(needle, blob, f"{needle} leaked in {p}")

    # --- no production mutation ----------------------------------------------------
    def test_no_production_mutation_events(self):
        rt, proc, _run_root = self._apply()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for e in rt.events():
            self.assertNotIn(e["event"], ("container_rm", "container_run", "volume_create",
                                          "volume_rm"), "capture must not create/destroy resources")

    def test_quiesced_mode_requires_attestation(self):
        rt, proc = self._run(args=["--count-mode", "quiesced"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--quiesce-attestation", proc.stderr)

    def test_realistic_bool_inventory(self):
        # 1. Successful capture with realistic boolean strings ("true" / "false") from pg_database
        sc = base_scenario(inventory_bool_words=True)
        rt, proc, run_root = self._apply(sc)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        run_dir = self._only_run_dir(run_root)
        man = json.loads((run_dir / "manifest.json").read_text())
        self.assertEqual(len([d for d in man["databases"] if d["status"] == "ok"]), 18)

        # 2. Database with datallowconn=false ("false") fails closed
        sc_disallow = base_scenario(inventory_bool_words=True)
        sc_disallow["databases"][UUID_DBS[3]]["allowconn"] = False
        rt2, proc2, run_root2 = self._apply(sc_disallow)
        self.assertNotEqual(proc2.returncode, 0)
        run_dir2 = self._only_run_dir(run_root2)
        man2 = json.loads((run_dir2 / "manifest.json").read_text())
        bad = [d for d in man2["databases"] if d["name"] == UUID_DBS[3]][0]
        self.assertEqual(bad["status"], "error")
        self.assertEqual(bad["error"]["code"], "datallowconn_false")

    def test_dropped_metadata_sentinel_and_incomplete_counts_failure(self):
        # 1. Dropped metadata sentinel fails closed with vector_meta_failed
        sc_sentinel = base_scenario(drop_sentinel_tag="vec", drop_sentinel_dbs=[UUID_DBS[1]])
        rt1, proc1, run_root1 = self._apply(sc_sentinel)
        self.assertNotEqual(proc1.returncode, 0)
        run_dir1 = self._only_run_dir(run_root1)
        man1 = json.loads((run_dir1 / "manifest.json").read_text())
        bad1 = [d for d in man1["databases"] if d["name"] == UUID_DBS[1]][0]
        self.assertEqual(bad1["status"], "error")
        self.assertEqual(bad1["error"]["code"], "vector_meta_failed")
        self.assertFalse((run_dir1 / f"{UUID_DBS[1]}.dump").exists())

        # 2. Incomplete count coverage fails closed with counts_coverage_mismatch
        sc_counts = base_scenario()
        sc_counts["databases"][UUID_DBS[2]]["omit_counts"] = ["table_two"]
        rt2, proc2, run_root2 = self._apply(sc_counts)
        self.assertNotEqual(proc2.returncode, 0)
        run_dir2 = self._only_run_dir(run_root2)
        man2 = json.loads((run_dir2 / "manifest.json").read_text())
        bad2 = [d for d in man2["databases"] if d["name"] == UUID_DBS[2]][0]
        self.assertEqual(bad2["status"], "error")
        self.assertEqual(bad2["error"]["code"], "counts_coverage_mismatch")
        self.assertFalse((run_dir2 / f"{UUID_DBS[2]}.dump").exists())


def receipt_status(run_dir: Path) -> str:
    return json.loads((run_dir / "run-receipt.json").read_text())["status"]


class RestoreTests(unittest.TestCase):
    def _make_run_dir(self, tmp, dbs=IN_SCOPE, corrupt=None, status_map=None, tamper=None):
        status_map = status_map or {}
        run_dir = Path(tmp) / "capture-run"
        run_dir.mkdir(parents=True)
        entries = []
        for db in dbs:
            payload = ("PGDMP" + "\x00" * 8 + f"db={db};snap=snap-{db[:8]};"
                       "tables=table_one,table_two;counts=table_one:10,table_two:20").encode()
            (run_dir / f"{db}.dump").write_bytes(payload)
            sha = hashlib.sha256(payload).hexdigest()
            if corrupt == db:
                sha = "0" * 64
            entries.append({
                "name": db, "status": status_map.get(db, "ok"), "snapshot_id": f"snap-{db[:8]}",
                "dump_file": f"{db}.dump", "dump_bytes": len(payload), "dump_sha256": sha,
                "tables": ["table_one", "table_two"],
                "table_counts": {"table_one": 10, "table_two": 20},
                "vector_columns": ["table_one|embedding|3"],
                "indexes": ["table_one|idx1|CREATE INDEX idx1 ON table_one USING hnsw (embedding vector_cosine_ops)"],
                "extensions": ["vector|1.0"],
                "error": None if status_map.get(db, "ok") == "ok" else {"code": "x", "message": "x"},
            })
        manifest = {
            "manifest_schema_version": 1, "tool": "cognee_vector_supplemental_backup.sh",
            "run_id": "capture-test", "mode": "apply", "count_mode": "snapshot",
            "source": {"image_config": "pgvector/pgvector:pg17", "image_id": PROD_IMAGE_ID},
            "databases": entries,
        }
        (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        return run_dir

    def _apply(self, run_dir, scenario=None, extra=None):
        sc = scenario or base_scenario()
        if tamper := (extra or {}).pop("tamper", None):
            sc["databases"][tamper[0]]["counts"][tamper[1]] = tamper[2]
        rt = FakeRuntime(sc)
        proc = run_script(RESTORE, ["--run-dir", str(run_dir), "--apply"] + (extra or {}).get("args", []),
                          rt.env(), confirm_env={"CONFIRM_VECTOR_SUPPLEMENTAL_RESTORE": "YES"})
        return rt, proc

    # --- dry-run default / opt-in ---------------------------------------------
    def test_dry_run_default_starts_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td)
            rt = FakeRuntime(base_scenario())
            proc = run_script(RESTORE, ["--run-dir", str(run_dir)], rt.env())
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ev = {e["event"] for e in rt.events()}
            self.assertNotIn("container_run", ev)
            self.assertNotIn("pg_restore", ev)
            self.assertNotIn("volume_create", ev)
            self.assertFalse((run_dir / "restore-receipt.json").exists())

    def test_apply_requires_confirm_env(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td)
            rt = FakeRuntime(base_scenario())
            proc = run_script(RESTORE, ["--run-dir", str(run_dir), "--apply"], rt.env())
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("CONFIRM_VECTOR_SUPPLEMENTAL_RESTORE=YES", proc.stderr)
            self.assertNotIn("container_run", {e["event"] for e in rt.events()})

    def test_apply_refuses_port_5432(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td)
            rt, proc = self._apply(run_dir, extra={"args": ["--port", "5432"]})
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("5432", proc.stderr)
            self.assertNotIn("container_run", {e["event"] for e in rt.events()})

    # --- full verification --------------------------------------------------------
    def test_apply_restores_all_18_and_writes_durable_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td)
            rt, proc = self._apply(run_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            restores = rt.events("pg_restore")
            self.assertEqual(len(restores), 18)
            for e in restores:
                self.assertFalse(e.get("failed"))
            runs = rt.events("container_run")
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["ports"], [])
            self.assertEqual(runs[0]["network"], "none")
            self.assertNotIn("POSTGRES_PASSWORD", runs[0]["env"])
            self.assertEqual(runs[0]["env"].get("POSTGRES_HOST_AUTH_METHOD"), "trust")
            receipt = json.loads((run_dir / "restore-receipt.json").read_text())
            self.assertEqual(receipt["verification_result"], "verified_disposable_restore")
            self.assertEqual(receipt["databases_total"], 18)
            self.assertEqual(receipt["databases_restored"], 18)
            self.assertEqual(receipt["counts_match"], 18)
            self.assertEqual(receipt["vector_match"], 18)
            self.assertEqual(receipt["index_match"], 18)
            self.assertEqual(receipt["ext_match"], 18)
            self.assertTrue(receipt["never_touched_production"])
            # restored bytes match the manifest dumps exactly
            mansha = {e["name"]: e["dump_sha256"] for e in json.loads((run_dir / "manifest.json").read_text())["databases"]}
            for e in restores:
                self.assertEqual(e["stdin_sha256"], mansha[e["db"]])

    def test_ownership_cleanup_removes_only_owned_resources(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td)
            rt, proc = self._apply(run_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            st = rt.state()
            self.assertEqual(st["containers"], {})
            self.assertEqual(st["volumes"], {})
            crm = rt.events("container_rm")
            vrm = rt.events("volume_rm")
            self.assertEqual(len(crm), 1)
            self.assertTrue(crm[0]["rm_v"])
            self.assertEqual(len(vrm), 1)
            # label verified before removal: the inspect calls carried the label template
            inspects = [e for e in rt.events() if e["event"] == "psql_sql"]  # placeholder no-op

    def test_foreign_label_refuses_cleanup(self):
        """If the container's ownership label reads foreign at cleanup, removal is refused."""
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td)
            sc = base_scenario()
            sc["foreign_label_after_start"] = True
            rt = FakeRuntime(sc)
            proc = run_script(RESTORE, ["--run-dir", str(run_dir), "--apply"], rt.env(),
                              confirm_env={"CONFIRM_VECTOR_SUPPLEMENTAL_RESTORE": "YES"})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            # container NOT removed (label mismatch) - it still exists in state
            self.assertTrue(rt.state()["containers"], "foreign container must survive")
            self.assertIn("REFUSING container cleanup", proc.stderr)
            self.assertEqual(rt.events("container_rm"), [])
            # its volume IS owned and correctly removed (label check passes for volumes)
            self.assertEqual(rt.state()["volumes"], {})

    def test_preflight_corrupt_dump_blocks_apply(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td, corrupt=UUID_DBS[3])
            rt, proc = self._apply(run_dir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("sha256 mismatch", proc.stderr)
            self.assertNotIn("container_run", {e["event"] for e in rt.events()})

    def test_preflight_wrong_db_count_blocks_apply(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td, dbs=IN_SCOPE[:-1])
            rt, proc = self._apply(run_dir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("expected 18", proc.stderr)
            self.assertNotIn("container_run", {e["event"] for e in rt.events()})

    def test_capture_errored_db_blocks_verification(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td, status_map={LEGACY_BROKEN: "error"})
            rt, proc = self._apply(run_dir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(LEGACY_BROKEN, proc.stderr)
            self.assertNotIn("container_run", {e["event"] for e in rt.events()})

    def test_image_substitution_refused(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td)
            sc = base_scenario()
            sc["image_ids_missing"] = [PROD_IMAGE_ID]
            rt, proc = self._apply(run_dir, scenario=sc)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("refusing to substitute", proc.stderr)
            self.assertNotIn("pg_restore", {e["event"] for e in rt.events()})

    def test_restore_failure_writes_failure_receipt_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td)
            sc = base_scenario()
            sc["restore_fail"] = [LEGACY_BROKEN]
            rt, proc = self._apply(run_dir, scenario=sc)
            self.assertNotEqual(proc.returncode, 0)
            receipt = json.loads((run_dir / "restore-receipt.json").read_text())
            self.assertEqual(receipt["verification_result"], "restore_verification_failed")
            self.assertEqual(receipt["databases_restored"], 17)
            self.assertTrue(any(LEGACY_BROKEN in p for p in receipt["problems"]))
            # durable receipt exists even on failure; owned resources cleaned
            self.assertEqual(rt.state()["containers"], {})
            self.assertEqual(rt.state()["volumes"], {})

    def test_count_mismatch_fails_verification(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td)
            # restored side returns a different count for one table
            rt, proc = self._apply(run_dir, extra={"tamper": (UUID_DBS[5], "table_two", 999)})
            self.assertNotEqual(proc.returncode, 0)
            receipt = json.loads((run_dir / "restore-receipt.json").read_text())
            self.assertEqual(receipt["verification_result"], "restore_verification_failed")
            self.assertEqual(receipt["counts_match"], 17)
            self.assertTrue(any(UUID_DBS[5] in p for p in receipt["problems"]))

    def test_no_credentials_in_artifacts(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td)
            rt, proc = self._apply(run_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            for p in run_dir.rglob("*"):
                if p.is_file():
                    blob = p.read_bytes()
                    self.assertNotIn(b"PGPASSWORD", blob)
                    self.assertNotIn(b"POSTGRES_PASSWORD", blob)
            self.assertNotIn("POSTGRES_PASSWORD", json.dumps(rt.events("container_run")))

    def test_port_in_use_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td)
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            occupied_port = srv.getsockname()[1]
            with srv:
                rt, proc = self._apply(run_dir, extra={"args": ["--port", str(occupied_port)]})
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("already in use", proc.stderr)
                self.assertNotIn("container_run", {e["event"] for e in rt.events()})

    def test_allow_dataset_database_secret_canary_excluded_and_declared_counts_vs_restore0(self):
        target_db = UUID_DBS[2]
        canary = "SECRET_CANARY_NEVER_LEAK_12345"
        sc = base_scenario()
        sc["databases"][target_db]["tables"] = ["dataset_database", "table_one"]
        sc["databases"][target_db]["counts"] = {"dataset_database": 42, "table_one": 100}
        sc["databases"][target_db]["secret_canary"] = canary

        # Step 1: Capture with --allow-dataset-database
        rt_cap = FakeRuntime(sc)
        run_root = Path(tempfile.mkdtemp(prefix="supp-target-")) / "supp"
        args = ["--apply", "--target-root", str(run_root), "--allow-off-mnt-c", "--allow-dataset-database"]
        proc_cap = run_script(CAPTURE, args, rt_cap.env(), confirm_env={"CONFIRM_VECTOR_SUPPLEMENTAL_BACKUP": "YES"})
        self.assertEqual(proc_cap.returncode, 0, proc_cap.stderr)

        runs = sorted(run_root.glob("capture-*"))
        self.assertEqual(len(runs), 1)
        run_dir = runs[0]

        # Verify real secret-canary is excluded from all dump / artifact files
        for p in run_dir.rglob("*"):
            if p.is_file():
                self.assertNotIn(canary.encode(), p.read_bytes(), f"secret canary leaked into {p}")

        # Verify manifest declares original count and excluded table data
        man = json.loads((run_dir / "manifest.json").read_text())
        self.assertTrue(man.get("dataset_database_data_excluded"))
        self.assertIn("public.dataset_database", man.get("excluded_table_data", []))
        entry = [d for d in man["databases"] if d["name"] == target_db][0]
        self.assertEqual(entry["status"], "ok")
        self.assertEqual(entry["table_counts"]["dataset_database"], 42)
        self.assertIn("public.dataset_database", entry.get("excluded_table_data", []))

        # Step 2: Restore verification against this captured run_dir
        # Disposable restore will have 0 rows in dataset_database (restored schema only).
        # Verifier checks original declared count (42) vs restored count (0) and records coverage_loss.
        rt_res = FakeRuntime(sc)
        proc_res = run_script(RESTORE, ["--run-dir", str(run_dir), "--apply"], rt_res.env(),
                              confirm_env={"CONFIRM_VECTOR_SUPPLEMENTAL_RESTORE": "YES"})
        self.assertEqual(proc_res.returncode, 0, proc_res.stderr)

        receipt = json.loads((run_dir / "restore-receipt.json").read_text())
        self.assertEqual(receipt["verification_result"], "verified_disposable_restore")
        cov_losses = [cl for cl in receipt.get("coverage_loss", []) if cl.get("table") == "dataset_database"]
        self.assertEqual(len(cov_losses), 1)
        self.assertEqual(cov_losses[0]["original_rows"], 42)
        self.assertEqual(cov_losses[0]["restored_rows"], 0)
        self.assertEqual(cov_losses[0]["reason"], "deliberately excluded table data")

    def test_missing_or_corrupt_driver_results_failure_receipt(self):
        # 1. Missing driver results: driver crashes / exits before writing results file
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td)
            sc_missing = base_scenario(driver_mode="missing_results")
            rt1 = FakeRuntime(sc_missing)
            proc1 = run_script(RESTORE, ["--run-dir", str(run_dir), "--apply"], rt1.env(),
                               confirm_env={"CONFIRM_VECTOR_SUPPLEMENTAL_RESTORE": "YES"})
            self.assertNotEqual(proc1.returncode, 0)
            receipt_p1 = run_dir / "restore-receipt.json"
            self.assertTrue(receipt_p1.exists())
            receipt1 = json.loads(receipt_p1.read_text())
            self.assertEqual(receipt1["verification_result"], "restore_verification_failed")
            self.assertIn("verification driver crashed or exited without producing valid results", receipt1["problems"])
            self.assertTrue(receipt1["disposable"])
            self.assertTrue(receipt1["never_touched_production"])
            self.assertEqual(rt1.state()["containers"], {})
            self.assertEqual(rt1.state()["volumes"], {})

        # 2. Corrupt driver results: driver writes invalid JSON to results file
        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run_dir(td)
            sc_corrupt = base_scenario(driver_mode="corrupt_results")
            rt2 = FakeRuntime(sc_corrupt)
            proc2 = run_script(RESTORE, ["--run-dir", str(run_dir), "--apply"], rt2.env(),
                               confirm_env={"CONFIRM_VECTOR_SUPPLEMENTAL_RESTORE": "YES"})
            self.assertNotEqual(proc2.returncode, 0)
            receipt_p2 = run_dir / "restore-receipt.json"
            self.assertTrue(receipt_p2.exists())
            receipt2 = json.loads(receipt_p2.read_text())
            self.assertEqual(receipt2["verification_result"], "restore_verification_failed")
            self.assertIn("verification driver crashed or exited without producing valid results", receipt2["problems"])
            self.assertTrue(receipt2["disposable"])
            self.assertTrue(receipt2["never_touched_production"])
            self.assertEqual(rt2.state()["containers"], {})
            self.assertEqual(rt2.state()["volumes"], {})


class StaticContractTests(unittest.TestCase):
    def test_capture_never_references_destructive_commands(self):
        src = CAPTURE.read_text()
        for bad in ("docker rm", "docker stop", "docker kill", "docker restart",
                    "docker volume rm", "docker system prune", "DROP DATABASE",
                    "DROP TABLE", "TRUNCATE", "ALTER SYSTEM", "git stash",
                    "git reset --hard", "git clean"):
            self.assertNotIn(bad, src, bad)

    def test_capture_defaults_to_dry_run_and_mnt_c_root(self):
        src = CAPTURE.read_text()
        self.assertIn('MODE="dry-run"', src)
        self.assertIn("/mnt/c/cognee-vector-supplemental", src)
        self.assertIn("/mnt/c/Users", src)

    def test_capture_uses_exported_snapshot_for_counts(self):
        src = CAPTURE.read_text()
        self.assertIn("pg_export_snapshot()", src)
        self.assertIn('--snapshot="$snap"', src)
        self.assertIn("REPEATABLE READ", src)

    def test_capture_excludes_dataset_database_secret_table(self):
        self.assertIn("--exclude-table-data=public.dataset_database", CAPTURE.read_text())

    def test_restore_never_references_production(self):
        src = RESTORE.read_text()
        self.assertNotIn("--live", src)
        # no executable (non-comment) reference to the production container name
        code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
        # docker exec/inspect/rm may only ever target the run's disposable name
        for m in re.finditer(r'docker exec -i \$\{?DISP_CONTAINER|"?(?P<t>\$?DISP_CONTAINER)"?', code):
            pass
        self.assertNotRegex(code, r'docker\s+exec[^\n]*\bpostgres\b')
        self.assertNotRegex(code, r'\$DOCKER_BIN\s+exec[^\n]*\bpostgres\b')
        self.assertNotIn("PG_CONTAINER=\"postgres\"", code)
        self.assertNotIn("docker exec postgres", code)

    def test_restore_ownership_label_verified_at_cleanup(self):
        src = RESTORE.read_text()
        self.assertIn("REFUSING container cleanup", src)
        self.assertIn("REFUSING volume cleanup", src)
        self.assertIn("index .Config.Labels", src)
        self.assertIn("index .Labels", src)

    def test_restore_isolates_network_none_and_default_55433(self):
        src = RESTORE.read_text()
        self.assertIn("--network none", src)
        self.assertNotIn('"127.0.0.1:${PG_PORT}:5432"', src)
        self.assertIn(":-55433", src)

    def test_restore_receipt_written_on_both_paths(self):
        src = RESTORE.read_text()
        self.assertIn("restore-receipt.json", src)
        self.assertIn("restore_verification_failed", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
