"""Workflow da esteira de acessos: grafo de nós do Google ADK.

    START → preparar_entrada → extrator (agente + MCP) → validar_pedido (código + MCP)
    validar_pedido ─ faltando ────→ perguntar_rh (pausa) → incorporar_resposta → extrator
                   ─ admissao ────→ calcular_acessos → ┬ prov_email ──────────────────────────┐
                                                       ├ prov_github ─────────────────────────┤
                                                       ├ prov_chat ───────────────────────────┼→ juntar_admissao → concluir_admissao
                                                       ├ prov_nuvem ──────────────────────────┤
                                                       └ aprovar_sensiveis (pausa) → prov_sensiveis ┘
                   ─ desligamento → planejar_revogacao → ┬ rev_email  ┐
                                                         ├ rev_github ├→ juntar_desligamento → concluir_desligamento
                                                         ├ rev_chat   │
                                                         └ rev_nuvem  ┘

Só o nó `extrator` usa modelo. A política, a validação, o provisionamento e a
revogação são nós de código.
"""

from typing import Any

from google.adk import Context, Event, Workflow
from google.adk.apps import App
from google.adk.events import RequestInput
from google.adk.workflow import JoinNode, RetryConfig, node
from pydantic import BaseModel

from esteira import auditoria
from esteira.agente import PedidoExtraido, criar_agente_extrator
from esteira.config import APP_NOME
from esteira.diretorio import abrir_diretorio, casar_cargo, casar_nivel
from esteira.identidade import gerar_email
from esteira.politica import Acessos, calcular_acessos as aplicar_politica, separar_sensiveis, universo_revogacao
from esteira.sistemas import ErroTransitorio, Sistemas, em_paralelo

# Política de repetição dos nós que falam com os sistemas (Garantia 3).
# Só falhas transitórias são repetidas; toda operação é idempotente, então
# repetir o nó inteiro não cria nada duas vezes.
RETRY_SISTEMAS = RetryConfig(
    max_attempts=12,
    initial_delay=0.5,
    max_delay=4.0,
    backoff_factor=2.0,
    jitter=0.2,
    exceptions=[ErroTransitorio],
)


class RespostaRH(BaseModel):
    texto: str


class DecisaoGestor(BaseModel):
    aprovado: bool


def _pedido_id(ctx: Context) -> str:
    return ctx.session.id


def _sistemas(ctx: Context) -> Sistemas:
    return Sistemas(_pedido_id(ctx), ctx.state["pedido"]["email"])


# Entrada e interpretação


@node(name="preparar_entrada")
def preparar_entrada(ctx: Context, node_input: str) -> str:
    ctx.state["texto_original"] = node_input
    ctx.state["conversa"] = []
    return f"Pedido do RH:\n{node_input}"


