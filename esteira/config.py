"""Configuração da esteira, lida do ambiente e do arquivo `.env`."""

import os
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
load_dotenv(RAIZ / ".env")

CAMINHO_POLITICA = RAIZ / "dados" / "politica.json"

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
SISTEMAS_URL = os.environ.get("NIMBUS_SISTEMAS_URL", "http://localhost:8100").rstrip("/")
DIRETORIO_URL = os.environ.get("NIMBUS_DIRETORIO_URL", "http://localhost:8765/mcp")

_db = Path(os.environ.get("ESTEIRA_DB", "var/esteira.db"))
CAMINHO_DB = _db if _db.is_absolute() else RAIZ / _db
# A trilha fica num arquivo separado: o SessionService do ADK usa aiosqlite no
# mesmo processo, e dividir o arquivo evita disputa de trava entre os dois.
CAMINHO_TRILHA = CAMINHO_DB.with_name(CAMINHO_DB.stem + "-trilha.db")

APP_NOME = "esteira"
USUARIO_RH = "rh"
API_HOST = "127.0.0.1"
API_PORTA = 8000
