"""Durable, credential-free FSDR execution evidence in OCI Object Storage.

The controller keeps a small local outbox first, then publishes immutable
bundles.  A failed upload never changes a completed OpenSearch operation into
a failed operation; it remains queued locally and is retried by the next job.
"""

import hashlib
import io
import json
from pathlib import Path
import tarfile
import time
import uuid

from .cloud import Cloud
from .core import Error, LOG, write_json


SCHEMA = 1
OUTBOX = "evidence-outbox"
CURRENT_FILES = ("state.json", "dr-cycle.json", "workflow.json", "discovery.json", "inventory-health.json", "last-run.json")


def _identity(directory, secret_id):
    """Use a non-secret, stable path component even before state exists."""
    state_path = Path(directory) / "state.json"
    try:
        identity = json.loads(state_path.read_text(encoding="utf-8")).get("identity")
    except (OSError, ValueError, TypeError):
        identity = None
    if isinstance(identity, str) and identity:
        return identity
    return hashlib.sha256(secret_id.encode("utf-8")).hexdigest()


def _artifact_files(directory, report=None):
    directory = Path(directory)
    selected = []
    for name in CURRENT_FILES:
        path = directory / name
        if path.is_file() and not path.is_symlink():
            selected.append((name, path))
    # Preserve the current structured result separately from the readable log.
    # Only a controller-generated path below ``results`` is admissible.
    result_name = (report or {}).get("result_file") if isinstance(report, dict) else None
    if isinstance(result_name, str) and result_name.startswith("results/"):
        path = directory / result_name
        if path.is_file() and not path.is_symlink() and path.parent == directory / "results":
            selected.append((result_name, path))
    # Evidence records hold integrity hashes for each completed transition.
    history = directory / "history"
    if history.is_dir() and not history.is_symlink():
        for path in sorted(history.glob("evidence-*.json")):
            if path.is_file() and not path.is_symlink():
                selected.append(("history/" + path.name, path))
    return selected


