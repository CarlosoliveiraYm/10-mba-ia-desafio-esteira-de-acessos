"""Regras de identidade: normalização de texto e e-mail corporativo."""

import re
import unicodedata

DOMINIO = "nimbus.dev"


def normalizar(texto: str) -> str:
    """Minúsculas, sem acentos e sem espaços nas pontas."""
    decomposto = unicodedata.normalize("NFKD", texto.strip().casefold())
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def gerar_email(nome_completo: str) -> str:
    """Primeiro nome e último sobrenome, sem acento, em minúsculas, separados por ponto (regra 3)."""
    partes = [re.sub(r"[^a-z0-9]", "", p) for p in normalizar(nome_completo).split()]
    partes = [p for p in partes if p]
    if len(partes) < 2:
        raise ValueError(f"nome incompleto para gerar e-mail: {nome_completo!r}")
    return f"{partes[0]}.{partes[-1]}@{DOMINIO}"
