# Inventário Kubernetes restaurado na interface Proxmox

Em 6 de dezembro de 2026, a API do plugin devolvia zero aplicações em Castrum, Eveo e Apoint. A API Kubernetes estava pronta no namespace de rede dual stack e listava 153 Deployments, StatefulSets e DaemonSets. O plugin ainda chamava o K3s pela rede do host e a coleta tratava as falhas de leitura como inventário vazio.

O commit `5f9d4ce` usa o namespace dual stack e o kubeconfig do cluster ativo na coleta, na API de aplicações e na verificação do plugin, preservando o comando anterior para instalações sem esse namespace. Se uma lista de recursos obrigatória falhar, o gerador registra o erro no syslog e preserva o inventário anterior. O instalador atualiza o inventário antes da verificação.

O teste de regressão reproduziu a falha anterior e passou com a correção. O teste de inventário vazio também passou. Validação local adicional com `py_compile`, `shellcheck` e `git diff --check`.

Instalação sequencial por tarball do commit. A primeira tentativa em Eveo usou o instalador anterior e fez rollback quando a verificação encontrou o inventário vazio. O instalador corrigido foi usado para aplicar em Eveo e Apoint e executar a coleta antes da checagem. O `manage.sh verify` passou nos três hosts, com 156 aplicações no `/cluster/resources` e quatro nós Kubernetes Ready. Consultas reais à rota de descrição do CoreDNS passaram nos três. A validação foi feita pela API e pelos endpoints HTTP do plugin, sem teste visual em navegador ou alteração de workloads. O instalador recarregou o proxy e o daemon de API do Proxmox.

Entrega no [PR #24](https://github.com/sufficit/sufficit-proxmox-kubernetes/pull/24).
