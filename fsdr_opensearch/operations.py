"""OpenSearch-only DR orchestration; no lab data or application routing."""

import time
import uuid

from .core import Error, LOG, feedback, index_name, other
from .reporting import freshness
from .resilience import rpo


IDLE = ("READY", "PROTECTION_RESTORED")
STOPPED = "REPLICATION NOT IN PROGRESS"
ANNOTATION_KEY = "fsdr"


def check_shards(result):
    if result.get("_shards", {}).get("failed", 0):
        raise Error("Resposta parcial: uma ou mais shards falharam")
    return result


def matching_status(status, cfg, follower, leader, leader_index):
    alias = status.get("leader_alias")
    remote_ids = cfg["clusters"][follower].get("remote_ocids")
    correct_alias = (remote_ids.get(alias) == cfg["clusters"][leader]["id"]
                     if remote_ids is not None else alias == cfg["clusters"][follower]["remote_aliases"].get(leader))
    if not correct_alias or status.get("leader_index") != leader_index:
        raise Error(f"CCR on {follower} does not match the expected leader/alias")


def no_autofollow(client):
    data = client.request("GET", "/_plugins/_replication/autofollow_stats")
    if "autofollow_stats" not in data:
        raise Error("Unrecognized auto-follow response; it is unsafe to continue")
    if data["autofollow_stats"]:
        raise Error(f"Auto-follow is active on {client.name}. This version uses explicit per-index CCR; "
                    "remove rules through an external procedure before the switch")


def select_roles(cfg, client, name):
    roles = client.request("GET", "/_plugins/_security/authinfo").get("roles", [])
    for kind in ("leader", "follower"):
        field = kind + "_role"
        requested = cfg["clusters"][name].get(field)
        choices = [requested] if requested else [f"cross_cluster_replication_{kind}_full_access", "all_access"]
        selected = next((role for role in choices if role in roles), None)
        if not selected:
            raise Error(f"User on {name} has no recognized {kind} role; map CCR roles "
                        f"or specify --{kind}-role for a custom role")
        cfg["clusters"][name][field] = selected


def precheck(cfg, cs, names=None, require_reverse=True, peers=None):
    """Validate every participating cluster and its required remote aliases.

    ``peers`` narrows alias checks to explicit directed edges.  Without it,
    all configured peer aliases are checked, which prepares any follower to be
    selected for a later promotion.
    """
    names = tuple(cfg["clusters"] if names is None else names)
    infos = {}
    for name in names:
        client = cs[name]
        info = client.request("GET", "/")
        version = info["version"]["number"]
        if version != cfg["expected_version"]:
            raise Error(f"Version on {name}: {version}; expected: {cfg['expected_version']}")
        health = client.request("GET", "/_cluster/health")
        if health.get("status") != "green" or health.get("timed_out"):
            raise Error(f"Cluster {name} must be green before the operation")
        select_roles(cfg, client, name)
        no_autofollow(client)
        aliases = client.request("GET", "/_remote/info")
        expected_peers = (peers.get(name, ()) if peers is not None
                          else (peer for peer in cfg["clusters"] if peer != name))
        for peer in expected_peers:
            alias = cfg["clusters"][name]["remote_aliases"].get(peer)
            if require_reverse and (not alias or alias not in aliases):
                peer_cluster = cfg["clusters"][peer]
                current_cluster = cfg["clusters"][name]
                peer_label = peer_cluster.get("display_name", peer)
                current_label = current_cluster.get("display_name", name)
                peer_id = f" ({peer_cluster['id']})" if peer_cluster.get("id") else ""
                raise Error(
                    f"CCR alias for {peer_label}{peer_id} is missing on {name} ({current_label}). "
                    f"In OCI, first configure {peer} to accept {name} under Cross cluster connections > Inbound; "
                    f"then create an Outbound connection on {name} with an alias pointing to {peer}. "
                    "FSDR requires both directions to be prepared for reprotection after the switch."
                )
        # connected=false while idle is diagnostic, not proof of failure.
        LOG.debug("precheck cluster=%s version=%s health=green alias=%s connected=%s uuid=%s",
                 name, version, sorted(cfg["clusters"][name]["remote_aliases"].values()),
                 {alias: item.get("connected") for alias, item in aliases.items()}, info["cluster_uuid"])
        infos[name] = info
    cluster_uuids = [info["cluster_uuid"] for info in infos.values()]
    if len(cluster_uuids) != len(set(cluster_uuids)):
        raise Error("Configured endpoints must not point to the same cluster")
    return infos


