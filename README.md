# sufficit-proxmox-kubernetes — Kubernetes na interface do Proxmox VE (POC)

Integra o K3s que roda no host PVE à própria UI do Proxmox (validado em
hosts PVE 9.1.x e 9.2.x, Debian 12/13). Consulta dos dados do
cluster + **ações declarativas** (`kubectl scale/rollout/delete pod`) no menu
de contexto — sem expor kubeconfig, tokens, shell do host ou edição livre de
YAML.

## O que o usuário vê

1. **Node → System (grade de serviços):** linha `k3s` —
   "Lightweight Kubernetes", estado, unit-state, Start habilitado.
   (k3s foi incluído em `startOnlyServices`: a UI não permite Stop,
   mesma proteção aplicada a pveproxy/pvedaemon/pve-cluster.)
2. **Node → aba "Kubernetes"** (entre System e Network): painel com
   serviço systemd, nó do cluster, pods de kube-system e contagem por
   namespace; atualiza a cada 30 s.
3. **Árvore de recursos (Server View e Folder View):** cada aplicação
   Kubernetes (`Deployment`/`StatefulSet`/`DaemonSet`/Pod solto) aparece como
   recurso `k8sapp` — mesma lista de VMs, LXCs e storages, ícone de navio,
   agrupado sob o **pseudo-host “Kubernetes”** no nível do datacenter (Server
   View), igual a um servidor PVE: o cluster inteiro num único lugar, sem vínculo
   com o host que publica o snapshot. Clicar no pseudo-host abre o
   `pveK8sClusterBrowser` (visão cluster-wide, somente leitura, com todas as
   aplicações e o resumo do nó); as ações continuam no menu/contexto de cada app.
   O nó real que serve a API (`/nodes/{node}/k8sapp`, kubectl local) viaja no
   campo `k8snode` do registro da árvore; os nós reais de cada workload aparecem
   na coluna Nodes do painel do pseudo-host e na coluna NODE dos pods da app. O pseudo-host não recebe menu de contexto
   de nó PVE nem console (guardas no dispatcher e no `openTreeConsole`).
   Clicar numa aplicação abre um painel que replica a interface do LXC: `Summary` (ícone `fa-book`, `StatusView` com barras, `Notes` Markdown e gráficos), `Console` (shell interativo no pod via termproxy/websocket, com seleção de pod/container, e logs somente leitura), `Resources` (containers), `Network` (Services), `DNS`, `Options` e `Task History` (somente as tasks PVE Start/Stop/Scale/Restart/Rollback/Pause/Resume/Delete pod desta aplicação), além de `K8s Events`, `Images` e `Volumes`. O histórico usa a mesma grade nativa do Proxmox, mas consulta `/nodes/{node}/k8sapp/{appid}/tasks`; não exibe tasks de outras aplicações, VMs, containers ou apenas do nó. O conteúdo vem da API própria `/nodes/{node}/k8sapp/{appid}` e do snapshot local, sem abrir shell do host.

**Notas e logs integrados:** as notas das aplicações são persistidas em `/var/lib/pve-manager/k8s/notes.json` (diretório de estado do próprio `pve-manager`, ao lado de `jobs/` e `pkgupdates/` — não em `/usr/share`, que é asset estático do pacote). Cada mutação de nota registra `k8sapp update notes <appid>` no cluster log. As ações Start/Stop/Scale/Restart/Rollback/Pause/Resume/Delete pod retornam um UPID PVE real (`fork_worker`), gravam a saída em `/var/log/pve/tasks` e aparecem em `Cluster → Tasks`, `Cluster → Log` e no `Task History` do nó.

**Task History por aplicação:** o UPID de cada ação carrega a identidade da app no campo `id` (`kube-system-coredns`), e o endpoint `/nodes/{node}/k8sapp/{appid}/tasks` lê os mesmos arquivos de task do PVE (`/var/log/pve/tasks/index`, `index.1` e a lista `active`) devolvendo **apenas** as tasks `k8s*` daquela aplicação. A aba do painel é a grade nativa `proxmoxNodeTasks` apontada para esse endpoint (com `preFilter: { source: 'all' }`, que inclui a task ainda em execução), preservando colunas, `Task Viewer`, download de log, paginação (`start`/`limit` + total) e os filtros de usuário/tipo/status/data. O endpoint nativo do nó só sabe filtrar por VMID — daí a rota dedicada.

