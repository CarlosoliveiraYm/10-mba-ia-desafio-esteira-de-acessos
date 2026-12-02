"""Trilha de auditoria por pedido, persistida em SQLite.

Três fontes escrevem aqui:
- a API (pedido recebido, respostas do RH e decisão do gestor);
- os nós do workflow (pedido estruturado, acessos calculados, cada chamada
  aos sistemas com o resultado);
- o `AuditoriaPlugin`, que observa os eventos do Runner (pausas, saídas de
  nós e chamadas de ferramenta MCP feitas pelo agente).

O banco fica em disco (`var/esteira.db` por padrão), então a trilha continua
disponível depois de reiniciar a API.
"""

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from google.adk.events import Event
from google.adk.plugins.base_plugin import BasePlugin

from esteira.config import CAMINHO_TRILHA

_trava = threading.Lock()


def _conectar() -> sqlite3.Connection:
    CAMINHO_TRILHA.parent.mkdir(parents=True, exist_ok=True)
    conexao = sqlite3.connect(CAMINHO_TRILHA, timeout=30)
    conexao.row_factory = sqlite3.Row
    return conexao


def iniciar_banco() -> None:
    with _trava, _conectar() as conexao:
        conexao.execute("PRAGMA journal_mode=WAL")
        conexao.execute(
            """CREATE TABLE IF NOT EXISTS pedidos (
                   id TEXT PRIMARY KEY,
                   texto TEXT NOT NULL,
                   criado_em TEXT NOT NULL,
                   falha TEXT
               )"""
        )
        conexao.execute(
            """CREATE TABLE IF NOT EXISTS trilha (
                   seq INTEGER PRIMARY KEY AUTOINCREMENT,
                   pedido_id TEXT NOT NULL,
                   horario TEXT NOT NULL,
                   etapa TEXT NOT NULL,
                   detalhe TEXT NOT NULL
               )"""
        )
        conexao.execute("CREATE INDEX IF NOT EXISTS trilha_pedido ON trilha (pedido_id, seq)")


def agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def registrar(pedido_id: str, etapa: str, detalhe: Any) -> None:
    """Acrescenta um item à trilha do pedido."""
    with _trava, _conectar() as conexao:
        conexao.execute(
            "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
            (pedido_id, agora(), etapa, json.dumps(detalhe, ensure_ascii=False, default=str)),
        )


def trilha(pedido_id: str) -> list[dict[str, Any]]:
    with _trava, _conectar() as conexao:
        linhas = conexao.execute(
            "SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY seq", (pedido_id,)
        ).fetchall()
    return [{"horario": l["horario"], "etapa": l["etapa"], "detalhe": json.loads(l["detalhe"])} for l in linhas]


def criar_pedido(pedido_id: str, texto: str) -> None:
    with _trava, _conectar() as conexao:
        conexao.execute(
            "INSERT INTO pedidos (id, texto, criado_em) VALUES (?, ?, ?)", (pedido_id, texto, agora())
        )


def pedido_existe(pedido_id: str) -> bool:
    with _trava, _conectar() as conexao:
        return conexao.execute("SELECT 1 FROM pedidos WHERE id = ?", (pedido_id,)).fetchone() is not None


def marcar_falha(pedido_id: str, motivo: str | None) -> None:
    with _trava, _conectar() as conexao:
        conexao.execute("UPDATE pedidos SET falha = ? WHERE id = ?", (motivo, pedido_id))


def falha_do_pedido(pedido_id: str) -> str | None:
    with _trava, _conectar() as conexao:
        linha = conexao.execute("SELECT falha FROM pedidos WHERE id = ?", (pedido_id,)).fetchone()
    return linha["falha"] if linha else None


class AuditoriaPlugin(BasePlugin):
    """Observa o Runner e leva para a trilha o que passa por ele.

    O ADK não tem callback por nó de workflow, então o plugin olha os eventos:
    pausas para resposta humana (`adk_request_input`), saídas de nós de
    código e erros. As chamadas de ferramenta MCP do agente chegam pelos
    callbacks de tool. A saída do agente extrator não chega aqui como saída
    de nó, por isso o nó `validar_pedido` registra o pedido estruturado
    explicitamente.
    """

    def __init__(self) -> None:
        super().__init__(name="auditoria")

    async def on_event_callback(self, *, invocation_context, event: Event) -> Event | None:
        pedido_id = invocation_context.session.id
        caminho = event.node_info.path if getattr(event, "node_info", None) else None
        for chamada in event.get_function_calls():
            if chamada.name == "adk_request_input":
                registrar(
                    pedido_id,
                    "pausa_resposta_humana",
                    {"no": caminho, "pendencia_id": chamada.id, "pedido": chamada.args},
                )
        if event.error_code or event.error_message:
            registrar(pedido_id, "erro_no", {"no": caminho, "codigo": event.error_code, "mensagem": event.error_message})
        if getattr(event, "output", None) is not None and event.author != "extrator":
            registrar(pedido_id, "saida_no", {"no": caminho, "saida": event.output})
        return None

    async def after_tool_callback(self, *, tool, tool_args, tool_context, result) -> dict | None:
        registrar(
            tool_context.session.id,
            "consulta_diretorio_agente",
            {"ferramenta": tool.name, "argumentos": tool_args, "resultado": result},
        )
        return None
