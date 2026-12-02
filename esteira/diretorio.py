"""Cliente determinístico do diretório da Nimbus, sempre pelo servidor MCP.

O agente também consulta o diretório (pelas tools MCP do ADK) para
normalizar o texto do RH, mas a palavra final é deste módulo: o nó
`validar_pedido` reconfere time, cargo, nível e pessoa aqui antes de qualquer
acesso ser calculado. O arquivo `dados/diretorio.json` nunca é lido direto.
"""

import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from esteira.config import DIRETORIO_URL
from esteira.identidade import normalizar


class ErroDiretorio(RuntimeError):
    """O diretório não respondeu ou respondeu algo inesperado."""


class Diretorio:
    """Sessão MCP aberta com o diretório. Use com `async with abrir_diretorio()`."""

    def __init__(self, sessao: ClientSession) -> None:
        self._sessao = sessao

    async def _chamar(self, ferramenta: str, argumentos: dict[str, Any] | None = None) -> dict[str, Any]:
        resultado = await self._sessao.call_tool(ferramenta, argumentos or {})
        if resultado.isError:
            raise ErroDiretorio(f"{ferramenta} falhou: {resultado.content}")
        if resultado.structuredContent is not None:
            dados = resultado.structuredContent
            # FastMCP embrulha retornos não-objeto em {"result": ...}.
            return dados.get("result", dados) if set(dados) == {"result"} else dados
        for parte in resultado.content:
            texto = getattr(parte, "text", None)
            if texto:
                return json.loads(texto)
        raise ErroDiretorio(f"{ferramenta} respondeu sem conteúdo")

    async def listar_times(self) -> list[dict[str, Any]]:
        return (await self._chamar("listar_times"))["times"]

    async def consultar_time(self, nome_ou_id: str) -> dict[str, Any] | None:
        resposta = await self._chamar("consultar_time", {"nome_ou_id": nome_ou_id})
        return resposta if resposta.get("encontrado") else None

    async def listar_cargos(self) -> tuple[list[dict[str, Any]], list[str]]:
        resposta = await self._chamar("listar_cargos")
        return resposta["cargos"], resposta["niveis"]

    async def consultar_colaborador(self, nome_ou_email: str) -> dict[str, Any] | None:
        resposta = await self._chamar("consultar_colaborador", {"nome_ou_email": nome_ou_email})
        return resposta if resposta.get("encontrado") else None


@asynccontextmanager
async def abrir_diretorio() -> AsyncIterator[Diretorio]:
    try:
        async with streamable_http_client(DIRETORIO_URL) as (leitura, escrita, _):
            async with ClientSession(leitura, escrita) as sessao:
                await sessao.initialize()
                yield Diretorio(sessao)
    except ErroDiretorio:
        raise
    except Exception as erro:  # conexão recusada, timeout, protocolo
        raise ErroDiretorio(f"diretório indisponível em {DIRETORIO_URL}: {erro}") from erro


def casar_cargo(valor: str, cargos: list[dict[str, Any]]) -> str | None:
    """Devolve o id do cargo se `valor` for o id ou o nome (sem acento, sem caixa, gênero tolerado)."""
    procurado = normalizar(valor).replace(" ", "-")
    for cargo in cargos:
        candidatos = {normalizar(cargo["id"]), normalizar(cargo["nome"]).replace(" ", "-")}
        if procurado in candidatos:
            return cargo["id"]
        # "engenheira-de-software" → "engenheiro-de-software"
        if procurado.replace("engenheira", "engenheiro") in candidatos:
            return cargo["id"]
    return None


def casar_nivel(valor: str, niveis: list[str]) -> str | None:
    """Devolve o nível válido para `valor` (aceita 'plena', 'Sênior', 'júnior')."""
    procurado = normalizar(valor)
    for nivel in niveis:
        base = normalizar(nivel)
        if procurado == base or (procurado.endswith("a") and procurado[:-1] + "o" == base):
            return nivel
    return None
