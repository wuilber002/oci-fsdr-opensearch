Validação OCI do laboratório multi-follower
===========================================

Este procedimento valida a topologia ``1:N`` em três clusters OpenSearch OCI
reais, sem tocar em produção. Execute-o somente em um conjunto de laboratório
com dados descartáveis, com o controller desta branch instalado em uma VM
executora separada.

Topologia de referência
-----------------------

Use três clusters com a mesma versão OpenSearch:

* ``a``: primary inicial;
* ``b``: follower que permanecerá follower durante a primeira promoção;
* ``c``: follower escolhido para promoção.

As letras são apenas nomes usados pelo relatório. O controlador descobre os
membros pelo OCID e determina os papéis observando CCR. A decisão de promoção
sempre usa o OCID de ``c``.

Pré-requisitos OCI
------------------

#. Crie um Secret Vault com uma entrada por cluster, usando o formato de
   ``secret.example.json``. Inclua as três credenciais de serviço.
#. Configure em cada cluster uma conexão **Inbound** para aceitar cada outro
   cluster e conexões **Outbound** para todos os demais clusters. Cada alias
   deve apontar para o OCID correto. Isso prepara a reversão de proteção sem
   alterar conexões durante uma recuperação.
#. Faça ``a`` liderar os índices de laboratório e configure cada índice como
   CCR follower de ``a`` em ``b`` e em ``c``. Todos os índices protegidos devem
   ter ``_meta.fsdr.replicate=true``.
#. Garanta que a Instance Principal da VM tenha as policies de
   ``docs/IAM.rst`` para o Secret, os compartments dos três clusters e o
   bucket de evidências, se usado.
#. Instale esta revisão em uma VM de laboratório. A instalação deve usar um
   diretório de estado novo, pois o conjunto de OCIDs difere de uma topologia
   anterior.

Pré-validação não destrutiva
----------------------------

Defina o OCID de ``c`` e execute::

    FSDR=/opt/oci-fsdr-opensearch/bin/fsdr-job.sh
    TARGET_C='<OCID_DE_C>'
    TARGET_PAYLOAD='{"target_cluster_ocid":"'"$TARGET_C"'"}'
    "$FSDR" inventory
    "$FSDR" validate-switchover "$TARGET_PAYLOAD"

Critérios de aprovação:

* o inventário mostra ``a`` como primary e ``b``/``c`` como followers;
* cada índice protegido aparece uma vez por follower, com UUID e checkpoint;
* o dashboard mostra três painéis, lag individual e ``c`` como target do ciclo;
* uma validação sem ``target_cluster_ocid`` é rejeitada;
* apontar ``target_cluster_ocid`` para ``a`` ou um OCID externo é rejeitado;
* tornar ``b`` amarelo ou indisponível faz a validação de ``c`` ser rejeitada.

Planned switchover controlado
-----------------------------

Pause os escritores do laboratório e execute::

    "$FSDR" switchover "$TARGET_PAYLOAD"
    "$FSDR" validate-post-switchover
    "$FSDR" reprotect '{"reprotect_parallelism":1}'

Valide que apenas ``c`` está gravável após o switchover; ``a`` e ``b`` devem
permanecer com bloqueio de escrita até o reprotect. Ao término, ambos devem ser
followers de ``c``, todos os checkpoints devem convergir e o estado deve ser
``PROTECTION_RESTORED``. O histórico deve ter um único cycle ID, target OCID e
progresso separado por recovery member.

Retomada de reprotect
---------------------

Repita a promoção em um ambiente descartável e interrompa o processo durante a
reconstrução de um recovery member. Execute novamente o mesmo ``reprotect``.
O controller deve manter os itens já concluídos, não criar um segundo CCR para
um índice e finalizar a reconstrução de ``a`` e ``b`` a partir de ``c``.

Emergency failover controlado
-----------------------------

Em uma nova preparação de laboratório, simule indisponibilidade de ``a`` sem
remover ``b`` ou ``c``. Execute::

    "$FSDR" failover "$TARGET_PAYLOAD"
    "$FSDR" validate-post-switchover
    "$FSDR" reprotect '{"reprotect_parallelism":1}'

O failover deve registrar a autorização FSDR e o fencing não verificado do
primary indisponível, promover apenas ``c`` e restaurar a proteção de todos os
membros quando ``a`` voltar. Se ``b`` também estiver indisponível, a operação
precisa ser rejeitada pela política conservadora atual.

Evidências a reter
------------------

Guarde o cycle ID, ``state.json``, o histórico de jobs, os logs categorizados e
os bundles do Object Storage. Registre os OCIDs usados, a versão OpenSearch,
a matriz de aliases e o resultado de cada critério acima antes de aprovar o
merge desta branch.
