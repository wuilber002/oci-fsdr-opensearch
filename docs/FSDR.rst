FSDR workflow
=============

All operations are submitted to the local HTTPS API. They are serialized: only
one controller command is executed at a time. The web console shows the job
state and its captured output while it runs.

For an external FSDR orchestrator, prefer
``/opt/oci-fsdr-opensearch/bin/fsdr-job.sh`` over a raw
``POST`` request. The helper waits for the submitted job to finish and returns
``0`` only for ``succeeded``; all other terminal states and communication
errors return non-zero. For example::

    /opt/oci-fsdr-opensearch/bin/fsdr-job.sh validate-switchover
    /opt/oci-fsdr-opensearch/bin/fsdr-job.sh reprotect '{"reprotect_parallelism":2}'

Request format
--------------

Use ``POST /v1/jobs`` with a Bearer token. Example helper variables::

    export FSDR_TOKEN='<local token>'
    API='https://127.0.0.1:1604'
    CA='/opt/oci-fsdr-opensearch/runtime/state/api-secrets/tls.crt'
    api() {
      curl --fail-with-body --cacert "$CA" \
        -H "Authorization: Bearer $FSDR_TOKEN" -H 'Content-Type: application/json' \
        -d "$1" "$API/v1/jobs"
    }

Audited workflow gates
----------------------

The API persists a local workflow ledger alongside FSDR state. It refuses an
out-of-order submission with HTTP ``409`` and returns the unmet requirements.
This creates one auditable, resumable planned-switchover sequence:

#. ``inventory`` is accepted only in ``READY`` or ``PROTECTION_RESTORED``.
#. ``validate-switchover`` requires an inventory no older than one hour.
#. ``switchover`` additionally requires a successful validation for that exact
   inventory.
#. ``validate-post-switchover`` requires ``SERVICE_RESTORED`` and a successful
   switchover or failover as the latest successful workflow step.
#. ``reprotect`` requires ``SERVICE_RESTORED`` and a successful post-transition
   validation after that switchover or failover.

The dashboard also renders an explicit failover branch. It does not require a
fresh inventory or ``validate-switchover`` because the original primary may be
unavailable. The FSDR failover action itself is the recorded authorization for
the emergency promotion and its possible data loss; it does require a
persisted inventory. When that inventory is older than one hour it also
requires ``use_follower_annotations=true`` so the reachable follower marker is
confirmed before promotion.

Inspect the same gates used by submission automation with ``GET /v1/workflow``.
The read-only dashboard renders the planned stages, requirement LEDs and status
explanations from this durable record. Explicit ``resume`` remains a separate
recovery decision and is not advanced automatically.

Topology diagnosis
------------------

Before a first inventory or after adding a follower, run ``doctor``. It performs
only read operations and creates neither an inventory nor a DR cycle. The
result contains a separate check for every declared cluster, so missing inbound/
outbound CCR connections, unhealthy nodes, mismatched versions, missing roles,
enabled auto-follow and duplicate endpoints can be corrected together::

    /opt/oci-fsdr-opensearch/bin/fsdr-job.sh doctor

The command exits non-zero when the topology is not ready. It is safe to run
repeatedly and can be used as the preflight gate in deployment automation.

Pre-validation
--------------

``validate-switchover`` validates the green health of every declared cluster,
CCR aliases and roles, index replication markers, inventory freshness,
checkpoint/RPO gates and prerequisites for a planned switch. It is safe to call
repeatedly after a fresh inventory::

    api '{"command":"inventory"}'
    api '{"command":"validate-switchover"}'

Switchover
----------

The API ``switchover`` command executes by default. Its execution blocks writes on the
old primary, waits for final CCR checkpoints, stops followers on the target,
promotes the target by enabling writes, and records durable transition state::

    api '{"command":"switchover"}'