def doctor(cfg, cs):
    """Collect a non-mutating, per-cluster readiness report for an FSDR run.

    Unlike :func:`precheck`, this deliberately continues after an individual
    failure.  Operators can therefore correct all missing aliases, role maps,
    health and version issues before a recovery cycle is opened.  It only uses
    read APIs and never creates inventory or changes durable DR state.
    """
    required = {name: tuple(peer for peer in cfg["clusters"] if peer != name)
                for name in cfg["clusters"]}
    report, issues, uuids = {}, [], {}

    def problem(name, check, exc):
        message = str(exc)
        report[name]["checks"][check] = {"ok": False, "detail": message}
        issues.append({"cluster": name, "check": check, "detail": message})

    for name, client in cs.items():
        item = {"cluster_ocid": cfg["clusters"][name].get("id"), "checks": {}}
        report[name] = item
        try:
            info = client.request("GET", "/")
            version = info["version"]["number"]
            uuid = info["cluster_uuid"]
            item["version"] = version
            item["cluster_uuid"] = uuid
            item["checks"]["identity"] = {"ok": True, "detail": "cluster responded"}
            if version != cfg["expected_version"]:
                raise Error("version {} does not match expected {}".format(version, cfg["expected_version"]))
            item["checks"]["version"] = {"ok": True, "detail": version}
            uuids.setdefault(uuid, []).append(name)
        except Exception as exc:
            problem(name, "identity_or_version", exc)

        try:
            health = client.request("GET", "/_cluster/health")
            healthy = health.get("status") == "green" and not health.get("timed_out")
            item["checks"]["health"] = {"ok": healthy, "detail": health.get("status", "unknown")}
            if not healthy:
                issues.append({"cluster": name, "check": "health",
                               "detail": "cluster must be green and not timed out"})
        except Exception as exc:
            problem(name, "health", exc)

        try:
            roles = client.request("GET", "/_plugins/_security/authinfo").get("roles", [])
            missing = [kind for kind in ("leader", "follower") if not any(
                role in roles for role in ([cfg["clusters"][name].get(kind + "_role")]
                                    if cfg["clusters"][name].get(kind + "_role") else
                                    ["cross_cluster_replication_{}_full_access".format(kind), "all_access"]))]
            item["checks"]["roles"] = {"ok": not missing,
                                        "detail": "all required roles available" if not missing else "missing " + ", ".join(missing)}
            if missing:
                issues.append({"cluster": name, "check": "roles", "detail": item["checks"]["roles"]["detail"]})
        except Exception as exc:
            problem(name, "roles", exc)

        try:
            stats = client.request("GET", "/_plugins/_replication/autofollow_stats")
            active = stats.get("autofollow_stats")
            ok = isinstance(active, list) and not active
            item["checks"]["autofollow"] = {"ok": ok,
                                             "detail": "disabled" if ok else "auto-follow must be disabled"}
            if not ok:
                issues.append({"cluster": name, "check": "autofollow", "detail": item["checks"]["autofollow"]["detail"]})
        except Exception as exc:
            problem(name, "autofollow", exc)

        try:
            aliases = client.request("GET", "/_remote/info")
            missing = [peer for peer in required[name]
                       if cfg["clusters"][name]["remote_aliases"].get(peer) not in aliases]
            item["checks"]["remote_aliases"] = {
                "ok": not missing,
                "detail": "all configured peers available" if not missing else "missing aliases for " + ", ".join(missing),
                "expected_peers": list(required[name]),
            }
            if missing:
                issues.append({"cluster": name, "check": "remote_aliases",
                               "detail": item["checks"]["remote_aliases"]["detail"]})
        except Exception as exc:
            problem(name, "remote_aliases", exc)

    for uuid, names in uuids.items():
        if len(names) > 1:
            detail = "configured endpoints resolve to the same cluster UUID"
            for name in names:
                report[name]["checks"]["unique_uuid"] = {"ok": False, "detail": detail}
                issues.append({"cluster": name, "check": "unique_uuid", "detail": detail})
        else:
            report[names[0]]["checks"]["unique_uuid"] = {"ok": True, "detail": uuid}

    return {"ready": not issues, "topology": {"cluster_count": len(cfg["clusters"]),
                                                   "required_directed_connections": len(cfg["clusters"]) * (len(cfg["clusters"]) - 1)},
            "clusters": report, "issues": issues}


def scoped(cfg, value):
    # Membership in the CCR manifest defines DR scope; never a demo prefix.
    return index_name(value)


def annotated_indices(client):
    """Return marked indices, rejecting malformed FSDR metadata."""
    marked = set()
    for index in client.indices(scoped=False):
        mappings = client.request("GET", "/{}/_mapping".format(index))
        meta = mappings.get(index, {}).get("mappings", {}).get("_meta", {})
        annotation = meta.get(ANNOTATION_KEY) if isinstance(meta, dict) else None
        if annotation is None:
            continue
        if not isinstance(annotation, dict) or type(annotation.get("replicate")) is not bool:
            raise Error("Invalid _meta.fsdr annotation on {}; expected fsdr.replicate boolean".format(index))
        if annotation["replicate"]:
            marked.add(index)
    return marked


def entries_for_target(state, source, target):
    """CCR edges for one source/target pair in inventory order."""
    return [entry for entry in state.get("indices", ())
            if source in entry and target in entry]


def follower_keys(state, source=None):
    """Return the observed followers without deriving a role from key order."""
    source = state.get("active") if source is None else source
    saved = state.get("followers")
    if isinstance(saved, list):
        return tuple(saved)
    return tuple(sorted({name for entry in state.get("indices", ()) for name in entry
                         if name not in {source, "uuids", "replication"}}))


def resolve_target(cfg, state, target_cluster_ocid=None):
    """Resolve an explicit OCI target, retaining omitted-target 1:1 behavior."""
    source = state.get("active")
    followers = follower_keys(state, source)
    if not followers:
        raise Error("Inventory contains no promotable follower")
    if target_cluster_ocid is None:
        if len(followers) != 1:
            raise Error("target_cluster_ocid is required when inventory has multiple followers")
        return followers[0]
    target = next((name for name, cluster in cfg["clusters"].items()
                   if cluster.get("id") == target_cluster_ocid), None)
    if target is None:
        raise Error("target_cluster_ocid does not identify a configured cluster")
    if target == source:
        raise Error("target_cluster_ocid identifies the current primary")
    if target not in followers:
        raise Error("target_cluster_ocid is not an eligible follower in the current inventory")
    return target


