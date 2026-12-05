Multi-follower implementation plan
==================================

Status: implementation in progress on branch ``feature/multi-follower-topology``.

Implemented baseline
--------------------

The controller now discovers two or more clusters, assigns stable ``a``…``z``
keys, preserves the legacy two-cluster command form, and requires a target
cluster OCID when more than one follower is eligible. Planned switchover and
emergency failover persist the selected target and rebuild the complete
recovery-member fan-out during ``reprotect``. The failover action itself is
recorded as FSDR authorization; legacy attestation fields remain parseable for
compatibility only.

The migration and installer guidance are complete. Final approval still requires
the OCI three-cluster lab procedure in ``docs/MULTI_FOLLOWER_LAB.rst`` to be
executed with valid laboratory credentials before merge.

Pre-lab hardening
-----------------

The branch includes a read-only ``doctor`` command that verifies all declared
members and every required directed CCR alias without opening a DR cycle. OCI
Object Storage manifests also contain the schema, observed active/follower set,
configured OCID-to-key map and frozen recovery transition context, alongside
their existing artifact hashes. These controls are testable with the current
two-cluster environment; only fan-out behavior against OCI remains pending.

Objective
---------

Evolve the controller from one fixed active/passive pair into a topology with
one writable primary and one or more CCR followers, while retaining full
compatibility with the existing one-primary/one-follower (``1:1``) deployment.
The controller must keep one coherent DR cycle, independently of how many
followers are present.

Accepted design decisions
-------------------------

Cluster identity
~~~~~~~~~~~~~~~~

* Each configured cluster receives an immutable short key: ``a``, ``b``,
  ``c``, ``d`` and so on. The key is an internal identity only; it never
  means primary or follower.
* The OCI OpenSearch cluster OCID is the immutable external identity. Names,
  endpoints and observed roles may change independently of it.
* Inventory determines the current primary and the follower set. After a
  promotion, the keys do not change: for example, ``c`` can become primary
  and ``a``/``b`` can become followers.

Promotion target and compatibility
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

* ``validate-switchover``, ``switchover`` and ``failover`` accept
  ``target_cluster_ocid``.
* In a ``1:N`` topology, a target OCID is mandatory. The controller rejects
  an omitted, unknown, primary, unreachable or ineligible target.
* In a ``1:1`` topology, omitting the target remains supported for existing
  automation. When supplied, it must identify the sole follower.
* The target is persisted at DR-cycle creation and cannot change on resume.
  Every destructive action records the source, selected target and affected
  remaining followers.

FSDR authorization
~~~~~~~~~~~~~~~~~~

* A request issued by the FSDR workflow is the operational authorization for
  the selected action. The external payload no longer needs decorative
  ``source_fenced`` and ``accept_data_loss`` flags that are always true.
* For compatibility, the API may accept legacy flags during migration but must
  not require them for FSDR-originated failover.
* The controller still enforces technical anti-split-brain protection: if the
  old primary responds, it blocks writes itself before promotion. If it is
  unreachable, the persisted cycle records that fencing could not be
  verified, that emergency authorization came from FSDR, and that data loss
  was accepted by initiating the emergency action.

Target topology
---------------

.. code-block:: text

    Before promotion

      a (primary, writable) ──CCR──> b (follower)
                            └─CCR──> c (follower)
                            └─CCR──> d (follower)

    Promote c

      c (primary, writable) ──CCR──> a (rebuilt follower)
                            ├─CCR──> b (rebuilt follower)
                            └─CCR──> d (rebuilt follower)

CCR is a directed fan-out. Bidirectional active/active replication is outside
scope. A promoted target is the only writable cluster. Every other protected
cluster must be write-blocked until it is reconstructed as a follower.

Proposed command interface
--------------------------

The API and ``fsdr-job.sh`` retain the present command names. Target selection
is JSON input so the workflow can pass the OCI OCID directly::

    fsdr-job.sh validate-switchover \
      '{"target_cluster_ocid":"ocid1.opensearchcluster.oc1..."}'
    fsdr-job.sh switchover \
      '{"target_cluster_ocid":"ocid1.opensearchcluster.oc1..."}'
    fsdr-job.sh failover \
      '{"target_cluster_ocid":"ocid1.opensearchcluster.oc1..."}'

For ``1:1``, the current commands without payload remain valid. ``reprotect``
uses the target frozen in the active DR cycle and therefore needs no target
argument.

Recovery behavior
-----------------