@node(name="validar_pedido")
async def validar_pedido(ctx: Context, node_input: PedidoExtraido):
    """Reconfere no diretório (via MCP) tudo o que o agente extraiu.

    Nada é criado antes de este nó aprovar o pedido. Faltou dado ou o dado não
    existe no diretório: roteia para `faltando`, com a pergunta para o RH.
    """
    pedido_id = _pedido_id(ctx)
    extraido = node_input.model_dump()
    auditoria.registrar(pedido_id, "pedido_extraido_pelo_agente", extraido)
    ctx.state["pedido_parcial"] = {k: v for k, v in extraido.items() if v is not None}

    problemas: list[str] = []
    pessoa = (extraido.get("pessoa") or "").strip()
    tipo = extraido.get("tipo")

    async with abrir_diretorio() as diretorio:
        if tipo not in ("admissao", "desligamento"):
            problemas.append("O pedido é de admissão ou de desligamento?")
        if not pessoa:
            problemas.append("Qual é o nome completo da pessoa?")

        if tipo == "desligamento" and pessoa:
            colaborador = await diretorio.consultar_colaborador(pessoa)
            if colaborador is None or colaborador.get("situacao") != "ativo":
                problemas.append(f"Não encontrei '{pessoa}' entre os colaboradores ativos. Qual é o nome completo ou o e-mail?")
            else:
                pedido = {"tipo": "desligamento", "pessoa": colaborador["nome"], "email": colaborador["email"]}

        if tipo == "admissao":
            alvo = f" de {pessoa}" if pessoa else ""
            time = cargo = nivel = gestor = None
            if not extraido.get("time"):
                problemas.append(f"Qual é o time{alvo}?")
            else:
                achado = await diretorio.consultar_time(extraido["time"])
                if achado is None:
                    times = ", ".join(t["nome"] for t in await diretorio.listar_times())
                    problemas.append(f"O time '{extraido['time']}' não existe no diretório. Qual é o time{alvo}? Times válidos: {times}.")
                else:
                    time, gestor = achado["id"], achado["gestor"]
            cargos, niveis = await diretorio.listar_cargos()
            if not extraido.get("cargo"):
                problemas.append(f"Qual é o cargo{alvo}?")
            else:
                cargo = casar_cargo(extraido["cargo"], cargos)
                if cargo is None:
                    validos = ", ".join(c["nome"] for c in cargos)
                    problemas.append(f"O cargo '{extraido['cargo']}' não existe no diretório. Qual é o cargo{alvo}? Cargos válidos: {validos}.")
            if not extraido.get("nivel"):
                problemas.append(f"Qual é o nível{alvo}?")
            else:
                nivel = casar_nivel(extraido["nivel"], niveis)
                if nivel is None:
                    problemas.append(f"O nível '{extraido['nivel']}' não existe. Qual é o nível{alvo}? Níveis válidos: {', '.join(niveis)}.")
            if pessoa and not problemas:
                try:
                    email = gerar_email(pessoa)
                except ValueError:
                    problemas.append(f"Qual é o nome completo (nome e sobrenome) de '{pessoa}'?")
                else:
                    pedido = {
                        "tipo": "admissao",
                        "pessoa": pessoa,
                        "time": time,
                        "cargo": cargo,
                        "nivel": nivel,
                        "email": email,
                        "gestor": gestor,
                    }

    if problemas:
        pergunta = " ".join(problemas)
        auditoria.registrar(pedido_id, "validacao_diretorio", {"valido": False, "problemas": problemas})
        yield Event(output={"pergunta": pergunta}, route="faltando")
        return

    ctx.state["pedido"] = pedido
    auditoria.registrar(pedido_id, "pedido_estruturado", pedido)
    yield Event(output=pedido, route=pedido["tipo"])


@node(name="perguntar_rh")
async def perguntar_rh(ctx: Context, node_input: dict):
    """Pausa o fluxo até o RH responder. A resposta vira a saída deste nó."""
    pergunta = node_input["pergunta"]
    auditoria.registrar(_pedido_id(ctx), "pergunta_ao_rh", {"pergunta": pergunta})
    yield RequestInput(
        message=pergunta,
        payload={"tipo": "dado_faltante", "mensagem": pergunta},
        response_schema=RespostaRH,
    )


@node(name="incorporar_resposta")
def incorporar_resposta(ctx: Context, node_input: dict) -> str:
    """Junta a pergunta e a resposta do RH ao texto original e devolve ao agente."""
    resposta = RespostaRH.model_validate(node_input).texto
    conversa = list(ctx.state.get("conversa", []))
    ultima_pergunta = _ultima_pergunta(ctx)
    conversa.append({"pergunta": ultima_pergunta, "resposta": resposta})
    ctx.state["conversa"] = conversa
    linhas = [f"Pedido do RH:\n{ctx.state['texto_original']}", "", "Perguntas feitas ao RH e respostas:"]
    for item in conversa:
        linhas.append(f"- Pergunta: {item['pergunta']}\n  Resposta do RH: {item['resposta']}")
    return "\n".join(linhas)


def _ultima_pergunta(ctx: Context) -> str | None:
    for evento in reversed(ctx.session.events):
        for chamada in evento.get_function_calls():
            if chamada.name == "adk_request_input":
                return (chamada.args or {}).get("message")
    return None


# Admissão


@node(name="calcular_acessos")
def calcular_acessos(ctx: Context) -> dict:
    """Garantia 1: a lista de acessos sai da política, em código."""
    pedido = ctx.state["pedido"]
    todos = aplicar_politica(pedido["time"], pedido["nivel"])
    comuns, sensiveis = separar_sensiveis(todos)
    plano = {"comuns": comuns.como_dict(), "sensiveis": sensiveis.como_dict()}
    ctx.state["plano_admissao"] = plano
    auditoria.registrar(_pedido_id(ctx), "acessos_calculados_pela_politica", plano)
    return plano


def _plano(ctx: Context, parte: str) -> Acessos:
    return Acessos(**ctx.state["plano_admissao"][parte])


@node(name="prov_email", retry_config=RETRY_SISTEMAS)
async def prov_email(ctx: Context) -> None:
    sistemas = _sistemas(ctx)
    criados = []
    if _plano(ctx, "comuns").email:
        await sistemas.criar_email()
        criados.append(f"email:{sistemas.email}")
    ctx.state["criados_email"] = criados