def validate_annotation_scope(cfg, cs, state, source, targets):
    """Require the FSDR marker to cover exactly the discovered CCR scope.

    The marker is a mandatory declaration of the DR scope.  The inventory
    remains authoritative for UUIDs, direction and checkpoints, but it must
    never accept a replicated index that was not explicitly marked.
    """
    targets = tuple(targets)
    leaders = {entry[source] for entry in state["indices"] if source in entry}
    marked_leaders = annotated_indices(cs[source])
    if marked_leaders != leaders:
        raise Error("FSDR replication marker is required; scope on leader {} differs: missing={} extra={}. "
                    "Set _meta.fsdr.replicate=true on every protected index and run inventory again".format(
                        source, sorted(leaders - marked_leaders), sorted(marked_leaders - leaders)))
    clusters = {source: sorted(marked_leaders)}
    for target in targets:
        followers = {entry[target] for entry in entries_for_target(state, source, target)}
        marked_followers = annotated_indices(cs[target])
        if marked_followers != followers:
            raise Error("FSDR replication marker is required; scope on follower {} differs: missing={} extra={}. "
                        "Set _meta.fsdr.replicate=true on every protected index and run inventory again".format(
                            target, sorted(followers - marked_followers), sorted(marked_followers - followers)))
        clusters[target] = sorted(marked_followers)
    evidence = {"mode": "required", "clusters": clusters}
    # Preserve the persisted evidence shape used by existing 1:1 deployments.
    if len(targets) == 1:
        evidence.update(leader_marked=clusters[source], follower_marked=clusters[targets[0]])
    return evidence


def required_annotation_manifest(state, source, target):
    """Return the annotation evidence persisted by a compliant inventory."""
    expected_leaders = {entry[source] for entry in state["indices"] if source in entry}
    expected_followers = {entry[target] for entry in entries_for_target(state, source, target)}
    annotation = state.get("annotation") or {}
    clusters = annotation.get("clusters")
    actual_leaders = set(clusters.get(source, ()) if isinstance(clusters, dict)
                         else annotation.get("leader_marked", ()))
    actual_followers = set(clusters.get(target, ()) if isinstance(clusters, dict)
                           else annotation.get("follower_marked", ()))
    if (annotation.get("mode") != "required" or actual_leaders != expected_leaders
            or actual_followers != expected_followers):
        raise Error("Saved inventory has no complete required FSDR replication-marker evidence; "
                    "mark every CCR index and run inventory before DR operations")
    return {"leader": expected_leaders, "follower": expected_followers}


def validate_follower_annotation_scope(cs, state, source, target):
    """Confirm that the surviving follower still carries the required marker."""
    expected = required_annotation_manifest(state, source, target)["follower"]
    marked = annotated_indices(cs[target])
    if marked != expected:
        raise Error("Follower FSDR replication-marker scope differs from saved manifest: missing={} extra={}".format(
            sorted(expected - marked), sorted(marked - expected)))
    return {"cluster": target, "indices": sorted(marked), "source": source}


def validate_saved_annotation_scope(cs, state, source, target):
    """Validate saved evidence and the live marker on both reachable clusters."""
    annotation = state.get("annotation") or {}
    expected_all = ({entry[source] for entry in state["indices"]}
                    | {entry[target] for entry in state["indices"]})
    saved_all = set(annotation.get("leader_marked", ())) | set(annotation.get("follower_marked", ()))
    if annotation.get("mode") != "required" or saved_all != expected_all:
        raise Error("Saved inventory has no complete required FSDR replication-marker evidence; "
                    "mark every CCR index and run inventory before DR operations")
    expected = {"leader": {entry[source] for entry in state["indices"]},
                "follower": {entry[target] for entry in state["indices"]}}
    marked_leaders, marked_followers = annotated_indices(cs[source]), annotated_indices(cs[target])
    if marked_leaders != expected["leader"] or marked_followers != expected["follower"]:
        raise Error("Live FSDR replication-marker scope differs from saved manifest: leaders missing={} extra={}; "
                    "followers missing={} extra={}".format(
                        sorted(expected["leader"] - marked_leaders), sorted(marked_leaders - expected["leader"]),
                        sorted(expected["follower"] - marked_followers), sorted(marked_followers - expected["follower"])))
    return {"mode": "required", "leader_marked": sorted(marked_leaders),
            "follower_marked": sorted(marked_followers)}


def validate_live_annotation_scope(cs, state, source, targets):
    """Verify markers for a graph inventory, including every recovery member."""
    saved = state.get("annotation") or {}
    expected = saved.get("clusters")
    if not isinstance(expected, dict):
        # State written by an installed 1:1 controller predates graph evidence.
        if len(targets) == 1:
            return validate_saved_annotation_scope(cs, state, source, targets[0])
        raise Error("Saved inventory has no multi-follower FSDR replication-marker evidence; run inventory again")
    names = (source, *targets)
    for name in names:
        wanted = set(expected.get(name, ()))
        observed = annotated_indices(cs[name])
        if observed != wanted:
            raise Error("Live FSDR replication-marker scope differs on {}: missing={} extra={}".format(
                        name, sorted(wanted - observed), sorted(observed - wanted)))
    return {"mode": "required", "clusters": {name: list(expected[name]) for name in names}}