def _digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _topology_context(directory, report):
    """Extract password-free topology and recovery context for the manifest."""
    try:
        state = json.loads((Path(directory) / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        state = {}
    state = state if isinstance(state, dict) else {}
    transition = state.get("transition") if isinstance(state.get("transition"), dict) else {}
    clusters = report.get("clusters") if isinstance(report, dict) else {}
    members = []
    if isinstance(clusters, dict):
        for key, cluster in sorted(clusters.items()):
            if isinstance(cluster, dict):
                members.append({"key": key, "ocid": cluster.get("id"),
                                "display_name": cluster.get("display_name")})
    return {
        "state_schema": state.get("schema"),
        "active": state.get("active"),
        "followers": state.get("followers") if isinstance(state.get("followers"), list) else [],
        "clusters": members,
        "transition": {key: transition.get(key) for key in
                       ("id", "mode", "source", "target", "target_cluster_ocid", "recovery_members")},
    }


def _bytes_digest(handle):
    digest, size = hashlib.sha256(), 0
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


def _verify_bundle(manifest, bundle_path):
    """Reject a damaged staged bundle before it can reach Object Storage."""
    bundle = manifest.get("bundle")
    report = manifest.get("report")
    # Manifests queued by previous controller versions remain publishable. New
    # manifests carry this stronger self-verification metadata.
    if not isinstance(bundle, dict) or not isinstance(report, dict):
        return
    if _digest(bundle_path) != bundle.get("sha256") or bundle_path.stat().st_size != bundle.get("bytes"):
        raise Error("Queued remote-evidence bundle integrity check failed")
    expected = {"report.json": report}
    expected.update({entry["name"]: entry for entry in manifest.get("files", [])
                     if isinstance(entry, dict) and isinstance(entry.get("name"), str)})
    controller_log = manifest.get("controller_log")
    if controller_log:
        expected[controller_log["name"]] = controller_log
    try:
        with tarfile.open(bundle_path, "r:gz") as archive:
            members = [member for member in archive.getmembers() if member.isfile()]
            names = [member.name for member in members]
            if len(names) != len(set(names)) or set(names) != set(expected):
                raise Error("Queued remote-evidence bundle contents do not match its manifest")
            for member in members:
                handle = archive.extractfile(member)
                if handle is None:
                    raise Error("Queued remote-evidence bundle contains an unreadable artifact")
                digest, size = _bytes_digest(handle)
                entry = expected[member.name]
                if digest != entry.get("sha256") or size != entry.get("bytes"):
                    raise Error("Queued remote-evidence artifact integrity check failed: {}".format(member.name))
    except (tarfile.TarError, OSError) as exc:
        raise Error("Queued remote-evidence bundle cannot be verified") from exc


def _create_bundle(directory, secret_id, prefix, report, job_log_path=None):
    """Stage one immutable bundle locally before any network call."""
    directory = Path(directory)
    now = time.time()
    execution_id = uuid.uuid4().hex
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    identity = _identity(directory, secret_id)
    try:
        cycle = json.loads((directory / "dr-cycle.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        cycle = {}
    cycle_id = report.get("cycle_id") or cycle.get("id")
    if isinstance(cycle_id, str) and cycle_id:
        remote_base = "{}/cycles/{}/executions/{}-{}".format(prefix, cycle_id, stamp, execution_id)
    else:
        # Scheduled inventory remains durable operational evidence, but never
        # starts or impersonates a recovery cycle.
        remote_base = "{}/maintenance/{}/executions/{}-{}".format(prefix, identity, stamp, execution_id)
    outbox = directory / OUTBOX
    outbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    base = outbox / (stamp + "-" + execution_id)
    bundle = base.with_suffix(".tar.gz")
    manifest_path = base.with_suffix(".manifest.json")
    files = _artifact_files(directory, report)
    entries = [{"name": name, "sha256": _digest(path), "bytes": path.stat().st_size}
               for name, path in files]
    controller_log = None
    if job_log_path:
        path = Path(job_log_path)
        if path.is_file() and not path.is_symlink():
            payload = path.read_bytes()
            staged_log = base.with_suffix(".controller.log")
            staged_log.write_bytes(payload)
            try:
                staged_log.chmod(0o600)
            except OSError:
                pass
            controller_log = {"name": "controller.log", "sha256": hashlib.sha256(payload).hexdigest(),
                              "bytes": len(payload), "object": remote_base + "/controller.log"}
    topology = _topology_context(directory, report)
    manifest = {
        "schema": SCHEMA,
        "created_at": now,
        "identity": identity,
        "cycle_id": cycle_id if isinstance(cycle_id, str) else None,
        "cycle_status": cycle.get("status") if isinstance(cycle, dict) else None,
        "command": report.get("command"),
        "outcome": report.get("outcome"),
        "transition_id": topology["transition"]["id"],
        "topology": topology,
        "remote_base": remote_base,
        "files": entries,
        "controller_log": controller_log,
        "excluded": [
            "Vault Secret payload and OpenSearch credentials",
            "API bearer token and TLS private key",
            "raw JSONL audit logs; the redacted human controller.log is retained separately",
        ],
    }
    report_bytes = json.dumps(report, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
    manifest["report"] = {"name": "report.json", "sha256": hashlib.sha256(report_bytes).hexdigest(),
                          "bytes": len(report_bytes)}
    with tarfile.open(bundle, "w:gz") as archive:
        info = tarfile.TarInfo("report.json")
        info.size = len(report_bytes)
        info.mtime = int(now)
        archive.addfile(info, io.BytesIO(report_bytes))
        for name, path in files:
            archive.add(path, arcname=name, recursive=False)
        if controller_log:
            archive.add(staged_log, arcname=controller_log["name"], recursive=False)
    try:
        bundle.chmod(0o600)
    except OSError:
        pass
    manifest["bundle"] = {"name": "bundle.tar.gz", "sha256": _digest(bundle),
                          "bytes": bundle.stat().st_size}
    write_json(manifest_path, manifest)
    try:
        manifest_path.chmod(0o600)
    except OSError:
        pass
    return manifest_path


def _load_manifest(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Error("Invalid queued remote-evidence manifest: {}".format(path.name)) from exc
    if not isinstance(value, dict) or value.get("schema") != SCHEMA or not isinstance(value.get("remote_base"), str):
        raise Error("Invalid queued remote-evidence manifest: {}".format(path.name))
    return value


def _publish_one(cloud, region, bucket, manifest_path):
    manifest = _load_manifest(manifest_path)
    bundle_path = manifest_path.with_suffix("").with_suffix(".tar.gz")
    if not bundle_path.is_file() or bundle_path.is_symlink():
        raise Error("Queued remote-evidence bundle is missing: {}".format(bundle_path.name))
    _verify_bundle(manifest, bundle_path)
    client, namespace = cloud.object_storage(region)
    base = manifest["remote_base"]
    payloads = [
        (base + "/bundle.tar.gz", bundle_path.read_bytes(), "application/gzip"),
        (base + "/manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8") + b"\n",
         "application/json"),
    ]
    controller_log = manifest.get("controller_log")
    sidecar = manifest_path.with_suffix("").with_suffix(".controller.log")
    if controller_log:
        if not sidecar.is_file() or sidecar.is_symlink():
            raise Error("Queued controller log is missing: {}".format(sidecar.name))
        payloads.append((controller_log["object"], sidecar.read_bytes(), "text/plain; charset=utf-8"))
    for name, payload, content_type in payloads:
        cloud._read("PutObject", lambda name=name, payload=payload, content_type=content_type: client.put_object(
            namespace, bucket, name, io.BytesIO(payload), content_length=len(payload), content_type=content_type,
            retry_strategy=cloud.sdk.retry.NoneRetryStrategy()))
    bundle_path.unlink()
    if sidecar.is_file():
        sidecar.unlink()
    manifest_path.unlink()
    return base


def publish_pending(directory, secret_id, bucket, prefix, timeout):
    """Publish all staged bundles; return the remote paths and leave failures queued."""
    if not bucket:
        return {"status": "not_configured", "published": [], "pending": 0}
    outbox = Path(directory) / OUTBOX
    manifests = sorted(outbox.glob("*.manifest.json")) if outbox.is_dir() else []
    if not manifests:
        return {"status": "published", "published": [], "pending": 0}
    cloud = Cloud(timeout=timeout)
    region = cloud.region(secret_id)
    published, pending = [], 0
    for manifest_path in manifests:
        try:
            published.append(_publish_one(cloud, region, bucket, manifest_path))
        except Exception as exc:
            pending += 1
            LOG.warning("remote_evidence_publish_pending bundle=%s error=%s", manifest_path.name, type(exc).__name__)
    return {"status": "published" if not pending else "pending", "published": published, "pending": pending}


def stage_and_publish(directory, secret_id, bucket, prefix, timeout, report, job_log_path=None):
    """Queue evidence and its readable job log, then try the complete outbox.

    Evidence is deliberately not staged without a configured bucket: local
    persistence alone is not suitable for an ephemeral controller VM.
    """
    if not bucket:
        return {"status": "not_configured", "published": [], "pending": 0,
                "controller_log": None}
    manifest_path = _create_bundle(directory, secret_id, prefix, report, job_log_path)
    manifest = _load_manifest(manifest_path)
    result = publish_pending(directory, secret_id, bucket, prefix, timeout)
    controller_log = manifest.get("controller_log") or {}
    result["controller_log"] = controller_log.get("object")
    return result


def download_controller_log(secret_id, bucket, object_name, timeout):
    """Read one previously uploaded human job log without listing the bucket."""
    if not isinstance(object_name, str) or not object_name:
        raise Error("Remote controller log object is invalid")
    cloud = Cloud(timeout=timeout)
    client, namespace = cloud.object_storage(cloud.region(secret_id))
    body = cloud._read("GetObject", lambda: client.get_object(namespace, bucket, object_name,
                       retry_strategy=cloud.sdk.retry.NoneRetryStrategy()))
    data = body.read(10_000_001)
    if len(data) > 10_000_000:
        raise Error("Remote controller log exceeds the 10 MB retrieval limit")
    return data
