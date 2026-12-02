"""Agente que lê o pedido do RH e devolve um pedido estruturado.

É o único ponto não determinístico da esteira. Ele só extrai tipo, pessoa,
time, cargo e nível; não escolhe acesso nenhum. Para normalizar o texto
("time de Risco" → `risco`, "engenheira plena" → `engenheiro-de-software` /
`pleno`) ele consulta o diretório pelas tools MCP. O nó seguinte reconfere
tudo em código, então um valor inventado aqui vira pergunta ao RH, nunca acesso.
"""

from typing import Literal

from google.adk import Agent
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams
from google.adk.workflow import RetryConfig
from google.genai import types
from pydantic import BaseModel, Field

from esteira.config import DIRETORIO_URL, GEMINI_MODEL


class PedidoExtraido(BaseModel):
    tipo: Literal["admissao", "desligamento"] | None = Field(
        default=None, description="admissao ou desligamento; null se o texto não deixar claro"
    )
    pessoa: str | None = Field(default=None, description="nome completo da pessoa, como escrito no pedido")
    time: str | None = Field(default=None, description="id do time no diretório; null se não informado")
    cargo: str | None = Field(default=None, description="id do cargo no diretório; null se não informado")
    nivel: str | None = Field(default=None, description="junior, pleno ou senior; null se não informado")


INSTRUCAO = """\
Você lê pedidos do RH da Nimbus, escritos em português, e devolve um pedido estruturado.

Campos:
- tipo: "admissao" (entrada, contratação) ou "desligamento" (saída, último dia).
- pessoa: nome completo da pessoa, exatamente como aparece no texto.
- time, cargo, nivel: apenas na admissão.

Regras:
- Use as ferramentas do diretório para converter o que o RH escreveu nos ids oficiais:
  consultar_time ou listar_times para o time; listar_cargos para cargo e nível.
  Exemplo: "engenheira de software plena" → cargo "engenheiro-de-software", nivel "pleno".
- Se um dado não foi informado, devolva null. NUNCA invente nem deduza um valor ausente.
- Se o RH citou um time, cargo ou nível que não existe no diretório, devolva o texto
  que o RH escreveu (por exemplo "juridico") em vez de trocar por outro parecido.
- O texto pode trazer perguntas anteriores e respostas do RH; combine tudo. Quando uma
  resposta corrige um dado anterior, vale a resposta mais recente.
- A lista de "valores válidos" que aparece numa pergunta é só orientação: use apenas o que
  o RH de fato respondeu.
- Datas de início e de último dia não fazem parte do pedido estruturado.
- No desligamento, deixe time, cargo e nivel como null.
"""


def criar_agente_extrator() -> Agent:
    diretorio_mcp = McpToolset(
        connection_params=StreamableHTTPConnectionParams(url=DIRETORIO_URL, timeout=15.0),
        tool_filter=["listar_times", "consultar_time", "listar_cargos", "consultar_colaborador"],
    )
    return Agent(
        name="extrator",
        model=GEMINI_MODEL,
        description="Transforma o texto livre do RH em um pedido estruturado.",
        instruction=INSTRUCAO,
        tools=[diretorio_mcp],
        output_schema=PedidoExtraido,
        include_contents="none",
        generate_content_config=types.GenerateContentConfig(temperature=0),
        # Cota e instabilidade do Gemini: repete o nó com espera crescente.
        retry_config=RetryConfig(max_attempts=4, initial_delay=5.0, max_delay=40.0),
    )