def inventory(cfg, cs, store, persist=True):
    state = store.read(required=False) or store.new()
    if state["phase"] not in IDLE:
        raise Error("Inventory cannot replace state while setup/DR is in progress")
    precheck(cfg, cs, require_reverse=False)
    entries, sources = [], set()
    by_id = {cluster.get("id"): name for name, cluster in cfg["clusters"].items()
             if cluster.get("id")}
    for target in cfg["clusters"]:
        for follower_index in cs[target].indices(scoped=False):
            status = cs[target].status(follower_index)
            if status.get("status") == STOPPED:
                continue
            alias = status.get("leader_alias")
            remotes = cfg["clusters"][target].get("remote_ocids")
            if remotes is not None:
                if alias not in remotes:
                    raise Error(f"CCR alias {alias} on {target} is absent from OCI discovery")
                source = by_id.get(remotes[alias])
                if source is None:
                    LOG.debug("inventory_skip_external_peer cluster=%s index=%s alias=%s", target, follower_index, alias)
                    continue
            else:
                source = next((name for name, configured_alias in
                               cfg["clusters"][target].get("remote_aliases", {}).items()
                               if configured_alias == alias), None)
                if source is None:
                    LOG.debug("inventory_skip_unknown_peer cluster=%s index=%s alias=%s", target, follower_index, alias)
                    continue
            leader_index = scoped(cfg, status.get("leader_index", ""))
            matching_status(status, cfg, target, source, leader_index)
            if cs[source].status(leader_index).get("status") != STOPPED:
                raise Error("Chained CCR topology is not supported")
            sources.add(source)
            details = status.get("syncing_details", {})
            entries.append({source: leader_index, target: scoped(cfg, follower_index),
                            "uuids": {source: cs[source].uuid(leader_index),
                                      target: cs[target].uuid(follower_index)},
                            "replication": {"status": status.get("status"),
                                            "leader_checkpoint": details.get("leader_checkpoint"),
                                            "follower_checkpoint": details.get("follower_checkpoint"),
                                            "observed_at": time.time()}})
    if not entries:
        raise Error("No CCR exists between the clusters; primary/standby cannot be inferred")
    if len(sources) != 1:
        raise Error("CCR exists in both directions for different sets; global primary is ambiguous")
    source = sources.pop()
    targets = tuple(sorted({target for entry in entries for target in cfg["clusters"]
                            if target != source and target in entry}))
    protected = {entry[source] for entry in entries}
    for target in targets:
        followed = {entry[source] for entry in entries_for_target({"indices": entries}, source, target)}
        if followed != protected:
            raise Error("Follower {} does not protect the same FSDR index scope as primary {}; "
                        "partial fan-out is not supported".format(target, source))
    state["active"] = source
    state["followers"] = list(targets)
    state["indices"] = entries
    # A new inventory is new evidence.  A previous planned-switchover
    # validation cannot be reused after its scope, UUIDs or checkpoints were
    # observed again.
    state.pop("switchover_validation", None)
    state["inventory_at"] = time.time()
    state["rpo"] = rpo(cfg, state)
    state["annotation"] = validate_annotation_scope(cfg, cs, state, source, targets)
    if persist:
        store.write(state)
    LOG.debug("inventory source=%s followers=%s edges=%d persisted=%s", source, targets, len(entries), persist)
    return state


def validate_switchover(cfg, cs, store, target_cluster_ocid=None):
    """Persist and validate the read-only gates required before a planned swap."""
    state = inventory(cfg, cs, store)
    target = resolve_target(cfg, state, target_cluster_ocid)
    source = state["active"]
    # Inventory establishes the direction.  This second check requires the
    # pre-created reverse aliases, which are necessary for reprotect.
    precheck(cfg, cs, names=(source, target), require_reverse=True,
             peers={source: (target,), target: (source,)})
    from .resilience import readiness
    result = readiness(cfg, state, cs, targets=(target,))
    if not result["ready"]:
        failed = [name for name, passed in result["gates"].items() if not passed]
        raise Error("Switchover pre-validation failed: {}".format(", ".join(failed)))
    state["switchover_validation"] = {
        "target_cluster_ocid": cfg["clusters"][target].get("id"),
        "inventory_at": state.get("inventory_at"),
        "validated_at": time.time(),
    }
    store.write(state)
    LOG.debug("switchover_prevalidation_passed active=%s target=%s indices=%d", source, target,
              len(entries_for_target(state, source, target)))
    return {"validation": "switchover", "ready": True, "active": state["active"],
            "target": target, "target_cluster_ocid": cfg["clusters"][target].get("id"),
            "index_count": len(entries_for_target(state, source, target)), "readiness": result}