4. **Menu de contexto da aplicação:** botão direito na app da árvore abre um `PVE.k8sapp.CmdMenu`, com a mesma aparência/estrutura de VM/CT (ícones Font Awesome, separadores, confirmações e itens desabilitados por capacidade e estado). Ações disponíveis: `Start` (restaura a última quantidade de réplicas), `Stop` (escala Deployment/StatefulSet para zero), `Restart` (rolling restart), `Scale replicas`, `Rollback`, `Pause rollout`, `Resume rollout`, `Pod logs` (janela somente leitura com seleção de pod/container), `Delete pod` (o controlador recria o pod), `Describe / YAML` (saída somente leitura) e `Rollout status`. DaemonSet não é escalável para zero, mas suporta rollout, logs, describe e exclusão de pod. **Feedback na árvore:** durante a ação o ícone do recurso ganha um spinner girando (`k8s-pending`), respeitando o que está acontecendo — Stop/Start/Restart/Rollback/Scale só devolvem o ícone (`running`/`stopped`/`degraded`) quando a árvore reflete o estado final (ou após a janela de segurança de 8 min); ações instantâneas giram o tempo mínimo. Implementado em `app-browser.js` (wrapper de `get_object_icon_class` + hook no `load` do `ResourceStore`), sem tocar no `pvemanagerlib.js`.
5. **Ações não destrutivas do host:** nenhuma opção usa console do PVE, migração, clone, backup ou exclusão do recurso PVE. Todas as mutações são limitadas ao namespace e workload encontrados em `apps.json`, exigem `Sys.Modify`, passam por validação/taint-mode e chamam somente o binário local `/usr/local/bin/k3s kubectl`.

## Datacenter → Kubernetes → Network

O submenu agora é uma visão **multi-nó por padrão**:

- **GET `/cluster/k8snet/network`** agrega o snapshot local ao estado publicado por cada nó no KV do pmxcfs. A grade mostra, por host, pod CIDR, service CIDR, interface Flannel, node IP, idade do snapshot e conflitos.
- `cluster.nodes_total`, `cluster.nodes_reporting` e `cluster.consistent` indicam cobertura e consistência. Divergência de `cluster-cidr`/`service-cidr` entre servidores k3s aparece como conflito, pois essas faixas são globais do cluster Kubernetes.
- O snapshot é publicado a cada 5 minutos (e logo após apply/rollback) por `/usr/local/sbin/k8snet-apply-node --publish`. Dados com mais de 10 minutos ficam `stale` e não entram na comparação de consistência.
- **PUT `/cluster/k8snet/network`** faz pre-flight em todos os nós alvo e, por padrão, aplica a configuração em todos os nós PVE. O campo opcional `nodes` (lista separada por vírgulas) restringe o alvo. `cluster-cidr`/`service-cidr` devem ser iguais nos servidores; `flannel-iface`/`node-ip` continuam específicos de cada host, então a UI só preenche os valores comuns e permite restringir o fan-out quando necessário.
- A rota per-node `/nodes/{node}/k8snet/network` usa o dispatcher `proxyto => node` e mantém a operação no host selecionado. A SDN permanece somente leitura nesta tela.

O Datacenter agora possui um grupo expansível **Kubernetes**, inicialmente com
um filho **Network**. A estrutura usa o mesmo mecanismo de submenu do SDN do
Proxmox: novos recursos podem ser adicionados futuramente referenciando
`groups: ['kubernetes']`.

O item **Network** é somente leitura para os objetos SDN e mostra:

- CIDR efetivo dos Pods e Services;
- backend e interface do Flannel;
- IP do nó e interfaces IPv4 do host;
- VNets SDN disponíveis neste nó, subnet, gateway, SNAT e estado;
- conflitos entre as faixas Kubernetes, interfaces locais e subnets SDN.

A API dedicada é `GET /cluster/k8snet/network`. A tela também oferece um
aplicador protegido por `Sys.Modify` para as flags `cluster-cidr`,
`service-cidr`, `flannel-iface` e `node-ip`. A alteração cria a task PVE
`k8snet`, preserva backup da unit do K3s, executa `daemon-reload` e reinicia o
serviço; se o nó não voltar a `Ready`, a configuração anterior é restaurada
automaticamente. Nenhuma alteração foi aplicada ao K3s durante a instalação
desta aba.