Planned switchover
~~~~~~~~~~~~~~~~~~

#. Inventory records leader/follower evidence for every protected index on
   every follower.
#. Validate switchover validates the explicitly selected target, reverse CCR
   connectivity, UUIDs, markers, health and RPO. It also reports the state of
   every non-target follower.
#. Switchover blocks writes on the current primary, waits for final CCR sync
   only on the selected target, stops CCR there and enables writes there.
#. The selected target becomes the sole primary. The previous primary and all
   remaining followers are treated as recovery members pending rebuild.
#. Post-switchover validates the promoted target and confirms every recovery
   member is protected from unintended writes.
#. Reprotect recreates a directed CCR relation from the new primary to each
   intended follower. It saves durable progress per follower and per index,
   permitting a safe resume after interruption.

Emergency failover
~~~~~~~~~~~~~~~~~~

#. FSDR submits failover with its chosen target OCID; this starts an emergency
   DR cycle and records the authorization and data-loss acceptance.
#. The controller attempts to fence the former primary if it can reach it.
   Otherwise it records the unverified fencing condition and proceeds only as
   an authorized emergency flow.
#. The selected follower is promoted. Its recorded checkpoint/RPO is retained
   as evidence for the failover decision.
#. Reprotect follows the same fan-out reconstruction model as planned
   switchover once service is restored.

Implementation phases
---------------------

1. **Stable cluster registry and backward-compatible configuration**

   Introduce a versioned ``clusters[]`` schema with key, OCID, display name,
   endpoint, credentials and remote aliases. Read legacy ``a``/``b`` input and
   normalize it into the registry so existing installations and secrets remain
   operational. Add state migration and rollback-safe schema versioning.

2. **Read-only discovery, inventory and dashboard**

   Replace pair-only discovery with a graph keyed by cluster OCID. Persist a
   per-index relation from one leader to every follower, including UUID,
   replication status, checkpoints, lag, marker scope and observation time.
   Render the observed primary first and each follower independently. This
   phase changes no recovery action.

3. **Cycle model and command admission**

   Persist the chosen ``target_cluster_ocid``, source OCID, follower set,
   excluded/recovery-member set and authorization evidence in the DR cycle.
   Add target resolution and eligibility checks. Preserve omitted-target
   behavior only where exactly one follower exists. Convert legacy failover
   flags to recorded compatibility metadata while treating FSDR invocation as
   authorization.

4. **Targeted promotion**

   Generalize validation, fencing, final synchronization, CCR stop and write
   enablement from a pair to source/target/member collections. Every action
   must be idempotent and resumable, and must assert that only the promoted
   target is writable.

5. **Fan-out reprotection**

   Rebuild every declared recovery member from the new primary. Store
   per-follower/per-index steps, failures and retries. Keep cluster-level and
   index-level concurrency bounded independently. A resume must never create
   two live CCR directions for one protected index.

6. **Operational surfaces**

   Update dashboard paths, history, Object Storage evidence, logs, API
   responses, CLI help, IAM documentation, installer examples and generated
   configuration. The dashboard must show which follower was selected and the
   reprotect progress of every member.

7. **Lab, tests and migration validation**

   Add a three-cluster lab and tests for ``1:1`` compatibility, ``1:N``
   discovery, explicit target enforcement, target rejection, source loss,
   non-target loss, partial reprotect, resume and state migration. Run the
   existing test suite unchanged for the legacy topology.

Initial production policy
-------------------------

The initial multi-follower policy is intentionally conservative:

* Every declared follower must be reachable, healthy and represented in a
  complete inventory before either a planned switchover or failover starts.
  A failed non-target follower rejects the action; it is not silently
  excluded.
* The selected target must meet the configured RPO independently of the other
  followers.
* ``PROTECTION_RESTORED`` requires every declared recovery member to be
  rebuilt and synchronized. There is no implicit degraded-protection success
  state.
* A future explicit FSDR action may add audited follower exclusion. It must
  change the declared protected set before a new recovery cycle starts.

Acceptance criteria
-------------------

The refactor is complete only when:

* the current two-cluster commands work without payload changes;
* a multi-follower operation cannot proceed without an explicit target OCID;
* discovery order, display name and cluster key never select a target;
* each follower has independent health, lag and write-state evidence;
* an emergency request has durable FSDR authorization evidence without
  requiring permanently true client flags;
* no execution can leave more than one writable protected cluster; and
* interrupted fan-out reprotection is auditable and safely resumable.