@node(name="prov_github", retry_config=RETRY_SISTEMAS)
async def prov_github(ctx: Context) -> None:
    sistemas = _sistemas(ctx)
    times = _plano(ctx, "comuns").times_github
    await em_paralelo(*(sistemas.adicionar_github(t) for t in times))
    ctx.state["criados_github"] = [f"github:{t}" for t in times]


@node(name="prov_chat", retry_config=RETRY_SISTEMAS)
async def prov_chat(ctx: Context) -> None:
    sistemas = _sistemas(ctx)
    canais = _plano(ctx, "comuns").canais
    await em_paralelo(*(sistemas.adicionar_chat(c) for c in canais))
    ctx.state["criados_chat"] = [f"chat:{c}" for c in canais]


@node(name="prov_nuvem", retry_config=RETRY_SISTEMAS)
async def prov_nuvem(ctx: Context) -> None:
    sistemas = _sistemas(ctx)
    papeis = _plano(ctx, "comuns").papeis_nuvem
    await em_paralelo(*(sistemas.atribuir_nuvem(p) for p in papeis))
    ctx.state["criados_nuvem"] = [f"nuvem:{p}" for p in papeis]


@node(name="aprovar_sensiveis")
async def aprovar_sensiveis(ctx: Context):
    """Garantia 2: pausa só este ramo até o gestor do time decidir.

    Os ramos irmãos (prov_*) seguem e criam os acessos não sensíveis enquanto
    a decisão não chega.
    """
    sensiveis = _plano(ctx, "sensiveis")
    if sensiveis.vazio():
        yield Event(output={"aprovado": None})
        return
    pedido = ctx.state["pedido"]
    gestor = pedido["gestor"]
    acessos = [f"github:{t}" for t in sensiveis.times_github]
    acessos += [f"chat:{c}" for c in sensiveis.canais]
    acessos += [f"nuvem:{p}" for p in sensiveis.papeis_nuvem]
    mensagem = (
        f"{gestor['nome']}, aprova os acessos sensíveis de {pedido['pessoa']} "
        f"no time {pedido['time']}: {', '.join(acessos)}?"
    )
    auditoria.registrar(_pedido_id(ctx), "aprovacao_solicitada", {"gestor": gestor, "acessos": acessos})
    yield RequestInput(
        message=mensagem,
        payload={"tipo": "aprovacao", "mensagem": mensagem, "gestor": gestor, "acessos": acessos},
        response_schema=DecisaoGestor,
    )


@node(name="prov_sensiveis", retry_config=RETRY_SISTEMAS)
async def prov_sensiveis(ctx: Context, node_input: dict) -> None:
    """Cria os sensíveis só com aprovação; recusa conclui sem eles e sem erro."""
    aprovado = node_input.get("aprovado")
    if aprovado is None:
        ctx.state["criados_sensiveis"] = []
        return
    if not aprovado:
        ctx.state["sensiveis_recusados"] = True
        ctx.state["criados_sensiveis"] = []
        auditoria.registrar(_pedido_id(ctx), "sensiveis_nao_criados", {"motivo": "recusado pelo gestor"})
        return
    sistemas = _sistemas(ctx)
    sensiveis = _plano(ctx, "sensiveis")
    await em_paralelo(
        *(sistemas.adicionar_github(t) for t in sensiveis.times_github),
        *(sistemas.adicionar_chat(c) for c in sensiveis.canais),
        *(sistemas.atribuir_nuvem(p) for p in sensiveis.papeis_nuvem),
    )
    ctx.state["criados_sensiveis"] = (
        [f"github:{t}" for t in sensiveis.times_github]
        + [f"chat:{c}" for c in sensiveis.canais]
        + [f"nuvem:{p}" for p in sensiveis.papeis_nuvem]
    )


@node(name="concluir_admissao")
def concluir_admissao(ctx: Context, node_input: dict) -> None:
    criados = []
    for chave in ("criados_email", "criados_github", "criados_chat", "criados_nuvem", "criados_sensiveis"):
        criados += ctx.state.get(chave, [])
    ctx.state["concluido"] = True
    auditoria.registrar(_pedido_id(ctx), "pedido_concluido", {"criados": criados})


# Desligamento