A configuração SDN nativa continua sendo administrada nas telas próprias do
Proxmox. Mantenha as VNets SDN fora das faixas usadas pelo Kubernetes
(`cluster-cidr`/`service-cidr` e as bridges de nó) — a aba Network destaca
qualquer conflito entre elas.

## Modelo de recursos

O K3s roda **direto no host** (decisão do projeto; sem VM/LXC dedicada). A
reserva de recursos continua lógica, dentro do Kubernetes
(`requests`/`limits` por container) — a integração não cria recurso PVE
fictício nem transforma Pod em VM. O que sobe para a árvore são as
**aplicações**, com `node='Kubernetes'` (pseudo-host do agrupamento),
`k8snode` = nó real que serve a API e `status` (`ok`/`degraded`) calculado a
partir das réplicas. As aplicações ficam em `Datacenter → Kubernetes` na
Server View e em “Kubernetes Applications” na Folder View.

Na Server View, expanda um host Proxmox para ver os pods (`k8spod`) que ele
executa. O plugin procura primeiro o nome exato do nó Kubernetes entre os
hosts cadastrados no Proxmox. Para nós com sufixo `-dualstack`, também procura
o host com sufixo `-cloud`, como `castrum-dualstack` → `castrum-cloud`. O nome
original continua no identificador do pod. Os pods de nós externos ficam
disponíveis em “Kubernetes Pods” na Folder View.

Se o agrupamento estiver vazio, confira `spec.nodeName` no Kubernetes e o
campo `node` do recurso `k8spod` em
`pvesh get /cluster/resources --output-format json`.
[Registro da correção e validação em produção](docs/activities/202612061529-k8s-pods-por-host.md).

| Arquivo | Papel |
|---|---|
| `patch_ui.py` | patches idempotentes: Services.pm (k3s), **Cluster.pm (tipo `k8sapp` em `/cluster/resources`)**, pvemanagerlib.js (aba, `typeDefaults`, `getTypeOrder`, `treeTypeToClass`, campo `k8sapp`, `startOnlyServices`) e index.html.tpl (script `app-browser.js`). Backups `*.bak-k8spoc`; reinicia `pvedaemon`/`pveproxy` só se ficaram velhos frente aos `.pm` |
| `gen-status.py` | gera `status.json` **e `apps.json`** (apps, réplicas, requests/limits agregados, pods) a partir do k3s local (históricos: ver `k8s-rrd-collect`); sem segredos; no host: `/usr/local/sbin/gen-k8s-status.py`, cron root a cada minuto |
| `k8s-rrd-collect` (+ `.service`/`.timer`) | histórico de CPU/memória/disco/rede em RRD que **cada nó PVE guarda sozinho** para todos os nós do k8s (kubelet local direto, demais pelo proxy do apiserver; `/var/lib/rrdcached/db/pve-k8s-1.0/<nó>/{node,app,pod}`), lido pelos endpoints `rrddata` com `PVE::RRD::create_rrd_data`. No host: `/usr/local/sbin/k8s-rrd-collect`, timer systemd a cada minuto, instalado pelo `patch_ui.py`. Histórico da mudança: `docs/activities/202611141640-node-local-rrd-history.md` |
| `app-browser.js` | widget `pveK8sAppBrowser` + `PVE.k8sapp.CmdMenu` — painel e menu de contexto da aplicação; janelas de escala, logs, describe e exclusão de pod |
| `index.html` | painel da aba do nó, servido em `/pve2/js/k8s/index.html` |
| `manage.sh` | `verify` (checagem completa, inclui a guarda do dispatcher e as 10 rotas de ação) e `uninstall` (rollback da UI) |
| `tests/` | suíte Playwright: menu de contexto e ações, pseudo-host Kubernetes, pods aninhados por host (`k8spod`) e reativação do Summary (login real, clique direito na árvore, dispatcher, estado dos 13 itens e navegação entre abas) — ver `tests/README.md` |

## Instalação (host PVE com k3s ativo)

```bash
python3 /root/k8s-ui/patch_ui.py          # aplica/reaplica patches, cria o
                                          # painel, instala cron + guard e
                                          # reinicia pvedaemon/pveproxy
bash /root/k8s-ui/manage.sh verify        # tudo verde?
```

O cron do `gen-k8s-status.py` (publica `apps.json`/`status.json` a cada
minuto) é instalado pelo próprio patcher — sem passo manual.

