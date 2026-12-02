# Esteira de acessos da Nimbus

Uma API que recebe pedidos de admissão e desligamento escritos em português pelo RH e os transforma exatamente nos acessos previstos na política. Cada acesso é criado uma única vez, nos quatro sistemas em paralelo, e o que é sensível só entra com a aprovação do gestor.

A solução é feita com Google ADK 2 (`google-adk==2.15.1`) e Gemini. A ideia central é dividir o trabalho:

- **o modelo lê o pedido;**
- **a política decide o acesso;**
- **o código garante que ele aconteça uma vez só.**

O enunciado original do desafio está em [devfullcycle/mba-ia-desafio-esteira-de-acessos](https://github.com/devfullcycle/mba-ia-desafio-esteira-de-acessos).

## Arquitetura

```
                       ┌──────────── API FastAPI (esteira/api.py) ────────────┐
 RH / gestor ── HTTP ──▶ POST /pedidos · POST /respostas · GET /pedidos · /trilha │
                       └───────────────┬──────────────────────────────────────┘
                                       │ Runner + App do ADK, uma sessão por pedido
                                       ▼ (SqliteSessionService em var/esteira.db)
 START → preparar_entrada → extrator (LlmAgent + MCP) → validar_pedido (código + MCP)
 validar_pedido ─ faltando ────→ perguntar_rh (RequestInput) → incorporar_resposta → extrator
                ─ admissao ────→ calcular_acessos → ┬ prov_email ─────────────────────────┐
                                                    ├ prov_github ────────────────────────┤
                                                    ├ prov_chat ──────────────────────────┼→ juntar_admissao (JoinNode) → concluir_admissao
                                                    ├ prov_nuvem ─────────────────────────┤
                                                    └ aprovar_sensiveis (RequestInput) → prov_sensiveis ┘
                ─ desligamento → planejar_revogacao → ┬ rev_email  ┐
                                                      ├ rev_github ├→ juntar_desligamento (JoinNode) → concluir_desligamento
                                                      ├ rev_chat   │
                                                      └ rev_nuvem  ┘
```

O grafo é montado em `criar_workflow()` (`esteira/workflow.py`). O `App` do ADK recebe o workflow como raiz e o `AuditoriaPlugin` (`criar_app()`).

### Nós e agente

| Nó | Tipo | O que faz e por quê |
|---|---|---|
| `preparar_entrada` | código | Guarda o texto original no state e monta a entrada do agente. |
| `extrator` | **LlmAgent** com `output_schema=PedidoExtraido` e as tools MCP do diretório (`esteira/agente.py`) | É o único nó não determinístico. Ele converte o texto livre em `tipo`, `pessoa`, `time`, `cargo` e `nivel`. Consulta o diretório pelo MCP para normalizar nomes em ids (por exemplo "engenheira plena" → `engenheiro-de-software`/`pleno`). A instrução manda devolver `null` em vez de inventar. Temperatura 0 e `RetryConfig` próprio para a cota e instabilidade do Gemini. |
| `validar_pedido` | código + cliente MCP (`esteira/diretorio.py`) | Reconfere no diretório tudo o que o agente devolveu: time, cargo, nível e, no desligamento, se a pessoa é colaboradora ativa. Se falta algo ou algo não existe, roteia para `faltando` com a pergunta. Se está tudo certo, grava o pedido estruturado, gera o e-mail (regra 3) e roteia por `admissao` ou `desligamento`. O modelo nunca é a última palavra. |
| `perguntar_rh` | código com `RequestInput` | Pausa o pedido (`dado_faltante`) até o RH responder. A resposta vira a saída do nó. |
| `incorporar_resposta` | código | Junta as perguntas e respostas ao texto original e devolve ao `extrator`, fechando o laço até o pedido ficar completo e válido. |
| `calcular_acessos` | código | Aplica a política (`esteira/politica.py`) e separa os sensíveis. |
| `prov_email`, `prov_github`, `prov_chat`, `prov_nuvem` | código, ramos paralelos com `RetryConfig` | Criam os acessos **não sensíveis**, cada um no seu sistema. |
| `aprovar_sensiveis` → `prov_sensiveis` | código com `RequestInput` | Ramo irmão dos quatro acima. Pausa só a si mesmo até o gestor do time decidir; aprovado cria os sensíveis, recusado conclui sem eles. Se o perfil não tem sensíveis, segue sem pausar. |
| `juntar_admissao` / `juntar_desligamento` | `JoinNode` | Só disparam quando todos os ramos terminaram. |
| `planejar_revogacao` | código (só leituras) | Fotografa os acessos atuais da pessoa nos quatro sistemas, varrendo todos os times e canais que aparecem na política. |
| `rev_email`, `rev_github`, `rev_chat`, `rev_nuvem` | código, ramos paralelos com `RetryConfig` | Revogam tudo, inclusive os sensíveis, tocando apenas no e-mail da pessoa. |
| `concluir_*` | código | Marcam o pedido como concluído e registram o resumo na trilha. |

### Por que esse desenho

- **Validação em dois níveis.** O agente consulta o diretório para entender o texto. O código reconsulta para decidir, então um time inventado pelo modelo vira pergunta ao RH, nunca acesso.
- **Laço de perguntas dentro do grafo** (`validar_pedido → perguntar_rh → incorporar_resposta → extrator`). Cada resposta do RH reabre a interpretação com todo o contexto, e nada é criado antes de `validar_pedido` aprovar.
- **Aprovação como ramo paralelo.** No ADK, um nó que pede resposta humana pausa só o próprio ramo. Por isso os quatro sistemas recebem os não sensíveis enquanto a decisão não chega, e o `JoinNode` segura a conclusão até ela chegar.
- **Persistência.** Sessão (eventos e state do workflow) em `var/esteira.db` e trilha em `var/esteira-trilha.db`, ambas em SQLite. A retomada depois de reiniciar a API reconstrói o workflow a partir dos eventos gravados.

## Garantias

### 1. Quem decide acesso é a política

- `esteira/politica.py`:
  - `calcular_acessos(time, nivel)` soma `todos` + `por_time[time]` + `por_nivel[nivel]` lidos de `dados/politica.json`;
  - `separar_sensiveis()` aplica o bloco `sensiveis`.
- `esteira/workflow.py`, nó `calcular_acessos`: é o único lugar que monta a lista e a grava em `state["plano_admissao"]`. Os nós `prov_*` só leem esse plano.
- **Por que não depende do modelo:**
  - O `PedidoExtraido` (`esteira/agente.py`) só tem tipo, pessoa, time, cargo e nível; não existe campo de acesso para o modelo preencher.
  - O time e o nível usados pela política passaram antes pela reconferência em código no diretório (`validar_pedido`).
  - Nada é importado de `nimbus/`.

### 2. Nada sensível sem o gestor

- `esteira/workflow.py`, nó `aprovar_sensiveis`:
  - faz `yield RequestInput(...)` com `payload` `{tipo: "aprovacao", gestor, acessos}`;
  - o gestor vem de `consultar_time` no diretório, via `validar_pedido`.
- `prov_sensiveis` só chama os sistemas quando `aprovado is True`. Com `False`, conclui sem erro e registra `sensiveis_nao_criados`.
- Os ramos `prov_*` seguem em paralelo e criam os não sensíveis enquanto a pendência existe.
- `esteira/api.py`:
  - `Esteira.pendencia()` acha o `adk_request_input` sem resposta nos eventos da sessão;
  - `Esteira.responder()` devolve `409` se o `pendencia_id` não for a pendência aberta (inclusive uma já respondida) e retoma o workflow enviando um `FunctionResponse` para a chamada pendente.
- **Sobrevive ao reinício:** as sessões ficam no `SqliteSessionService` (`Esteira.__init__`). Uma nova instância da API encontra a pendência nos eventos gravados e retoma de onde parou; os ramos já concluídos não são reexecutados.
- **Por que não depende do modelo:** a marcação de sensível vem de `politica.json` e a pausa é um nó de código. O modelo nem participa desse trecho.

### 3. Cada acesso acontece uma vez só

- `esteira/sistemas.py`: cada operação pode ser repetida sem duplicar.

  | Sistema | Operação | Como evita duplicar |
  |---|---|---|
  | e-mail | `criar_email` | `409` conta como "já existia" |
  | GitHub | `adicionar_github` | `PUT` idempotente |
  | chat | `adicionar_chat` | lê o canal antes e envia `Idempotency-Key` determinística (`pedido:canal:email`) |
  | nuvem | `atribuir_nuvem` | não tem chave de idempotência, então lê `GET /nuvem/papeis?email=` antes de cada `POST` e só cria se o papel não está lá |

  O caso da nuvem cobre o `grava_e_falha`: a tentativa seguinte enxerga a atribuição gravada e não cria outra. Na revogação, `404` conta como "já removido".
- `Sistemas._chamar` converte `5xx`, `429`, timeout e erro de conexão em `ErroTransitorio`.
- `esteira/workflow.py`, `RETRY_SISTEMAS`: `RetryConfig` do ADK (até 12 tentativas, backoff exponencial de 0,5 s a 4 s, só para `ErroTransitorio`), presa em cada nó `prov_*`, `rev_*` e `planejar_revogacao`. Como toda operação é idempotente, repetir o nó inteiro não gera chamada com efeito `duplicado`.
- **Por que não depende do modelo:** é só código HTTP determinístico, que nunca "cria o repetido e limpa depois".

### 4. Os quatro sistemas em paralelo

- `esteira/workflow.py`, `criar_workflow()`:
  - a aresta `(calcular_acessos, (prov_email, prov_github, prov_chat, prov_nuvem, aprovar_sensiveis))` faz o fan-out;
  - `juntar_admissao = JoinNode(...)` faz a junção;
  - o desligamento repete o padrão com `rev_*` e `juntar_desligamento`.
- O ADK executa cada destino do fan-out numa task asyncio própria. Dentro de cada ramo, os vários itens do mesmo sistema também vão juntos (`em_paralelo`, em `esteira/sistemas.py`).
- O pedido só conclui quando o `JoinNode` recebe todos os predecessores.
- **Por que não depende do modelo:** é a forma do grafo.

### 5. Desligamento não deixa sobra

- `esteira/politica.py`, `universo_revogacao()`: todos os times do GitHub e canais citados em qualquer bloco da política, inclusive os sensíveis.
- `esteira/workflow.py`:
  - `planejar_revogacao` registra o que a pessoa tem;
  - `rev_github` e `rev_chat` removem a pessoa de todos os times e canais do universo (`DELETE` idempotente, só no e-mail dela);
  - `rev_nuvem` relê as atribuições do e-mail a cada tentativa e remove cada id;
  - `rev_email` aceita `404`.
- Todos os nós têm `RETRY_SISTEMAS`, então o fluxo insiste até concluir mesmo com um sistema fora do ar.
- `validar_pedido` só aceita desligar quem o diretório (via MCP) mostra como colaborador ativo, e usa o e-mail que vem de lá.
- **Por que não depende do modelo:** o alvo é o e-mail do diretório e o universo vem da política. Outra pessoa nunca é tocada.

### Trilha de auditoria

`GET /pedidos/{id}/trilha` lê de `esteira/auditoria.py`, um SQLite em disco que continua disponível depois de reiniciar a API. A trilha traz, em ordem:

- `pedido_recebido`;
- `pedido_extraido_pelo_agente` e `pedido_estruturado`;
- `validacao_diretorio`;
- `pergunta_ao_rh` e `resposta_do_rh`;
- `acessos_calculados_pela_politica`;
- `aprovacao_solicitada` e `decisao_gestor`;
- `chamada_sistema`, uma por tentativa HTTP, com sistema, método, caminho, status e resultado;
- `pedido_concluido`.

O `AuditoriaPlugin` (hooks `on_event_callback` e `after_tool_callback`) acrescenta as pausas (`pausa_resposta_humana`), as saídas dos nós e as consultas MCP feitas pelo agente (`consulta_diretorio_agente`).

### Limitações do ADK encontradas e como contornei

- **Sem callback por nó no plugin.** O `BasePlugin` não tem hook antes ou depois de nó de workflow. A trilha usa `on_event_callback`, e os nós registram explicitamente o que importa.
- **A saída do agente não chega ao plugin como saída de nó.** O `validar_pedido` registra o pedido extraído e o pedido estruturado direto na trilha.
- **Trava do SQLite.** O `SqliteSessionService` usa aiosqlite no mesmo processo. Gravar a trilha no mesmo arquivo travava (`database is locked`), por isso a trilha fica em outro arquivo (`CAMINHO_TRILHA` em `esteira/config.py`).
- **Retomada fora do `adk web`.** A resposta humana é um `FunctionResponse` com `name="adk_request_input"` e o `id` da pausa (`Esteira.responder`). O Runner descobre a invocação pela chamada pendente, sem precisar de `invocation_id`.

## Como rodar

### Pré-requisitos

- Python 3.12+ e [uv](https://docs.astral.sh/uv/).
- Uma chave do Google AI Studio: <https://aistudio.google.com/apikey>.

### Variáveis do `.env`

```bash
cp .env.example .env   # e preencha GOOGLE_API_KEY
```

| Variável | Padrão | Para quê |
|---|---|---|
| `GOOGLE_API_KEY` | (obrigatória) | Chave do Google AI Studio |
| `GOOGLE_GENAI_USE_VERTEXAI` | `FALSE` | Usa a API do AI Studio, não a Vertex |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Modelo do agente extrator; troque para validar com outro modelo e poupar cota |
| `NIMBUS_SISTEMAS_URL` | `http://localhost:8100` | Sistemas simulados |
| `NIMBUS_DIRETORIO_URL` | `http://localhost:8765/mcp` | Diretório (MCP) |
| `ESTEIRA_DB` | `var/esteira.db` | Sessões do ADK; a trilha fica ao lado, em `var/esteira-trilha.db` |

### Subir tudo

Use três terminais, todos na raiz do projeto:

```bash
uv sync
uv run nimbus-sistemas     # terminal 1: sistemas simulados em http://localhost:8100
uv run nimbus-diretorio    # terminal 2: diretório MCP em http://localhost:8765/mcp
uv run esteira-api         # terminal 3: a API da esteira em http://localhost:8000
```

Para reiniciar a API, use Ctrl+C e rode `uv run esteira-api` de novo. Os pedidos pausados continuam de onde pararam. Para começar do zero, apague `var/esteira*.db*` com a API parada.

### Exemplo

```bash
curl -s -X POST localhost:8000/pedidos -H 'content-type: application/json' \
  -d '{"texto": "Admissão da Beatriz Nunes, engenheira de software sênior no time de Plataforma, entra dia 01/04."}'
# → 201 {"pedido_id": "...", "situacao": "aguardando_resposta",
#        "pendencia": {"id": "...", "tipo": "aprovacao", "gestor": {"nome": "Sofia Arantes", ...}, "acessos": [...]}, ...}

curl -s -X POST localhost:8000/pedidos/<pedido_id>/respostas -H 'content-type: application/json' \
  -d '{"pendencia_id": "<id>", "resposta": {"aprovado": false}}'

curl -s localhost:8000/pedidos/<pedido_id>/trilha
uv run nimbus-verificar --pessoa beatriz.nunes@nimbus.dev --time plataforma --cargo engenheiro-de-software --nivel senior --sem-sensiveis
```