def validate_post_switchover(cfg, cs, store):
    """Validate the promoted service before clients resume writes or reprotect starts.

    Document counts are deliberately compared while application writers remain
    paused.  Once the new primary accepts writes, count divergence from the old
    blocked copy is expected until reverse CCR is established.
    """
    state = store.read()
    transition = state.get("transition") or {}
    if state.get("phase") != "SERVICE_RESTORED":
        raise Error("Post-validation requires SERVICE_RESTORED; run switchover before reprotect")
    source, target = transition.get("source"), transition.get("target")
    members = tuple(transition.get("recovery_members") or (source,))
    if source not in cfg["clusters"] or target not in cfg["clusters"] or state.get("active") != target:
        raise Error("Transition state is incompatible with the promoted primary")
    precheck(cfg, cs, names=(target, *members), require_reverse=True)
    validate_live_annotation_scope(cs, state, source, follower_keys(state, source))
    checked = []
    for entry in entries_for_target(state, source, target):
        old_index, new_index = scoped(cfg, entry[source]), scoped(cfg, entry[target])
        assert_uuid(cs[source], old_index, entry["uuids"][source])
        assert_uuid(cs[target], new_index, entry["uuids"][target])
        if cs[source].status(old_index).get("status") != STOPPED:
            raise Error("Index {} on the former primary still has active CCR".format(old_index))
        if cs[target].status(new_index).get("status") != STOPPED:
            raise Error("Index {} on the promoted primary still has active CCR".format(new_index))
        if not write_blocked(cs[source], old_index):
            raise Error("Index {} on the former primary is not write-blocked".format(old_index))
        assert_writable(cs[target], new_index)
        old_count, new_count = cs[source].count(old_index), cs[target].count(new_index)
        if old_count != new_count:
            raise Error("Document count mismatch after switchover on {}: former primary={} promoted primary={}".format(
                new_index, old_count, new_count))
        checked.append({"old_primary_index": old_index, "new_primary_index": new_index,
                        "documents": new_count})
    # Non-target followers are intentionally not promoted. They may still
    # have CCR running against the blocked old primary, but must remain
    # write-blocked until fan-out reprotection recreates them from the target.
    protected_members = {}
    for member in members:
        if member == source:
            continue
        member_entries = entries_for_target(state, source, member)
        for entry in member_entries:
            follower = scoped(cfg, entry[member])
            assert_uuid(cs[member], follower, entry["uuids"][member])
            if not write_blocked(cs[member], follower):
                raise Error("Index {} on recovery member {} is not write-blocked".format(follower, member))
        protected_members[member] = len(member_entries)
    LOG.debug("post_switchover_validation_passed active=%s indices=%d", target, len(checked))
    return {"validation": "post_switchover", "ready_for_reprotect": True,
            "active": target, "indices": checked, "recovery_members": protected_members}


def final_checkpoint(client, index):
    data = check_shards(client.request("GET", f"/{index}/_stats?level=shards"))
    shards = data["indices"][index]["shards"]
    if not shards:
        raise Error(f"No primary shards on {index}")
    total = 0
    for copies in shards.values():
        primaries = [copy for copy in copies if copy["routing"]["primary"]]
        if len(primaries) != 1:
            raise Error(f"Missing/ambiguous primary shard on {index}")
        seq = primaries[0]["seq_no"]
        if seq["global_checkpoint"] != seq["max_seq_no"]:
            return None
        total += seq["max_seq_no"]
    return total


def wait_sync(cfg, cs, entries, source, target, message=None):
    deadline = time.monotonic() + cfg["wait_timeout"]
    last_feedback = None
    while True:
        ready = True
        ready_count = 0
        for entry in entries:
            status = cs[target].status(entry[target])
            matching_status(status, cfg, target, source, entry[source])
            details = status.get("syncing_details", {})
            leader = details.get("leader_checkpoint")
            follower = details.get("follower_checkpoint")
            synced = (status.get("status") == "SYNCING" and isinstance(leader, int)
                      and leader == follower)
            # Equal CCR checkpoints alone can both be stale. Compare them to the
            # current source primaries, even during a live reverse bootstrap.
            final = final_checkpoint(cs[source], entry[source])
            synced = synced and final is not None and follower == final
            LOG.debug("sync cluster=%s index=%s status=%s leader_checkpoint=%s follower_checkpoint=%s ready=%s",
                     target, entry[target], status.get("status"), leader, follower, synced)
            ready = ready and synced
            ready_count += int(synced)
        if ready:
            if message:
                feedback("%s: completed (%d/%d indices)." % (message, ready_count, len(entries)))
            return
        now = time.monotonic()
        # CCR polling is normally every two seconds.  Show liveness without
        # turning a long bootstrap into a stream of diagnostic messages.
        if message and (last_feedback is None or now - last_feedback >= 10):
            feedback("%s: %d/%d indices synchronized; waiting." %
                     (message, ready_count, len(entries)))
            last_feedback = now
        if time.monotonic() >= deadline:
            raise Error("Timeout waiting for CCR; state preserved for resume")
        time.sleep(cfg["poll_interval"])








def assert_uuid(client, index, expected):
    if not expected or client.uuid(index) != expected:
        raise Error(f"Unexpected UUID on {client.name}/{index}; external intervention detected")


def write_blocked(client, index):
    settings = client.request("GET", f"/{index}/_settings?flat_settings=true")[index]["settings"]
    return any(str(settings.get("index.blocks." + block, "false")).lower() == "true"
               for block in ("write", "read_only", "read_only_allow_delete", "metadata"))


def assert_writable(client, index):
    if write_blocked(client, index):
        raise Error(f"Index {index} still has a write block")


def read_transport_failure(exc):
    """Whether a read could not reach a cluster at all.

    Failover may proceed under the operator's fencing attestation only when the
    old primary is genuinely unreachable.  Authentication, authorization and
    HTTP failures remain actionable failures and must never be treated as an
    outage.
    """
    return str(exc).startswith("Read transport failure on cluster ")