## Verificação e rollback

```bash
bash /root/k8s-ui/manage.sh verify      # tudo verde?
bash /root/k8s-ui/manage.sh update      # atualiza o deploy a partir da última release
bash /root/k8s-ui/manage.sh uninstall   # restaura originais, remove painel/cron/gerador
```

## Atualização a partir do repositório

`manage.sh update` (delega ao `host-update.sh`) troca o deploy do host pela
versão publicada no GitHub e **nunca deixa o host quebrado**:

1. baixa o tarball da **última release** (fallback: branch `main`) para um
   diretório novo em `/root/k8sui-update.*`;
2. preserva o que é do host — `tests-local/`, `backup-*/`, `*.kubeconfig`,
   `tests/node_modules`;
3. grava `.version` (release + hora UTC; o `verify` mostra essa versão);
4. troca os diretórios com um `mv` atômico, reexecuta `patch_ui.py` e roda
   `manage.sh verify`;
5. se o verify falhar, restaura o deploy anterior automaticamente
   (o anterior fica em `/root/k8s-ui.old-<timestamp>`; a tentativa que
   falhou fica em `/root/k8s-ui.failed-<timestamp>`).

Opções de ref: `--tag v1.0.0`, `--branch main`, `--tarball repo.tar.gz`
(offline). Não usa `git` no host — só `curl` + `tar`, o que já existe em
qualquer PVE.

**Em cluster PVE, rode `update`/`verify` de UM nó por vez.** O `user.cfg`
(compartilhado via pmxcfs) recebe as escritas do token efêmero do `verify`;
escritas concorrentes vindas de vários nós ao mesmo tempo podem exaurir os
buffers do corosync (`cpg_send_message failed: CS_ERR_TRY_AGAIN`) e travar o
cluster filesystem (processos em D-state, quórum particionado). Recuperação:
reinicie `corosync` nó a nó (sequencial), deixe o quório remontar 3/3 e então
`systemctl restart pve-cluster` em cada nó. Desde a v1.0.2 o token do verify
usa nome único por execução (`k8sui-verify-$$`), então execuções sequenciais
nunca colidem no `user.cfg`.

`uninstall` NÃO remove o K3s (`/usr/local/bin/k3s-uninstall.sh` faz isso).

## Reaplicar depois de upgrade do PVE

O `pve-manager` entrega `Services.pm`, `Cluster.pm`, `Nodes.pm`,
`pvemanagerlib.js` e `index.html.tpl` — um upgrade os sobrescreve. Desde o
guard isso é **automático**:

- `patch_ui.py` instala `/usr/local/sbin/k8s-ui-guard` + timer systemd
  (`k8s-ui-guard.timer`, a cada 30 min + 10 min após boot) + hook apt
  (`/etc/apt/apt.conf.d/99k8s-ui-guard`, `DPkg::Post-Invoke`).
- O guard confere os markers de integridade; se algum patch sumiu, reexecuta
  `python3 $K8SUI_DIR/patch_ui.py` (idempotente — reaplica patches, reinstala
  os arquivos nossos e reinicia `pvedaemon`/`pveproxy` se necessário) e roda
  `manage.sh verify` como health-check (uma retry de 10 s).
- **Falha visível:** se o reparo não passar no verify, o guard grava um
  alerta persistente (`/var/lib/pve-manager/k8s/alert-state`) que faz o
  `manage.sh verify` reportar FALHA em toda execução até o problema ser
  resolvido — a falha nunca fica só no log. Um e-mail sai na primeira
  falha (sem repetição) se houver relay externo configurado no postfix
  (`relayhost` em `/etc/postfix/main.cf`) e destinatário em
  `/etc/k8s-ui-guard-notify` (ou var `K8SUI_NOTIFY_MAIL`); sem relay o
  envio direto é recusado pelo Gmail (IPs sem PTR/autenticação), então o
  alerta fica apenas no estado persistente + log.
- O hook do apt nunca bloqueia nem falha a transação (`|| true`); qualquer
  falha fica em `/var/log/k8s-ui-guard.log` e a UI volta ao estado nativo.
- A pasta do deploy fica em `/var/lib/pve-manager/k8s/guard-src-dir`
  (gravada a cada execução do `patch_ui.py`); `K8SUI_DIR=... k8s-ui-guard`
  sobrepõe para testes.