@node(name="planejar_revogacao", retry_config=RETRY_SISTEMAS)
async def planejar_revogacao(ctx: Context) -> dict:
    """Fotografa os acessos atuais da pessoa antes de revogar (só leituras).

    O universo vem da política: todos os times do GitHub e canais que ela cita,
    inclusive os sensíveis. Na nuvem, as atribuições do próprio e-mail.
    """
    sistemas = _sistemas(ctx)
    universo = universo_revogacao()
    tem_email, no_github, no_chat, atribuicoes = await em_paralelo(
        sistemas.tem_email(),
        em_paralelo(*(sistemas.membro_github(t) for t in universo.times_github)),
        em_paralelo(*(sistemas.membro_chat(c) for c in universo.canais)),
        sistemas.listar_nuvem(),
    )
    plano = {
        "email": tem_email,
        "times_github": [t for t, membro in zip(universo.times_github, no_github) if membro],
        "canais": [c for c, membro in zip(universo.canais, no_chat) if membro],
        "papeis_nuvem": sorted({a["papel"] for a in atribuicoes}),
        "universo": universo.como_dict(),
    }
    ctx.state["plano_revogacao"] = plano
    auditoria.registrar(_pedido_id(ctx), "acessos_a_revogar", plano)
    return plano


@node(name="rev_email", retry_config=RETRY_SISTEMAS)
async def rev_email(ctx: Context) -> None:
    sistemas = _sistemas(ctx)
    await sistemas.remover_email()  # 404 = já não existe
    ctx.state["revogados_email"] = [f"email:{sistemas.email}"] if ctx.state["plano_revogacao"]["email"] else []


@node(name="rev_github", retry_config=RETRY_SISTEMAS)
async def rev_github(ctx: Context) -> None:
    sistemas = _sistemas(ctx)
    plano = ctx.state["plano_revogacao"]
    # Remove de todo time citado na política: DELETE é idempotente e não toca em mais ninguém.
    await em_paralelo(*(sistemas.remover_github(t) for t in plano["universo"]["times_github"]))
    ctx.state["revogados_github"] = [f"github:{t}" for t in plano["times_github"]]


@node(name="rev_chat", retry_config=RETRY_SISTEMAS)
async def rev_chat(ctx: Context) -> None:
    sistemas = _sistemas(ctx)
    plano = ctx.state["plano_revogacao"]
    await em_paralelo(*(sistemas.remover_chat(c) for c in plano["universo"]["canais"]))
    ctx.state["revogados_chat"] = [f"chat:{c}" for c in plano["canais"]]


@node(name="rev_nuvem", retry_config=RETRY_SISTEMAS)
async def rev_nuvem(ctx: Context) -> None:
    sistemas = _sistemas(ctx)
    # Relê a cada tentativa: o que já saiu (mesmo com resposta de erro) não é removido de novo.
    atribuicoes = await sistemas.listar_nuvem()
    await em_paralelo(*(sistemas.remover_atribuicao_nuvem(a["id"]) for a in atribuicoes))
    ctx.state["revogados_nuvem"] = [f"nuvem:{p}" for p in ctx.state["plano_revogacao"]["papeis_nuvem"]]


@node(name="concluir_desligamento")
def concluir_desligamento(ctx: Context, node_input: dict) -> None:
    revogados = []
    for chave in ("revogados_email", "revogados_github", "revogados_chat", "revogados_nuvem"):
        revogados += ctx.state.get(chave, [])
    ctx.state["concluido"] = True
    auditoria.registrar(_pedido_id(ctx), "pedido_concluido", {"revogados": revogados})


# Grafo


def criar_workflow() -> Workflow:
    extrator = criar_agente_extrator()
    juntar_admissao = JoinNode(name="juntar_admissao")
    juntar_desligamento = JoinNode(name="juntar_desligamento")
    return Workflow(
        name="esteira_de_acessos",
        edges=[
            ("START", preparar_entrada, extrator, validar_pedido),
            (
                validar_pedido,
                {"faltando": perguntar_rh, "admissao": calcular_acessos, "desligamento": planejar_revogacao},
            ),
            (perguntar_rh, incorporar_resposta, extrator),
            # Admissão: quatro sistemas + o ramo de aprovação, em paralelo.
            (calcular_acessos, (prov_email, prov_github, prov_chat, prov_nuvem, aprovar_sensiveis)),
            (aprovar_sensiveis, prov_sensiveis),
            ((prov_email, prov_github, prov_chat, prov_nuvem, prov_sensiveis), juntar_admissao, concluir_admissao),
            # Desligamento: quatro revogações em paralelo.
            (planejar_revogacao, (rev_email, rev_github, rev_chat, rev_nuvem), juntar_desligamento, concluir_desligamento),
        ],
    )


def criar_app() -> App:
    return App(name=APP_NOME, root_agent=criar_workflow(), plugins=[auditoria.AuditoriaPlugin()])