def transition(cfg, cs, store, mode, resume=False,
               target_cluster_ocid=None, source_fenced=False, accept_data_loss=False, allow_stale_inventory=False,
               use_follower_annotations=False):
    state = store.read(required=False)
    annotation_fallback = None
    if resume:
        tr = state.get("transition") if state else None
        if not tr or tr["mode"] != mode:
            raise Error("No compatible transition is available to resume")
        if target_cluster_ocid and cfg["clusters"].get(tr["target"], {}).get("id") != target_cluster_ocid:
            raise Error("target_cluster_ocid does not match the target frozen in this DR cycle")
        if state["phase"] == "PROTECTION_RESTORED":
            return state
        if state["phase"] not in ("TRANSITION", "SERVICE_RESTORED"):
            raise Error("Another phase is in progress")
        if state["phase"] == "TRANSITION":
            required_annotation_manifest(state, tr["source"], tr["target"])
        if state["phase"] == "SERVICE_RESTORED" and mode != "failover":
            return state
    else:
        if state and state["phase"] not in IDLE:
            raise Error("A transition is pending: use --resume or complete reprotect")
        if mode == "switchover":
            previous_validation = state.get("switchover_validation") if state else None
            state = inventory(cfg, cs, store)
            target = resolve_target(cfg, state, target_cluster_ocid)
            validated_target = ((previous_validation or {}).get("target_cluster_ocid")
                                if isinstance(previous_validation, dict) else None)
            if validated_target and validated_target != cfg["clusters"][target].get("id"):
                raise Error("target_cluster_ocid does not match the target validated for this DR cycle")
            source = state["active"]
            precheck(cfg, cs, names=(source, target), require_reverse=True,
                     peers={source: (target,), target: (source,)})
        else:
            if not state or not state["indices"]:
                raise Error("Failover requires previously persisted inventory")
            age = freshness(state, cfg.get("max_inventory_age_seconds", 14400))
            target = resolve_target(cfg, state, target_cluster_ocid)
            # The primary might be unavailable during failover. The saved
            # inventory proves its marker; the reachable follower is checked
            # live before it can be promoted.
            follower_annotation = validate_follower_annotation_scope(
                cs, state, state["active"], target)
            if age["status"] != "fresh" and use_follower_annotations:
                annotation_fallback = dict(follower_annotation, used=True)
                LOG.warning("failover_annotation_fallback cluster=%s indices=%d inventory_status=%s",
                            target, len(annotation_fallback["indices"]), age["status"])
                feedback("Stale inventory accepted after follower annotation scope confirmation.")
            if age["status"] != "fresh" and not (allow_stale_inventory or annotation_fallback):
                raise Error("Inventory is missing, stale, or future-dated; check status and use "
                            "--allow-stale-inventory or --use-follower-annotations to explicitly accept this risk")
            # Every declared standby remains part of the protected topology.
            # Do not promote one follower while silently losing visibility of
            # another; an explicit exclusion workflow is required for that.
            precheck(cfg, cs, names=follower_keys(state, state["active"]),
                     require_reverse=False)
            rpo_result = rpo(cfg, state, {target: cs[target]}, targets=(target,))
            if cfg.get("enforce_rpo") and rpo_result["status"] != "within_limit":
                raise Error("RPO does not meet max_checkpoint_lag; use inventory/readiness and fix replication before failover")
        if not state["indices"]:
            raise Error("Inventory is empty")
        source = state["active"]
        tr = {"id": uuid.uuid4().hex, "source": source, "target": target,
              "target_cluster_ocid": cfg["clusters"][target].get("id"),
              "recovery_members": [name for name in (source, *follower_keys(state, source)) if name != target],
              "mode": mode, "steps": [], "started_at": time.time(),
              "inventory_at": state.get("inventory_at"), "source_fenced": source_fenced,
              "accept_data_loss": accept_data_loss, "allow_stale_inventory": allow_stale_inventory,
              "fsdr_authorized": mode == "failover",
              "data_loss_accepted_by": "fsdr_failover_request" if mode == "failover" else None,
              "annotation_fallback": annotation_fallback}
        state.update(phase="TRANSITION", transition=tr)
        store.write(state)
    source, target = tr["source"], tr["target"]
    entries = entries_for_target(state, source, target)
    if not entries:
        raise Error("Selected target has no protected CCR indices")
    source_name = cfg["clusters"][source].get("display_name", source)
    target_name = cfg["clusters"][target].get("display_name", target)
    feedback("%s: %s to %s (%d indices)." %
             ("Resuming " + mode if resume else mode.capitalize(), source_name, target_name, len(entries)))

    labels = {
        "block_source": "Blocking writes on current primary",
        "fence_source": "Fencing writes on former primary when reachable",
        "final_sync": "Waiting for final CCR synchronization",
        "stop_followers": "Stopping replication on destination",
        "enable_target": "Enabling writes on new primary",
    }

    def step(name, action):
        if name not in tr["steps"]:
            feedback("%s..." % labels.get(name, name))
            tr["current_step"] = name
            store.write(state)
            LOG.debug("step_started transition=%s step=%s", tr["id"], name)
            completed = action()
            if completed is False:
                tr["current_step"] = None
                store.write(state)
                LOG.debug("step_deferred transition=%s step=%s", tr["id"], name)
                return False
            tr["steps"].append(name)
            store.write(state)
            LOG.debug("step_completed transition=%s step=%s", tr["id"], name)
            if name != "final_sync":
                feedback("%s: completed." % labels.get(name, name))
            return True

    def identity_check():
        for entry in entries:
            assert_uuid(cs[target], scoped(cfg, entry[target]), entry["uuids"][target])
            if mode == "switchover":
                assert_uuid(cs[source], scoped(cfg, entry[source]), entry["uuids"][source])

    identity_check()  # Repeat on every resume, not just the first execution.
    no_autofollow(cs[target])
    if mode == "failover":
        def fence_source_if_reachable():
            # A failover can proceed under its durable FSDR authorization when
            # the old primary is unreachable. When it is
            # reachable, FSDR itself must fence every protected index before
            # enabling writes on the promoted cluster.
            try:
                cs[source].request("GET", "/_cluster/health")
            except Error as exc:
                if not read_transport_failure(exc):
                    raise
                tr["source_fence"] = {"status": "externally_attested_unreachable",
                                      "observed_at": time.time(), "detail": "source transport is unavailable"}
                feedback("Former primary is unreachable; continuing under FSDR emergency authorization.", "WARN")
                return False
            for entry in entries:
                assert_uuid(cs[source], scoped(cfg, entry[source]), entry["uuids"][source])
                result = cs[source].request("PUT", f"/{entry[source]}/_block/write")
                if not result.get("acknowledged"):
                    raise Error("Write block was not acknowledged by the former primary")
                if not write_blocked(cs[source], entry[source]):
                    raise Error("Write block did not become active on the former primary")
            tr["source_fence"] = {"status": "blocked_by_fsdr", "observed_at": time.time()}

        step("fence_source", fence_source_if_reachable)
    if mode == "switchover":
        no_autofollow(cs[source])

        def block():
            for entry in entries:
                result = cs[source].request("PUT", f"/{entry[source]}/_block/write")
                if not result.get("acknowledged"):
                    raise Error("Write block was not acknowledged by the former primary")
                if not write_blocked(cs[source], entry[source]):
                    raise Error("Write block did not become active on the former primary")
        step("block_source", block)
        for entry in entries:
            settings = cs[source].request("GET", f"/{entry[source]}/_settings?flat_settings=true")
            if str(settings[entry[source]]["settings"].get("index.blocks.write")).lower() != "true":
                raise Error("Former-primary write block was externally removed; resume refused")
        if "stop_followers" not in tr["steps"]:
            step("final_sync", lambda: wait_sync(
                cfg, cs, entries, source, target, "Final CCR synchronization"))

    def stop():
        for entry in entries:
            status = cs[target].status(entry[target])
            if status.get("status") != STOPPED:
                matching_status(status, cfg, target, source, entry[source])
                cs[target].request("POST", f"/_plugins/_replication/{entry[target]}/_stop", {})
            if cs[target].status(entry[target]).get("status") != STOPPED:
                raise Error("Follower did not confirm CCR stop")
    step("stop_followers", stop)

    def enable():
        for entry in entries:
            if cs[target].status(entry[target]).get("status") != STOPPED:
                raise Error("Destination is still replicating; it is unsafe to enable writes")
            cs[target].request("PUT", f"/{entry[target]}/_settings", {"index.blocks.write": False})
    step("enable_target", enable)

    for entry in entries:
        assert_writable(cs[target], entry[target])
    state.update(active=target, phase="SERVICE_RESTORED")
    tr["service_restored_at"] = time.time()
    tr["current_step"] = None
    store.write(state)
    LOG.debug("SERVICE_RESTORED active=%s mode=%s component=OpenSearch protection=pending", target, mode)
    feedback("Service restored on %s. Reverse protection remains pending." % target_name)
    return state


