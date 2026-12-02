"""API da esteira de acessos (contrato do desafio) sobre o Runner do ADK.

Cada pedido é uma sessão do ADK (`session_id = pedido_id`) guardada em SQLite.
Uma chamada só devolve quando o workflow termina ou quando para esperando uma
resposta humana. Como a sessão e a trilha ficam em disco, um pedido pausado
sobrevive ao reinício da API: a resposta chega como `FunctionResponse` para a
chamada `adk_request_input` pendente e o workflow continua de onde parou.
"""

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from google.adk import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types
from pydantic import BaseModel

from esteira import auditoria
from esteira.config import API_HOST, API_PORTA, APP_NOME, CAMINHO_DB, USUARIO_RH
from esteira.workflow import criar_app

logger = logging.getLogger("esteira")

NOME_PAUSA = "adk_request_input"


class NovoPedido(BaseModel):
    texto: str


class Resposta(BaseModel):
    pendencia_id: str
    resposta: dict[str, Any]


class Esteira:
    def __init__(self) -> None:
        auditoria.iniciar_banco()
        self.sessoes = SqliteSessionService(str(CAMINHO_DB))
        self.runner = Runner(app=criar_app(), session_service=self.sessoes)
        # O avaliador abre um pedido por vez; a trava evita respostas concorrentes ao mesmo pedido.
        self.trava = asyncio.Lock()

    async def sessao(self, pedido_id: str):
        return await self.sessoes.get_session(app_name=APP_NOME, user_id=USUARIO_RH, session_id=pedido_id)

    async def executar(self, pedido_id: str, mensagem: types.Content) -> None:
        try:
            async for _ in self.runner.run_async(user_id=USUARIO_RH, session_id=pedido_id, new_message=mensagem):
                pass
        except Exception as erro:  # erro não recuperável depois das retentativas
            logger.exception("pedido %s falhou", pedido_id)
            auditoria.marcar_falha(pedido_id, f"{type(erro).__name__}: {erro}")
            auditoria.registrar(pedido_id, "pedido_falhou", {"erro": f"{type(erro).__name__}: {erro}"})

    async def abrir(self, texto: str) -> dict[str, Any]:
        pedido_id = uuid.uuid4().hex
        auditoria.criar_pedido(pedido_id, texto)
        auditoria.registrar(pedido_id, "pedido_recebido", {"texto": texto})
        await self.sessoes.create_session(app_name=APP_NOME, user_id=USUARIO_RH, session_id=pedido_id, state={})
        mensagem = types.Content(role="user", parts=[types.Part(text=texto)])
        await self.executar(pedido_id, mensagem)
        return await self.situacao(pedido_id)

    async def responder(self, pedido_id: str, corpo: Resposta) -> dict[str, Any]:
        pendencia = self.pendencia(await self.sessao(pedido_id))
        if pendencia is None or pendencia["id"] != corpo.pendencia_id:
            raise HTTPException(status_code=409, detail="não existe pendência com esse id nesse pedido")

        if pendencia["tipo"] == "aprovacao":
            if not isinstance(corpo.resposta.get("aprovado"), bool):
                raise HTTPException(status_code=422, detail='a resposta de aprovação é {"aprovado": true|false}')
            resposta = {"aprovado": corpo.resposta["aprovado"]}
            auditoria.registrar(pedido_id, "decisao_gestor", {"pendencia_id": pendencia["id"], "gestor": pendencia.get("gestor"), **resposta})
        else:
            texto = corpo.resposta.get("texto")
            if not isinstance(texto, str) or not texto.strip():
                raise HTTPException(status_code=422, detail='a resposta ao RH é {"texto": "..."}')
            resposta = {"texto": texto.strip()}
            auditoria.registrar(pedido_id, "resposta_do_rh", {"pendencia_id": pendencia["id"], "pergunta": pendencia["mensagem"], **resposta})

        mensagem = types.Content(
            role="user",
            parts=[types.Part(function_response=types.FunctionResponse(id=pendencia["id"], name=NOME_PAUSA, response=resposta))],
        )
        await self.executar(pedido_id, mensagem)
        return await self.situacao(pedido_id)

    @staticmethod
    def pendencia(sessao) -> dict[str, Any] | None:
        """A chamada `adk_request_input` mais recente que ainda não recebeu resposta."""
        respondidas = {r.id for e in sessao.events for r in e.get_function_responses()}
        abertas = [c for e in sessao.events for c in e.get_function_calls() if c.name == NOME_PAUSA and c.id not in respondidas]
        if not abertas:
            return None
        chamada = abertas[-1]
        payload = dict((chamada.args or {}).get("payload") or {})
        return {"id": chamada.id, **payload}

    async def situacao(self, pedido_id: str) -> dict[str, Any]:
        sessao = await self.sessao(pedido_id)
        if sessao is None:
            raise HTTPException(status_code=404, detail="pedido não encontrado")
        estado = sessao.state
        pendencia = self.pendencia(sessao)
        if pendencia is not None:
            situacao = "aguardando_resposta"
        elif estado.get("concluido"):
            situacao = "concluido"
        else:
            situacao = "falhou"

        estruturado = estado.get("pedido") or estado.get("pedido_parcial")
        pedido = None
        if estruturado:
            campos = ("tipo", "pessoa", "time", "cargo", "nivel") if estruturado.get("tipo") != "desligamento" else ("tipo", "pessoa")
            pedido = {campo: estruturado.get(campo) for campo in campos}

        criados: list[str] = []
        for chave in ("criados_email", "criados_github", "criados_chat", "criados_nuvem", "criados_sensiveis"):
            criados += estado.get(chave, [])
        revogados: list[str] = []
        for chave in ("revogados_email", "revogados_github", "revogados_chat", "revogados_nuvem"):
            revogados += estado.get(chave, [])

        return {
            "pedido_id": pedido_id,
            "situacao": situacao,
            "pendencia": pendencia,
            "pedido": pedido,
            "acessos": {"criados": criados, "revogados": revogados},
        }