Manual: `k8s-ui-guard -v` (mostra saída; sempre loga).

## Limitações e cuidados

- **Upgrade do `pve-manager`** sobrescreve `Services.pm`, `Cluster.pm`,
  `Nodes.pm`, `pvemanagerlib.js` e `index.html.tpl`: o guard reaplica
  automaticamente (hook apt + timer 30 min; detalhes acima). Se o guard
  falhar (anchors mudaram no PVE novo), a UI volta ao estado nativo e o
  reparo manual é `python3 $K8SUI_DIR/patch_ui.py`.
  Os backups `.bak-k8spoc` são da versão 9.2.11 — não restaurar em outra.
- **Hosts-fantasma (v4/v5):** pods de nós que existem NESTE PVE (`%pve_nodes`
  a partir de `get_nodelist`) sobem com `node=<host real>` e aninham na Server
  View; pods de nós gerenciados por OUTROS PVEs sobem com `node='Kubernetes'`.
  Nenhum host sintético (ex.: VMs desativadas do cluster) é materializado —
  nem com JS antigo em cache (registros remotos agrupam no pseudo-host já
  existente). O filtro da Server View esconde os pods remotos;
  a Folder View mostra o cluster inteiro na pasta "Kubernetes Pods".
- **Cache:** `patch_ui.py` acrescenta `k8spoc=<hash-do-código>` aos dois
  scripts da UI. Assim, após reaplicar, o navegador baixa automaticamente o
  dispatcher e o `PVE.k8sapp.CmdMenu` novos; Ctrl+F5 continua sendo útil para
  descartar uma sessão já aberta. O token anterior é removido no início de
  cada execução, senão a âncora do `index.html.tpl` não seria encontrada na
  segunda rodada e o patch abortaria antes de gravar o token novo.