def reprotect(cfg, cs, store, parallelism=1):
    """Rebuild every recovery member as a follower of the promoted target.

    The original inventory is retained until all members are synchronized. This
    makes a crash safe: progress is durable per ``member/index`` and a resume
    can reconstruct the same fan-out without guessing a target or deleting a
    newly created follower.
    """
    if isinstance(parallelism, bool) or not isinstance(parallelism, int) or parallelism < 1:
        raise Error("reprotect_parallelism must be a positive integer")
    state = store.read()
    tr = state.get("transition")
    if not tr or state["phase"] not in ("SERVICE_RESTORED", "REPROTECTING", "PROTECTION_RESTORED"):
        raise Error("Reprotect requires a transition with restored service")
    if state["phase"] == "PROTECTION_RESTORED":
        return state
    old, new = tr["source"], tr["target"]
    members = tuple(tr.get("recovery_members") or (old,))
    if state["active"] != new or new in members:
        raise Error("Current primary is incompatible with the transition")
    precheck(cfg, cs)
    original_followers = follower_keys(state, old)
    selected_edges = entries_for_target(state, old, new)
    if not selected_edges:
        raise Error("Transition target has no saved protected index mapping")
    leaders = {entry[old]: entry for entry in selected_edges}
    if state["phase"] == "SERVICE_RESTORED":
        validate_live_annotation_scope(cs, state, old, original_followers)
    else:
        expected_leaders = {entry[new] for entry in selected_edges}
        marked_leaders = annotated_indices(cs[new])
        if marked_leaders != expected_leaders:
            raise Error("Current primary FSDR replication-marker scope differs from saved manifest: "
                        "missing={} extra={}".format(
                            sorted(expected_leaders - marked_leaders),
                            sorted(marked_leaders - expected_leaders)))

    tasks = []
    for member in members:
        if member == old:
            # The source key is the leader side of every original edge, so it
            # cannot be queried as a follower edge. Its old index name/UUID
            # comes directly from the selected-target mapping.
            member_edges = selected_edges
            if {entry[old] for entry in member_edges} != set(leaders):
                raise Error("Former primary does not have a complete saved index mapping")
            for selected in member_edges:
                tasks.append({"member": member, "follower": selected[old],
                              "leader": selected[new], "leader_uuid": selected["uuids"][new],
                              "old_uuid": selected["uuids"][old], "origin": selected})
        else:
            member_edges = entries_for_target(state, old, member)
            if {entry[old] for entry in member_edges} != set(leaders):
                raise Error("Recovery member {} does not have a complete saved index mapping".format(member))
            for edge in member_edges:
                selected = leaders[edge[old]]
                tasks.append({"member": member, "follower": edge[member],
                              "leader": selected[new], "leader_uuid": selected["uuids"][new],
                              "old_uuid": edge["uuids"][member], "origin": edge})
    if not tasks:
        raise Error("No recovery members are available for reprotect")

    state["phase"] = "REPROTECTING"
    progress = tr.setdefault("reprotect", {})
    recorded_parallelism = tr.setdefault("reprotect_parallelism", parallelism)
    if recorded_parallelism != parallelism:
        raise Error("Reprotect in progress uses parallelism {}; resume with the same value".format(
            recorded_parallelism))
    store.write(state)
    leader_name = cfg["clusters"][new].get("display_name", new)
    total = len(tasks)
    feedback("Reprotect: %s remains primary; rebuilding %s recovery member(s) (%d index relation(s), parallelism %d)." %
             (leader_name, len(members), total, parallelism))

    def progress_key(task):
        # Keep legacy 1:1 evidence readable while namespacing multi-member work.
        return task["follower"] if len(members) == 1 else task["member"] + "/" + task["follower"]

    def prepare(position, task):
        member, follower, leader = task["member"], scoped(cfg, task["follower"]), scoped(cfg, task["leader"])
        feedback("Reprotect %d/%d: preparing %s on %s." % (position, total, follower, member))
        tr.update(current_step="reprotect", current_index=member + "/" + follower)
        store.write(state)
        assert_uuid(cs[new], leader, task["leader_uuid"])
        if cs[new].status(leader).get("status") != STOPPED:
            raise Error("New primary follows another index; rebuild refused")
        item = progress.setdefault(progress_key(task), {"stage": "pending", "member": member,
                                                        "follower": follower, "leader": leader})
        if item["stage"] == "pending":
            assert_uuid(cs[member], follower, task["old_uuid"])
            result = cs[member].request("PUT", f"/{follower}/_block/write")
            if not result.get("acknowledged"):
                raise Error("Write block was not acknowledged on recovery member {}".format(member))
            if not write_blocked(cs[member], follower):
                raise Error("Write block did not become active on recovery member {}".format(member))
            item.update(stage="delete_intent", old_uuid=task["old_uuid"])
            store.write(state)
        if item["stage"] == "delete_intent":
            if cs[member].exists(follower):
                assert_uuid(cs[member], follower, item["old_uuid"])
                LOG.warning("index_delete cluster=%s index=%s uuid=%s", member, follower, item["old_uuid"])
                cs[member].request("DELETE", f"/{follower}")
            item["stage"] = "start_intent"
            store.write(state)
        if item["stage"] == "start_intent":
            if cs[member].exists(follower):
                status = cs[member].status(follower)
                matching_status(status, cfg, member, new, leader)
                if status.get("status") == STOPPED:
                    raise Error("Index was externally recreated; it will not be removed")
            else:
                cs[member].start(follower, new, leader)
            item.update(stage="following", new_uuid=cs[member].wait_index(follower))
            store.write(state)
        assert_uuid(cs[member], follower, item["new_uuid"])
        task["new_uuid"] = item["new_uuid"]
        return item

    rebuilt = []
    for member in members:
        member_tasks = [task for task in tasks if task["member"] == member]
        for first in range(0, len(member_tasks), parallelism):
            batch = []
            for task in member_tasks[first:first + parallelism]:
                position = tasks.index(task) + 1
                item = prepare(position, task)
                if item["stage"] != "synced":
                    batch.append((task, item))
            if not batch:
                continue
            positions = "{}/{}".format(tasks.index(batch[0][0]) + 1, total)
            if len(batch) > 1:
                positions = "{}-{}/{}".format(tasks.index(batch[0][0]) + 1, tasks.index(batch[-1][0]) + 1, total)
            feedback("Reprotect batch %s on %s: synchronizing %d index/indices." %
                     (positions, member, len(batch)))
            sync_entries = [{new: task["leader"], member: task["follower"],
                             "uuids": {new: task["leader_uuid"], member: task["new_uuid"]}}
                            for task, _item in batch]
            wait_sync(cfg, cs, sync_entries, new, member, "Reprotect batch {}".format(positions))
            for _task, item in batch:
                item.update(stage="synced", synced_at=time.time())
            store.write(state)
        rebuilt.extend(member_tasks)

    new_entries = []
    for task in rebuilt:
        status = cs[task["member"]].status(task["follower"])
        details = status.get("syncing_details", {})
        new_entries.append({new: task["leader"], task["member"]: task["follower"],
                            "uuids": {new: task["leader_uuid"], task["member"]: task["new_uuid"]},
                            "replication": {"status": status.get("status"),
                                            "leader_checkpoint": details.get("leader_checkpoint"),
                                            "follower_checkpoint": details.get("follower_checkpoint"),
                                            "observed_at": time.time()}})
    state["indices"] = new_entries
    state["followers"] = list(members)
    for member in members:
        member_entries = entries_for_target(state, new, member)
        wait_sync(cfg, cs, member_entries, new, member,
                  "Validating restored protection on {}".format(member))
    state["annotation"] = validate_annotation_scope(cfg, cs, state, new, members)
    state.update(phase="PROTECTION_RESTORED")
    tr["protection_restored_at"] = time.time()
    tr.update(current_step=None, current_index=None)
    store.write(state)
    LOG.debug("PROTECTION_RESTORED leader=%s followers=%s", new, members)
    feedback("Reverse protection restored: %d follower cluster(s) replicate %d index relation(s) from %s." %
             (len(members), total, leader_name))
    return state