In a topology with more than one follower, both commands must select the
promotion target by OCI cluster OCID::

    api '{"command":"validate-switchover","target_cluster_ocid":"ocid1.opensearchcluster..."}'
    api '{"command":"switchover","target_cluster_ocid":"ocid1.opensearchcluster..."}'

The phase becomes ``SERVICE_RESTORED``. Application traffic/routing is an
external FSDR step and must only point to the promoted cluster after its own
validation.

Post-validation
---------------

``validate-post-switchover`` requires ``SERVICE_RESTORED``. It validates the
promoted primary, expected write blocks and protected-index document counts
before reverse protection starts::

    api '{"command":"validate-post-switchover"}'

Reverse protection
------------------

``reprotect`` preserves the promoted primary and rebuilds every recovery
member, including the former primary and any non-promoted followers, as its
follower. Their old copies are deleted and recreated as part of the reprotect
command. ``reprotect_parallelism`` controls
the number of CCR bootstraps started together; use ``1`` for the least pressure
on network, I/O and shards::

    api '{"command":"reprotect","reprotect_parallelism":1}'

The controller waits for each batch to reach its CCR checkpoint. Large indices
may take a long time; the API job and web console remain available during the
wait. On success the phase becomes ``PROTECTION_RESTORED``.

Failover
--------

Failover is for loss of the former primary. Starting the FSDR failover action
records authorization for its potential data loss; do not use it for a planned
role change. If the former primary is reachable, FSDR verifies its
identity and applies ``index.blocks.write=true`` to every protected index before
it promotes the target. If it is unreachable, failover records that fencing
could not be verified and continues under the FSDR emergency authorization::

    api '{"command":"failover"}'

If the saved inventory is older than one hour, include
``use_follower_annotations=true``. The API workflow gate requires this explicit
confirmation before it accepts the failover request. A plain ``failover`` job
also detects a compatible pending failover in durable state and resumes it
automatically; FSDR automation therefore never needs to construct a separate
``resume`` request::

    api '{"command":"failover","use_follower_annotations":true}'

With multiple followers, failover also requires the target OCI cluster OCID::

    api '{"command":"failover","target_cluster_ocid":"ocid1.opensearchcluster..."}'

Multi-follower topology
-----------------------

The Vault Secret may declare two or more OpenSearch clusters. The controller
assigns stable internal keys (``a``, ``b``, ``c`` and so on) from the discovered
topology; these keys are evidence labels only and never select a promotion
target. Keep the declared member set unchanged while a DR cycle is active.

For a topology with more than one follower, ``validate-switchover``,
``switchover`` and ``failover`` require ``target_cluster_ocid``. Validation
binds that target to the active cycle, and later requests cannot silently
retarget it. The initial safety policy requires every declared follower to be
reachable, green and represented by the protected inventory. A non-target
follower that is unavailable blocks the operation until an explicit, audited
exclusion workflow exists.

Inventory and marker requirements
---------------------------------

The inventory remains authoritative for CCR direction, index UUIDs and
checkpoints. Every protected leader and follower index must also have this
mapping metadata::

    PUT <index>/_mapping
    {
      "_meta": {
        "fsdr": {
          "replicate": true
        }
      }
    }

The controller rejects operations if marked indices and the discovered CCR
scope do not match exactly. This hybrid rule prevents an incomplete inventory
or an unmarked replicated index from silently entering a DR operation.

Status, history and resume
--------------------------

Use ``{"command":"status"}`` to retrieve durable state, or inspect a job by
``GET /v1/jobs/<id>`` and its human-readable log by
``GET /v1/jobs/<id>/output``. The final controller payload is independent
valid JSON at ``GET /v1/jobs/<id>/result``. A restarted API marks a running job as
``interrupted`` and never repeats it automatically. For an interrupted
switchover or failover, submit the command with ``"resume":true`` only after
reviewing the state and audit log. A failover resumed in ``SERVICE_RESTORED``
also retries former-primary write fencing when that cluster becomes reachable,
which remediates a transition recorded before the write-fence step existed.