- **Cache do iframe do painel (v1.0.7):** o painel da aba Kubernetes do nó é
  um iframe carregado com `src: '/pve2/js/k8s/index.html'`. Como o navegador
  versiona por URL, um deploy novo do painel continuava servindo a cópia
  antiga do cache até um Ctrl+F5 manual (o sintoma "não estou vendo os
  gráficos" reportado no eveo). O `patch_ui.py` agora injeta um token
  `?k8spoc=<sha256-12>` derivado do conteúdo real do `index.html` no `src`
  do iframe dentro do `pvemanagerlib.js`; o token muda a cada deploy e
  invalida o cache sozinho. A marca `K8SPOC_JS_VERSION` foi bumpada (v5→v6)
  para forçar também a recarga do próprio `pvemanagerlib.js` em hosts já
  patchados. O `manage.sh verify` passou a aceitar o token opcional no grep
  do iframe.
- **Layout do Summary:** a identidade da app (Kind, Namespace, Node) fica no
  `StatusView`, como no Summary do LXC. Não use um `component` solto entre o
  bloco `StatusView`/`Notes` e os gráficos: ele herda `minHeight: 360` do
  `defaults` do `itemcontainer` e empurra as notas para longe, deixando uma
  faixa vazia no meio do painel.
- **Restart pela grade de serviços** envia `reload` (padrão da UI para
  evitar disrupção); k3s não suporta reload — reinício real via
  Shell/SSH: `systemctl restart k3s`.
- Este modelo de integração serve para o modo HOST (lab/edge). Para
  produção, o produto final deve usar endpoint dedicado na API do PVE e
  clusters em VMs.

## Pods aninhados por host (tipo k8spod)

Cada pod do snapshot sobe em `/cluster/resources` como recurso `k8spod` com
`node=<host onde o pod roda>`:

- **Server View**: os pods aparecem DENTRO do host real correspondente (o
  filtro da view só deixa passar pods cujo host existe nesta instalação —
  no host local, os pods do próprio host). Pods de outros PVEs ficam fora.
- **Folder View**: pasta "Kubernetes Pods" com o cluster INTEIRO (inclui os
  pods de outros PVEs — publicados com node='Kubernetes', sem nunca
  materializar host-fantasma na Server View).
- Clique no pod: painel `pveK8sPodPanel` (Summary no mesmo formato do de um
  LXC/VM + **gráficos de CPU e memória do próprio pod** + Console do próprio
  pod). O Summary tem à esquerda o `StatusView` nativo (título com nome e
  uptime, namespace à direita, Status colorido, Ready, Node, Application,
  Restarts, barras de **CPU usage** e **Memory usage**, Pod IP e Host IP) e, no
  lugar das Notes, a grade **Containers** do próprio pod (nome, imagem, estado,
  pronto, restarts — vem de `apps.json`; snapshot antigo cai para a lista de
  imagens). Os gráficos usam os mesmos
  componentes nativos da aplicação (`proxmoxRRDChart` + seletor de período) e
  leem `GET /nodes/{node}/k8sapp/{appid}/pods/{pod}/rrddata`, alimentado por
  RRD do `k8s-rrd-collect` (1 amostra/minuto do kubelet, 1 dia em resolução de
  1 min e 1 mês em 30 min por pod; desde 2026-11-14). CPU é a fração do limite do pod (ou
  da capacidade do nó, se o pod não declara limite); memória mostra o limite
  efetivo como "Total". Arquivos de pods que somem são removidos após 2 dias — pod
  recriado tem nome novo e começa série nova. O endpoint rejeita pods que não
  pertencem à aplicação do caminho.
- Botão direito no pod: Console / Pod logs / Describe pod / View YAML /
  Delete pod (a validação de permissão do pod é a mesma do app).
- `describe?pod=<nome>` restringe o kubectl ao pod (validado contra o snapshot).
- Na aba **Kubernetes do nó PVE** (Server View → nó → Kubernetes), o card
  **Consumo dos pods — agregado neste nó** desenha gráficos de CPU e memória
  de TODOS os pods com `spec.nodeName == este host` (qualquer namespace,
  somados a cada amostra do kubelet), lendo o RRD do nó
  (`k8sapp/node/rrddata`, até 1 ano). O cabeçalho
  mostra o consumo atual contra a capacidade do nó e o número de pods
  considerados. Os gráficos nativos do PVE substituem o card antigo do
  `index.html` (que lia `node-history.json`, não mais gerado: fica oculto).

Salvo a rota de gráficos acima, tudo reusa os endpoints `/nodes/{node}/k8sapp/...`, com o
nó real viajando no campo `k8snode` do registro do pod.

## Instalação em outros hosts PVE do cluster k8s

A mesma integração roda em **cada host PVE que participa do K3s** — cada UI
mostra o cluster inteiro (apps + pods de todos os nós), com os pods locais
aninhados sob o próprio host. Já validado em hosts PVE 9.1.x e 9.2.x a
partir do mesmo repositório:

```bash
# 1. copie o repo para o host alvo (scp/git) e, na ORIGEM:
ssh root@<origem> 'tar czf - -C /root k8s-ui --exclude="*/backup-*"' > k8s-ui.tar.gz
scp -P <porta> k8s-ui.tar.gz root@<alvo>:/root/
# 2. no alvo:
cd /root && tar xzf k8s-ui.tar.gz
python3 /root/k8s-ui/patch_ui.py --dry-run   # pre-valida TODAS as ancoras sem alterar nada
python3 /root/k8s-ui/patch_ui.py             # aplica
bash /root/k8s-ui/manage.sh verify           # TUDO OK
```

Notas:

- `--dry-run` roda o patcher inteiro sobre um overlay em memória: escritas,
  cron, systemctl e installs viram no-ops e nada toca o disco. Serve para
  pré-validar em versões de PVE ainda não testadas antes de aplicar.
- O patcher aceita âncoras variantes por versão (já cobre 9.1.x e 9.2.x):
  se uma âncora não casa, ele tenta a variante seguinte e aborta sem
  alterar caso nenhuma case exatamente 1x.
- O cron do `gen-k8s-status.py` é instalado pelo próprio patcher com
  `--if-demand` (desde 2026-11-14): só regenera `apps.json`/`status.json`
  enquanto a UI está em uso (pedido de UI no `access.log` do pveproxy nos
  últimos 5 min) ou quando o snapshot passa de 30 min. Os históricos ficam no
  RRD do `k8s-rrd-collect`; `history.json`/`pod-history.json`/`node-history.json`
  são removidos.
- `manage.sh verify` trata `docker` como opcional (hosts sem Docker).
- Suite E2E: `PVE_URL`/`PVE_USER`/`PVE_PASSWORD`/`PVE_HOST` apontam para o
  host alvo; os testes não dependem mais de nomes fixos de pods/apps nem
  assumem cluster PVE de nó único.
