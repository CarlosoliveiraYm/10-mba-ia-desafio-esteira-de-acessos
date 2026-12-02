"""Política de acessos aplicada em código (Garantia 1).

A lista de acessos de uma pessoa sai só daqui: a soma dos blocos `todos`,
`por_time[time]` e `por_nivel[nivel]` de `dados/politica.json`. O modelo não
participa desta decisão: ele apenas extrai time e nível do texto, e esses
valores já chegam conferidos no diretório.
"""

import json
from dataclasses import dataclass, field
from typing import Any

from esteira.config import CAMINHO_POLITICA

CATEGORIAS = ("times_github", "canais", "papeis_nuvem")


def carregar_politica() -> dict[str, Any]:
    with CAMINHO_POLITICA.open(encoding="utf-8") as arquivo:
        return json.load(arquivo)


def _sem_repetir(itens: list[str]) -> list[str]:
    return list(dict.fromkeys(itens))


@dataclass
class Acessos:
    """Acessos de uma pessoa, por sistema."""

    email: bool = False
    times_github: list[str] = field(default_factory=list)
    canais: list[str] = field(default_factory=list)
    papeis_nuvem: list[str] = field(default_factory=list)

    def vazio(self) -> bool:
        return not (self.email or self.times_github or self.canais or self.papeis_nuvem)

    def como_dict(self) -> dict[str, Any]:
        return {
            "email": self.email,
            "times_github": list(self.times_github),
            "canais": list(self.canais),
            "papeis_nuvem": list(self.papeis_nuvem),
        }


def calcular_acessos(time: str, nivel: str, politica: dict[str, Any] | None = None) -> Acessos:
    """Soma `todos` + `por_time[time]` + `por_nivel[nivel]`, sem repetir itens."""
    politica = politica or carregar_politica()
    if time not in politica.get("por_time", {}):
        raise ValueError(f"time sem bloco na política: {time}")
    if nivel not in politica.get("por_nivel", {}):
        raise ValueError(f"nível sem bloco na política: {nivel}")
    camadas = (politica.get("todos", {}), politica["por_time"][time], politica["por_nivel"][nivel])
    return Acessos(
        email=any(camada.get("email", False) for camada in camadas),
        **{cat: _sem_repetir([item for c in camadas for item in c.get(cat, [])]) for cat in CATEGORIAS},
    )


def separar_sensiveis(acessos: Acessos, politica: dict[str, Any] | None = None) -> tuple[Acessos, Acessos]:
    """Divide os acessos em (não sensíveis, sensíveis) segundo o bloco `sensiveis`."""
    politica = politica or carregar_politica()
    marcados = politica.get("sensiveis", {})
    comuns = Acessos(email=acessos.email)
    sensiveis = Acessos()
    for cat in CATEGORIAS:
        for item in getattr(acessos, cat):
            destino = sensiveis if item in marcados.get(cat, []) else comuns
            getattr(destino, cat).append(item)
    return comuns, sensiveis


def universo_revogacao(politica: dict[str, Any] | None = None) -> Acessos:
    """Todos os times do GitHub e canais que aparecem em qualquer bloco da política.

    O desligamento revoga a pessoa em cada um deles (inclusive os sensíveis),
    porque não dá para listar no GitHub e no chat por pessoa. Na nuvem a lista
    vem da consulta por e-mail, então os papéis daqui servem só de referência.
    """
    politica = politica or carregar_politica()
    blocos = [politica.get("todos", {}), politica.get("sensiveis", {})]
    blocos += list(politica.get("por_time", {}).values())
    blocos += list(politica.get("por_nivel", {}).values())
    return Acessos(
        email=True,
        **{cat: sorted({item for b in blocos for item in b.get(cat, [])}) for cat in CATEGORIAS},
    )
