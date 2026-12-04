#!/usr/bin/env python3
"""cleanup_coverage_test.py: does Elasticsearch's own cleanup remove every leak?

Run it against a repository the churn rig has already filled with leaks (the
rig's `default` S3 client against the pinned MinIO, whose batch delete fails).
It answers one question with measurements rather than documentation: once
Elasticsearch can delete again (an S3 client with `legacy_content_md5: true`,
Elasticsearch 9.5.6 or later), which of the leak types the audit identifies do
`POST _snapshot/<repo>/_cleanup` and an ordinary snapshot delete remove?

Phases, each bracketed by a full read-only audit so every claim has a before
and an after file in --out:

  0. freeze      stop SLM and ILM, wait until no snapshot is in progress, so
                 nothing but the operation under test changes the repository
  1. control     _cleanup with the repository still on the faulty client
  2. switch      re-register the same bucket and base path on the working client
  3. cleanup     _cleanup again, now able to delete
  4. delete      delete the oldest snapshot by hand
  5. ledger      every index still present holds exactly the documents the
                 load generator's ledger says landed in it
  6. drain       start SLM and ILM again and wait --drain; everything that
                 aged out must now be gone, so the final audit must report no
                 leaked keys at all

Each phase's coverage table (cleanup_coverage.py) is written to --out and
printed. Exit 0 means every phase ran and nothing live was lost; 1 means a
live key disappeared or a ledger count is wrong; 2 means a phase could not run.

It deletes only through Elasticsearch's own APIs and never touches the store
directly. Point it at a lab cluster and a lab bucket, never production.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import ssl
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from typing import Dict, List, Optional

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import cleanup_coverage  # noqa: E402
from generation_chain.redirects import refusing_urlopen  # noqa: E402

LEAKED = cleanup_coverage.LEAKED


class Refused(Exception):
    """A phase could not run; the message says why."""


class Es:
    def __init__(self, url: str, user: str, password: str,
                 ca_cert: Optional[str]):
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise Refused("--elasticsearch must be http or https")
        self.url = url.rstrip("/")
        self.auth = "Basic " + base64.b64encode(
            f"{user}:{password}".encode()).decode()
        self.context = ssl.create_default_context(cafile=ca_cert)

    def call(self, method: str, path: str, body: Optional[dict] = None,
             timeout: int = 600) -> dict:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data,
                                     method=method)
        req.add_header("Authorization", self.auth)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with refusing_urlopen(req, timeout=timeout,  # nosec B310
                              context=self.context) as r:
            raw = r.read()
        return json.loads(raw) if raw else {}


def log(message: str) -> None:
    print(time.strftime("%H:%M:%S ") + message, flush=True)


def write_json(path: str, value) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(value, f, indent=2, sort_keys=True)


# ---------------------------------------------------------------------------
# audit


def audit(args, label: str) -> Dict[str, str]:
    """Run the read-only audit and return its classification."""
    classification = os.path.join(args.out, f"classification-{label}.tsv")
    manifest = os.path.join(args.out, f"manifest-{label}.tsv")
    report = os.path.join(args.out, f"audit-{label}.txt")
    cmd = [sys.executable, "-m", "generation_chain", "--transport", "s3",
           "--endpoint", args.endpoint, "--region", args.region,
           "--bucket", args.bucket, "--prefix", args.prefix,
           "--credentials", args.credentials,
           "--manifest", manifest, "--classification", classification]
    # Bucket only. The audit's Elasticsearch corroboration needs a
    # read-only credential in creds.json; this test reads the repository's
    # own index-N, which is what _cleanup itself trusts, so creds.json only
    # needs its "s3" section.
    with open(report, "w", encoding="utf-8") as out:
        rc = subprocess.run(cmd, cwd=ROOT, stdout=out,  # nosec B603
                            stderr=subprocess.STDOUT).returncode
    if not os.path.exists(classification):
        raise Refused(f"audit {label} exited {rc} and wrote no "
                      f"classification; see {report}")
    with open(classification, encoding="utf-8") as f:
        return cleanup_coverage.read_classification(f)


def compare(args, label: str, before: Dict[str, str],
            after: Dict[str, str]) -> List[str]:
    cells, live_lost = cleanup_coverage.coverage(before, set(after))
    path = os.path.join(args.out, f"coverage-{label}.tsv")
    with open(path, "w", encoding="utf-8") as f:
        cleanup_coverage.write_report(cells, live_lost, f)
    with open(path, encoding="utf-8") as f:
        log(f"coverage for {label}:\n" + f.read())
    return live_lost


# ---------------------------------------------------------------------------
# cluster steps


def freeze(es: Es, args) -> None:
    es.call("POST", "/_slm/stop")
    es.call("POST", "/_ilm/stop")
    deadline = time.monotonic() + args.wait
    while time.monotonic() < deadline:
        snaps = es.call("GET", f"/_snapshot/{args.repository}/_current")
        slm = es.call("GET", "/_slm/status").get("operation_mode")
        ilm = es.call("GET", "/_ilm/status").get("operation_mode")
        if not snaps.get("snapshots") and slm == ilm == "STOPPED":
            log("SLM and ILM stopped, no snapshot in progress")
            return
        time.sleep(5)
    raise Refused("SLM/ILM did not stop or a snapshot stayed in progress")


def thaw(es: Es) -> None:
    es.call("POST", "/_ilm/start")
    es.call("POST", "/_slm/start")
    log("SLM and ILM started again")


def cleanup(es: Es, args, label: str) -> dict:
    result = es.call("POST", f"/_snapshot/{args.repository}/_cleanup")
    write_json(os.path.join(args.out, f"cleanup-{label}.json"), result)
    log(f"_cleanup ({label}): {json.dumps(result)}")
    return result


def switch_client(es: Es, args) -> None:
    current = es.call("GET", f"/_snapshot/{args.repository}")[args.repository]
    settings = dict(current["settings"])
    write_json(os.path.join(args.out, "repository-before.json"), current)
    if settings.get("client") == args.working_client:
        log(f"repository already on client {args.working_client}")
        return
    settings["client"] = args.working_client
    # Verification writes and batch-deletes test blobs. On the working
    # client that must now succeed, so it is left on: a failure here means
    # legacy_content_md5 did not take effect and the rest would be moot.
    es.call("PUT", f"/_snapshot/{args.repository}",
            {"type": current["type"], "settings": settings})
    log(f"repository {args.repository} now on client "
        f"{args.working_client}, verification passed")


def delete_oldest(es: Es, args) -> Optional[str]:
    snaps = es.call("GET", f"/_snapshot/{args.repository}/_all"
                    "?sort=start_time&order=asc").get("snapshots", [])
    done = [s for s in snaps if s.get("state") in ("SUCCESS", "PARTIAL")]
    mounted = mounted_snapshots(es)
    for snap in done:
        if snap["snapshot"] not in mounted:
            es.call("DELETE",
                    f"/_snapshot/{args.repository}/{snap['snapshot']}")
            log(f"deleted snapshot {snap['snapshot']}")
            return snap["snapshot"]
    return None


def mounted_snapshots(es: Es) -> set:
    names = set()
    settings = es.call("GET", "/_all/_settings/index.store.snapshot.*"
                       "?expand_wildcards=all")
    for body in settings.values():
        snap = (body.get("settings", {}).get("index", {}).get("store", {})
                .get("snapshot", {}).get("snapshot_name"))
        if snap:
            names.add(snap)
    return names


# ---------------------------------------------------------------------------
# ledger


def read_ledger(path: str) -> Dict[str, int]:
    totals: Dict[str, int] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                for index, n in json.loads(line)["accepted_by_index"].items():
                    totals[index] = totals.get(index, 0) + n
    return totals


def canonical(name: str) -> str:
    for prefix in ("partial-", "restored-"):
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def check_ledger(es: Es, args) -> List[str]:
    expected = read_ledger(args.ledger)
    present = es.call("GET", f"/_cat/indices/*{args.data_stream}*"
                      "?format=json&h=index&expand_wildcards=all")
    problems = []
    rows = []
    for row in present:
        name = row["index"]
        count = es.call("GET", f"/{name}/_count")["count"]
        want = expected.get(canonical(name))
        rows.append({"index": name, "count": count, "ledger": want})
        if want is not None and count != want:
            problems.append(f"{name}: {count} documents, ledger says {want}")
    gone = sorted(set(expected) - {canonical(r["index"]) for r in rows})
    write_json(os.path.join(args.out, "ledger-check.json"),
               {"present": rows, "deleted_by_ilm": gone,
                "ledger_total": sum(expected.values()),
                "problems": problems})
    log(f"ledger: {sum(expected.values())} documents across "
        f"{len(expected)} backing indices; {len(rows)} present, "
        f"{len(gone)} deleted by ILM, {len(problems)} count mismatches")
    return problems


# ---------------------------------------------------------------------------


def run(args) -> int:
    os.makedirs(args.out, exist_ok=True)
    with open(args.password_file, encoding="utf-8") as f:
        es = Es(args.elasticsearch, args.user, f.read().strip(), args.ca_cert)
    version = es.call("GET", "/")["version"]["number"]
    log(f"Elasticsearch {version}, repository {args.repository}")
    failures: List[str] = []

    freeze(es, args)
    a0 = audit(args, "0-before-control")
    cleanup(es, args, "control")
    a1 = audit(args, "1-after-control")
    failures += compare(args, "control", a0, a1)

    switch_client(es, args)
    a2 = audit(args, "2-before-cleanup")
    cleanup(es, args, "working")
    a3 = audit(args, "3-after-cleanup")
    failures += compare(args, "cleanup", a2, a3)

    deleted = delete_oldest(es, args)
    a4 = audit(args, "4-after-delete")
    if deleted:
        failures += compare(args, "delete", a3, a4)

    mismatches = check_ledger(es, args)

    thaw(es)
    log(f"draining for {args.drain}s so every retention window passes")
    time.sleep(args.drain)
    freeze(es, args)
    cleanup(es, args, "final")
    a5 = audit(args, "5-final")
    leaked = sorted(k for k, d in a5.items() if d in LEAKED)
    write_json(os.path.join(args.out, "final-leaked.json"), leaked)
    log(f"final: {len(leaked)} leaked keys remain after drain and _cleanup")
    thaw(es)

    if failures or mismatches:
        log("FAILED: live keys removed or ledger counts wrong")
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--elasticsearch", required=True, metavar="URL")
    p.add_argument("--user", default="elastic")
    p.add_argument("--password-file", required=True, metavar="PATH")
    p.add_argument("--ca-cert", metavar="PEM")
    p.add_argument("--repository", required=True)
    p.add_argument("--data-stream", required=True)
    p.add_argument("--working-client", default="md5",
                   help="S3 client with legacy_content_md5: true")
    p.add_argument("--endpoint", required=True, help="S3 endpoint URL")
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--bucket", required=True)
    p.add_argument("--prefix", required=True,
                   help="the repository's base path in the bucket, "
                        "with a trailing slash")
    p.add_argument("--credentials", required=True, metavar="FILE",
                   help="the audit's credentials file")
    p.add_argument("--ledger", required=True, metavar="FILE",
                   help="the churn rig's --ledger-file")
    p.add_argument("--out", required=True, metavar="DIR")
    p.add_argument("--wait", type=int, default=600,
                   help="seconds to wait for SLM/ILM to stop")
    p.add_argument("--drain", type=int, default=1500,
                   help="seconds to let SLM/ILM run before the final audit; "
                        "longer than the longest retention plus ILM delete "
                        "age")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except Refused as error:
        log(f"refused: {error}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