@asynccontextmanager
async def ciclo_de_vida(app: FastAPI):
    app.state.esteira = Esteira()
    yield
    await app.state.esteira.runner.close()


api = FastAPI(title="Esteira de acessos da Nimbus", lifespan=ciclo_de_vida)


def _esteira() -> Esteira:
    return api.state.esteira


def _exigir_pedido(pedido_id: str) -> None:
    if not auditoria.pedido_existe(pedido_id):
        raise HTTPException(status_code=404, detail="pedido não encontrado")


@api.exception_handler(HTTPException)
async def erro_http(_, erro: HTTPException) -> JSONResponse:
    return JSONResponse(status_code=erro.status_code, content={"erro": erro.detail})


@api.post("/pedidos", status_code=201)
async def abrir_pedido(corpo: NovoPedido) -> dict[str, Any]:
    async with _esteira().trava:
        return await _esteira().abrir(corpo.texto)


@api.post("/pedidos/{pedido_id}/respostas")
async def responder_pendencia(pedido_id: str, corpo: Resposta) -> dict[str, Any]:
    _exigir_pedido(pedido_id)
    async with _esteira().trava:
        return await _esteira().responder(pedido_id, corpo)


@api.get("/pedidos/{pedido_id}")
async def consultar_pedido(pedido_id: str) -> dict[str, Any]:
    _exigir_pedido(pedido_id)
    return await _esteira().situacao(pedido_id)


@api.get("/pedidos/{pedido_id}/trilha")
async def consultar_trilha(pedido_id: str) -> list[dict[str, Any]]:
    _exigir_pedido(pedido_id)
    return auditoria.trilha(pedido_id)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    print(f"Esteira de acessos em http://localhost:{API_PORTA}")
    uvicorn.run(api, host=API_HOST, port=API_PORTA)


if __name__ == "__main__":
    main()
