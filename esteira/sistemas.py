"""Clientes dos quatro sistemas da Nimbus com escrita idempotente (Garantia 3).

Cada operação pode ser repetida quantas vezes for preciso sem criar nada em
dobro, porque cada sistema tem a sua regra:

- e-mail: `POST` que responde 409 quando a conta já existe; 409 conta como sucesso;
- GitHub: `PUT` idempotente por natureza;
- chat: `POST` com `Idempotency-Key` determinística por pedido, canal e pessoa;
- nuvem: sem chave de idempotência, então cada criação é precedida de uma
  leitura (`GET ?email=`) e só acontece se o papel ainda não está lá. Isso cobre
  o caso em que o sistema grava e responde erro (`504`): a tentativa seguinte
  enxerga a atribuição e não cria outra.

Respostas 5xx, timeouts e erros de conexão viram `ErroTransitorio`, que a
`RetryConfig` dos nós do workflow usa para repetir o nó inteiro. Como toda
operação é idempotente, repetir o nó não duplica nada.

Cada tentativa HTTP é registrada na trilha do pedido, com o resultado.
"""

import asyncio
from typing import Any
from urllib.parse import quote

import httpx

from esteira import auditoria
from esteira.config import SISTEMAS_URL

TIMEOUT = httpx.Timeout(15.0, connect=5.0)


class ErroTransitorio(RuntimeError):
    """Falha que vale repetir: sistema indisponível, resposta de erro 5xx ou timeout."""


class ErroPermanente(RuntimeError):
    """Resposta que repetir não resolve (4xx inesperado)."""


class Sistemas:
    """Operações idempotentes de um pedido nos quatro sistemas."""

    def __init__(self, pedido_id: str, email: str) -> None:
        self.pedido_id = pedido_id
        self.email = email

    # Infraestrutura comum

    async def _chamar(
        self,
        sistema: str,
        metodo: str,
        caminho: str,
        *,
        json: Any = None,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        aceitos: dict[int, str],
    ) -> tuple[str, httpx.Response]:
        """Faz a chamada, registra na trilha e devolve (resultado, resposta).

        `aceitos` mapeia os status esperados para o nome do resultado
        (por exemplo, {201: "criado", 409: "ja_existia"}).
        """
        detalhe: dict[str, Any] = {"sistema": sistema, "metodo": metodo, "caminho": caminho}
        try:
            async with httpx.AsyncClient(base_url=SISTEMAS_URL, timeout=TIMEOUT) as cliente:
                resposta = await cliente.request(metodo, caminho, json=json, params=params, headers=headers)
        except httpx.HTTPError as erro:
            auditoria.registrar(self.pedido_id, "chamada_sistema", {**detalhe, "status": None, "resultado": "erro_conexao", "erro": str(erro)})
            raise ErroTransitorio(f"{sistema} {metodo} {caminho}: {erro}") from erro

        status = resposta.status_code
        if status in aceitos:
            resultado = aceitos[status]
        elif status >= 500 or status == 429:
            resultado = "falha_transitoria"
        else:
            resultado = "erro"
        auditoria.registrar(self.pedido_id, "chamada_sistema", {**detalhe, "status": status, "resultado": resultado})
        if resultado == "falha_transitoria":
            raise ErroTransitorio(f"{sistema} {metodo} {caminho}: status {status}")
        if resultado == "erro":
            raise ErroPermanente(f"{sistema} {metodo} {caminho}: status {status} {resposta.text}")
        return resultado, resposta

    # E-mail

    async def criar_email(self) -> str:
        resultado, _ = await self._chamar(
            "email", "POST", "/email/contas", json={"email": self.email}, aceitos={201: "criado", 409: "ja_existia"}
        )
        return resultado

    async def remover_email(self) -> str:
        resultado, _ = await self._chamar(
            "email",
            "DELETE",
            f"/email/contas/{quote(self.email)}",
            aceitos={204: "removido", 404: "nao_encontrado"},
        )
        return resultado

    async def tem_email(self) -> bool:
        _, resposta = await self._chamar("email", "GET", "/email/contas", aceitos={200: "consultado"})
        return self.email in resposta.json()["contas"]

    # GitHub

    async def membro_github(self, time: str) -> bool:
        _, resposta = await self._chamar(
            "github", "GET", f"/github/times/{quote(time)}/membros", aceitos={200: "consultado"}
        )
        return self.email in resposta.json()["membros"]

    async def adicionar_github(self, time: str) -> str:
        _, resposta = await self._chamar(
            "github", "PUT", f"/github/times/{quote(time)}/membros/{quote(self.email)}", aceitos={200: "ok"}
        )
        return "ja_existia" if resposta.json().get("ja_era_membro") else "criado"

    async def remover_github(self, time: str) -> str:
        resultado, _ = await self._chamar(
            "github", "DELETE", f"/github/times/{quote(time)}/membros/{quote(self.email)}", aceitos={204: "removido"}
        )
        return resultado

    # Chat

    def chave_chat(self, canal: str) -> str:
        return f"{self.pedido_id}:{canal}:{self.email}"

    async def membro_chat(self, canal: str) -> bool:
        _, resposta = await self._chamar(
            "chat", "GET", f"/chat/canais/{quote(canal)}/membros", aceitos={200: "consultado"}
        )
        return any(r["email"] == self.email for r in resposta.json()["registros"])

    async def adicionar_chat(self, canal: str) -> str:
        """Confere antes e ainda manda a chave: a chave cobre a corrida entre a leitura e a escrita."""
        if await self.membro_chat(canal):
            return "ja_existia"
        resultado, _ = await self._chamar(
            "chat",
            "POST",
            f"/chat/canais/{quote(canal)}/membros",
            json={"email": self.email},
            headers={"Idempotency-Key": self.chave_chat(canal)},
            aceitos={201: "criado", 200: "ja_existia"},
        )
        return resultado

    async def remover_chat(self, canal: str) -> str:
        resultado, _ = await self._chamar(
            "chat", "DELETE", f"/chat/canais/{quote(canal)}/membros/{quote(self.email)}", aceitos={204: "removido"}
        )
        return resultado

    # Nuvem

    async def listar_nuvem(self) -> list[dict[str, Any]]:
        _, resposta = await self._chamar(
            "nuvem", "GET", "/nuvem/papeis", params={"email": self.email}, aceitos={200: "consultado"}
        )
        return [a for a in resposta.json()["atribuicoes"] if a["email"] == self.email]

    async def atribuir_nuvem(self, papel: str) -> str:
        """Só cria se o papel ainda não estiver atribuído: verificar antes de escrever."""
        if any(a["papel"] == papel for a in await self.listar_nuvem()):
            return "ja_existia"
        resultado, _ = await self._chamar(
            "nuvem", "POST", "/nuvem/papeis", json={"email": self.email, "papel": papel}, aceitos={201: "criado"}
        )
        return resultado

    async def remover_atribuicao_nuvem(self, id_atribuicao: str) -> str:
        resultado, _ = await self._chamar(
            "nuvem",
            "DELETE",
            f"/nuvem/papeis/{quote(id_atribuicao)}",
            aceitos={204: "removido", 404: "nao_encontrado"},
        )
        return resultado


async def em_paralelo(*tarefas: Any) -> list[Any]:
    """Executa corrotinas em paralelo e propaga a primeira exceção depois de todas terminarem."""
    resultados = await asyncio.gather(*tarefas, return_exceptions=True)
    for resultado in resultados:
        if isinstance(resultado, BaseException):
            raise resultado
    return list(resultados)
