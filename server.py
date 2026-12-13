#!/usr/bin/env python3
"""
Agente de atendimento no WhatsApp — servidor webhook (Meta WhatsApp Cloud API).

Arquitetura:
    cliente -> Meta (Cloud API) -> POST /webhook (este servidor)
           -> agente (knowledge.md + regras de handoff) -> POST graph.facebook.com/v23.0/{PHONE_NUMBER_ID}/messages
           -> Meta -> cliente

Somente biblioteca padrao do Python (http.server + urllib). Nenhuma
dependencia externa — Flask nao e necessario.

Variaveis de ambiente (ver .env.example):
    WHATSAPP_PHONE_NUMBER_ID       ID do numero no painel da Meta (nao e o numero com DDD)
    WHATSAPP_ACCESS_TOKEN          Token permanente (usuario do sistema). Nunca commitar.
    WHATSAPP_VERIFY_TOKEN          Token inventado por voce, igual ao cadastrado na Meta
    WHATSAPP_APP_SECRET            App Secret (App settings -> Basic). Usado p/ validar assinatura.
    WHATSAPP_BUSINESS_ACCOUNT_ID   ID da conta do WhatsApp Business (WABA / Messaging account)
    KNOWLEDGE_PATH                 Caminho de knowledge.md (padrao: knowledge.md ao lado deste arquivo)
    TRAINING_PATH                  Caminho de training.json (padrao: training.json ao lado deste arquivo)
    TRAINER_PHONE                  Numero do treinador (so digitos). SEM padrao:
                                   sem TRAINER_PHONE/BROKER_PHONE ninguem treina
                                   (fail-closed; nunca herdar o dono de outro agente).
    BROKER_PHONE                   Numero do corretor que recebe o resumo do lead
                                   (so digitos, com DDI+DDD). Sem ele, o handoff
                                   fica so no log — nenhum corretor e avisado.
                                   Somente mensagens desse numero usam os comandos de treino.
    TRAINER_TOKEN                  Senha da pagina de treino /treino?token=<TRAINER_TOKEN>.
                                   Sem ele, a pagina devolve 403.
    AGENT_API_TOKEN                Token da API de gestao /api/v1/* usada pelo
                                   Muse do cliente (treinamentos, base de
                                   conhecimento e catalogo com fotos). Se nao
                                   definido, usa TRAINER_TOKEN. So variavel de
                                   ambiente; enviado no cabecalho Authorization:
                                   Bearer <token>, nunca em URL, chat ou log.
    AGENT_DATA_PATH                Arquivo do catalogo + secoes da base
                                   publicadas via API (padrao: agent_data.json
                                   no volume, se houver, senao ao lado deste
                                   arquivo). Versionado e reversivel.
    TRAINING_CODE                  Codigo secreto opcional do modo de treinamento
                                   no WhatsApp. Se definido, o dono/corretor precisa
                                   enviar "modo treinamento <codigo>" para desbloquear
                                   os comandos por 30 minutos. Nunca registrar o valor.
    TRANSCRIPTION_PROVIDER         Provedor de transcricao de audio: "groq"
                                   (padrao, Whisper, plano gratuito sem cartao)
                                   ou "openai". Ambos usam endpoint compativel
                                   com OpenAI (/audio/transcriptions).
    TRANSCRIPTION_API_KEY          Chave do provedor de transcricao. Tambem
                                   aceita GROQ_API_KEY / OPENAI_API_KEY conforme
                                   o provedor. So variavel de ambiente — nunca
                                   em codigo, log ou chat. Sem chave, audio do
                                   dono recebe explicacao honesta (nunca finge
                                   que ouviu) e o treino segue por texto.
    TRANSCRIPTION_MODEL            Modelo (padrao: whisper-large-v3-turbo no
                                   Groq; gpt-transcribe na OpenAI).
    TRANSCRIPTION_BASE_URL         Base da API (padrao conforme o provedor).
    AUDIO_MAX_BYTES                Teto do audio baixado (padrao 16 MB, o
                                   limite de audio do WhatsApp).
    RAILWAY_VOLUME_MOUNT_PATH      Se houver volume Railway montado, training.json
                                   fica nele por padrao (persistente entre deploys).
                                   Sem volume, TRAINING_PATH deve apontar para disco
                                   persistente — o disco padrao da Railway e efemero.
    LOG_FILE                       Arquivo de log (padrao: whatsapp-agent.log ao lado deste arquivo)
    LOG_LEVEL                      INFO, DEBUG, WARNING... (padrao: INFO)
    RATE_LIMIT_PER_MINUTE          Max. de mensagens respondidas por remetente/minuto (padrao: 20)
    PORT                           Porta local (padrao: 8000)
    MOCK_SEND=1                    Modo teste: nao chama a Graph API, grava em MOCK_SEND_LOG
    MOCK_SEND_LOG                  Arquivo JSONL com as mensagens "enviadas" em modo mock
                                   (padrao: mock_sent.jsonl, ao lado deste arquivo)

Uso:
    cp .env.example .env   # e preencha com os valores reais
    python3 server.py

    # Teste rapido (sem chamar a Meta):
    MOCK_SEND=1 python3 server.py

Base de conhecimento:
    Edite knowledge.md e substitua cada [PREENCHER] pelo dado real.
    Se uma secao ainda tiver [PREENCHER], o agente NAO inventa o dado:
    ele diz que a informacao ainda nao foi cadastrada e oferece humano.
"""
import hashlib
import hmac
import html
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
import unicodedata
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import Request, build_opener

BASE_DIR = Path(__file__).resolve().parent
GRAPH_API_VERSION = "v23.0"

# ---------------------------------------------------------------------------
# Config / .env
# ---------------------------------------------------------------------------

def load_dotenv(path: Path = BASE_DIR / ".env") -> None:
    """Carrega .env simples (KEY=VALUE) sem dependencias. Nao sobrescreve o ambiente."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


load_dotenv()

PHONE_NUMBER_ID = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "")
ACCESS_TOKEN = os.environ.get("WHATSAPP_ACCESS_TOKEN", "")
VERIFY_TOKEN = os.environ.get("WHATSAPP_VERIFY_TOKEN", "")
APP_SECRET = os.environ.get("WHATSAPP_APP_SECRET", "")
BUSINESS_ACCOUNT_ID = os.environ.get("WHATSAPP_BUSINESS_ACCOUNT_ID", "")
MOCK_SEND = os.environ.get("MOCK_SEND", "") == "1"
MOCK_SEND_LOG = Path(os.environ.get("MOCK_SEND_LOG", str(BASE_DIR / "mock_sent.jsonl")))
PORT = int(os.environ.get("PORT", "8000"))
KNOWLEDGE_PATH = Path(os.environ.get("KNOWLEDGE_PATH", str(BASE_DIR / "knowledge.md")))
_volume_path = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
TRAINING_PATH = Path(os.environ.get(
    "TRAINING_PATH",
    str(Path(_volume_path) / "training.json") if _volume_path else str(BASE_DIR / "training.json"),
))
# Persistente de verdade so com volume/disco apontado explicitamente.
TRAINING_PERSISTENT = bool(_volume_path) or bool(os.environ.get("TRAINING_PATH"))
TRAINER_PHONE = os.environ.get("TRAINER_PHONE", "")  # sem padrao: fail-closed
BROKER_PHONE = os.environ.get("BROKER_PHONE", "")
TRAINER_TOKEN = os.environ.get("TRAINER_TOKEN", "")
# API de gestao (Muse do cliente): token dedicado ou o do treinador.
AGENT_API_TOKEN = os.environ.get("AGENT_API_TOKEN", "") or TRAINER_TOKEN
AGENT_DATA_PATH = Path(os.environ.get(
    "AGENT_DATA_PATH",
    str(Path(_volume_path) / "agent_data.json") if _volume_path else str(BASE_DIR / "agent_data.json"),
))
AGENT_DATA_PERSISTENT = bool(_volume_path) or bool(os.environ.get("AGENT_DATA_PATH"))
TRAINING_CODE = os.environ.get("TRAINING_CODE", "")
# Persona da instancia: "radar" (atendimento, padrao — producao atual) ou
# "vendedor" (agente vendedor/demo da fabrica, em numero proprio; ver
# vendedor.py). Instancias separadas: o vendedor nunca roda no numero do
# Radar e vice-versa.
AGENT_PERSONA = os.environ.get("AGENT_PERSONA", "radar").strip().lower()
AGENT_LABEL = os.environ.get("AGENT_LABEL", "").strip() or (
    "agente vendedor da fábrica" if AGENT_PERSONA == "vendedor"
    else "Radar Imobiliário")
# Transcricao de audio (treinamento por audio do dono; cliente tambem pode
# ser atendido a partir da transcricao). Chave so de variavel de ambiente.
TRANSCRIPTION_PROVIDER = os.environ.get("TRANSCRIPTION_PROVIDER", "groq").strip().lower()
TRANSCRIPTION_API_KEY = (
    os.environ.get("TRANSCRIPTION_API_KEY", "")
    or (os.environ.get("GROQ_API_KEY", "") if TRANSCRIPTION_PROVIDER == "groq" else "")
    or (os.environ.get("OPENAI_API_KEY", "") if TRANSCRIPTION_PROVIDER == "openai" else "")
)
_TRANSCRIPTION_DEFAULTS = {
    "groq": ("https://api.groq.com/openai/v1", "whisper-large-v3-turbo"),
    "openai": ("https://api.openai.com/v1", "gpt-transcribe"),
}
_default_base, _default_model = _TRANSCRIPTION_DEFAULTS.get(
    TRANSCRIPTION_PROVIDER, _TRANSCRIPTION_DEFAULTS["groq"])
TRANSCRIPTION_BASE_URL = os.environ.get("TRANSCRIPTION_BASE_URL", _default_base).rstrip("/")
TRANSCRIPTION_MODEL = os.environ.get("TRANSCRIPTION_MODEL", _default_model)
try:
    AUDIO_MAX_BYTES = int(os.environ.get("AUDIO_MAX_BYTES", str(16 * 1024 * 1024)))
except ValueError:
    AUDIO_MAX_BYTES = 16 * 1024 * 1024
AUDIO_DOWNLOAD_TIMEOUT = 30
TRANSCRIPTION_TIMEOUT = 60
LOG_FILE = Path(os.environ.get("LOG_FILE", str(BASE_DIR / "whatsapp-agent.log")))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
try:
    RATE_LIMIT_PER_MINUTE = int(os.environ.get("RATE_LIMIT_PER_MINUTE", "20"))
except ValueError:
    RATE_LIMIT_PER_MINUTE = 20

# ---------------------------------------------------------------------------
# Logging: console + arquivo (RotatingFileHandler, 1 MB, 3 backups)
# ---------------------------------------------------------------------------

_log_level = getattr(logging, LOG_LEVEL, logging.INFO)
logging.basicConfig(
    level=_log_level,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    handlers=[logging.StreamHandler()],
)
log = logging.getLogger("whatsapp-agent")
try:
    _file_handler = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    _file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    log.addHandler(_file_handler)
except OSError:
    log.warning("Nao foi possivel criar o arquivo de log %s — seguindo so com console", LOG_FILE)

# Deduplicacao em memoria (por processo), com limite para nao crescer sem fim.
# Em producao com varias instancias, usar Redis/banco.
_seen_message_ids: "OrderedDict[str, None]" = OrderedDict()
_MAX_SEEN_IDS = 5000

# Rate limit por remetente: remetente -> lista de timestamps (ultimos 60 s).
_sender_history: dict = {}
_RATE_WINDOW_SECONDS = 60.0


def _is_duplicate(msg_id: str) -> bool:
    if msg_id in _seen_message_ids:
        return True
    _seen_message_ids[msg_id] = None
    while len(_seen_message_ids) > _MAX_SEEN_IDS:
        _seen_message_ids.popitem(last=False)
    return False


def _mask_phone(phone: str) -> str:
    """Telefone mascarado para log: so os 4 ultimos digitos (LGPD)."""
    digits = re.sub(r"\D", "", phone or "")
    return ("***" + digits[-4:]) if len(digits) >= 4 else "***"


def _normalize_phone(phone: str) -> str:
    """Forma canonica: 55 + DDD + 9 + 8 digitos. Aceita com/sem 55 e
    com/sem o 9, para o wa_id da Meta casar com TRAINER_PHONE/BROKER_PHONE
    em qualquer formato configurado (licao 13/12/2026)."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 12 and digits.startswith("55"):
        digits = digits[:4] + "9" + digits[4:]
    elif len(digits) == 11 and not digits.startswith("55"):
        digits = "55" + digits
    elif len(digits) == 10 and not digits.startswith("55"):
        digits = "55" + digits[:2] + "9" + digits[2:]
    return digits


# Sessao de triagem por remetente (em memoria, expira em 24h): acumula os
# detalhes ditos em mensagens separadas ("comprar" / "casa" / "3 quartos").
_sessions: dict = {}
_SESSION_TTL_SECONDS = 24 * 3600
_MAX_SESSIONS = 5000


def _get_session(sender: str) -> dict:
    now = time.time()
    if len(_sessions) > _MAX_SESSIONS:
        for key in [k for k, v in _sessions.items() if now - v["updated"] > _SESSION_TTL_SECONDS]:
            del _sessions[key]
    sess = _sessions.get(sender)
    if sess is None or now - sess["updated"] > _SESSION_TTL_SECONDS:
        sess = {"fields": {}, "notified": False, "updated": now}
        _sessions[sender] = sess
    # Estado da conversa humanizada (13/12/2026): turnos p/ variar o
    # fraseado, ultima pergunta feita (resposta curta), ultima resposta
    # (nunca repetir identica) e modo simulacao do dono.
    sess.setdefault("turns", 0)
    sess.setdefault("last_reply", "")
    sess.setdefault("asked", "")
    sess.setdefault("handed_off", False)
    sess.setdefault("sim", False)
    return sess


def _is_rate_limited(sender: str) -> bool:
    now = time.monotonic()
    if len(_sender_history) > 5000:  # poda remetentes antigos
        for key in [k for k, v in _sender_history.items()
                    if not v or now - v[-1] >= _RATE_WINDOW_SECONDS]:
            del _sender_history[key]
    history = [t for t in _sender_history.get(sender, []) if now - t < _RATE_WINDOW_SECONDS]
    if len(history) >= RATE_LIMIT_PER_MINUTE:
        _sender_history[sender] = history
        return True
    history.append(now)
    _sender_history[sender] = history
    return False


# ---------------------------------------------------------------------------
# Base de conhecimento (knowledge.md)
# ---------------------------------------------------------------------------

def _normalize(text: str) -> str:
    """Minusculas e sem acento, para o matching funcionar com ou sem acento."""
    text = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in text if not unicodedata.combining(c))


# Cache simples: rele o arquivo quando ele muda no disco.
_knowledge_cache = {"mtime": None, "sections": {}}


def load_knowledge(path: Path = KNOWLEDGE_PATH) -> dict:
    """Le knowledge.md e devolve {titulo_normalizado: texto_da_secao}.
    Titulos sao as linhas '## ...'. O texto inclui as linhas ate o proximo '##'."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = None
    try:
        data_mtime = AGENT_DATA_PATH.stat().st_mtime
    except OSError:
        data_mtime = None
    cache_key = (mtime, data_mtime)
    if _knowledge_cache["mtime"] == cache_key and _knowledge_cache["sections"]:
        return _knowledge_cache["sections"]
    if mtime is None:
        sections = {}
        sections.update(_knowledge_overrides())
        _knowledge_cache["mtime"] = cache_key
        _knowledge_cache["sections"] = sections
        return sections
    sections: dict = {}
    current = None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        log.warning("knowledge.md nao encontrado em %s", path)
        return {}
    for line in text.splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            current = _normalize(m.group(1))
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    sections = {k: "\n".join(v).strip() for k, v in sections.items()}
    # Secoes publicadas pelo Muse do cliente (API de gestao) valem por
    # cima do arquivo; apagar o override volta ao texto do arquivo.
    sections.update(_knowledge_overrides())
    _knowledge_cache["mtime"] = cache_key
    _knowledge_cache["sections"] = sections
    return sections


def _filled_section(sections: dict, *names: str) -> str | None:
    """Devolve o texto da secao se ela existir e NAO tiver [PREENCHER].
    Se tiver placeholder, devolve None — o agente nunca apresenta
    '[PREENCHER]' ao cliente."""
    for name in names:
        text = sections.get(_normalize(name))
        if text and "[PREENCHER" not in text.upper():
            return text
    return None


def _not_configured(topic: str) -> str:
    return (
        f"Essa informação ({topic}) ainda não foi cadastrada no atendimento. "
        "Se preferir, escreva 'falar com um humano' que um atendente confirma para você."
    )


def _parse_faq(sections: dict) -> list:
    """Extrai pares (pergunta, resposta) da secao 'Perguntas frequentes'.
    Formato: linha 'Q: ...' seguida de linha 'A: ...'."""
    faq_text = sections.get(_normalize("Perguntas frequentes"), "")
    pairs = []
    current_q = None
    for line in faq_text.splitlines():
        line = line.strip()
        if line.upper().startswith("Q:"):
            current_q = line[2:].strip()
        elif line.upper().startswith("A:") and current_q:
            pairs.append((current_q, line[2:].strip()))
            current_q = None
    return pairs


# ---------------------------------------------------------------------------
# Treino do agente (training.json) — modo treinador
# ---------------------------------------------------------------------------
# Formato: {"pairs": [{"q": "...", "a": "..."}], "notes": ["..."]}.
# "pairs" sao perguntas/respostas ensinadas pelo dono; "notes" sao dicas
# livres salvas com "aprender:". Um arquivo antigo em formato de lista
# ([{"q": ..., "a": ...}]) e lido como pares.

_training_cache = {"mtime": None, "data": None}
# Serializa ler-modificar-gravar treinos (servidor e multi-thread).
_training_lock = threading.RLock()


def _empty_training() -> dict:
    return {"pairs": [], "notes": [], "history": [], "version": 2}


def _clean_pair(p: dict) -> dict:
    return {
        "q": str(p.get("q", "")), "a": str(p.get("a", "")),
        "id": str(p.get("id", "")), "created_at": str(p.get("created_at", "")),
        "author": str(p.get("author", "")), "version": int(p.get("version", 1) or 1),
        # replace=True: correcao "em vez de X, diga Y" — quando a resposta
        # padrao contiver X, o agente responde Y no lugar.
        "replace": bool(p.get("replace", False)),
    }


def load_training(path: Path = TRAINING_PATH) -> dict:
    """Le training.json: {"pairs": [...], "notes": [...], "history": [...]}.
    Cada par tem id/data/autor/versao; history guarda versoes substituidas
    e apagadas (reversivel com "desfazer"). Arquivo ausente/invalido = vazio.
    Formatos antigos (lista, ou pairs sem metadados) continuam legiveis."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return _empty_training()
    if _training_cache["mtime"] == mtime and _training_cache["data"] is not None:
        return _training_cache["data"]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # Corrompido nao vira "vazio" silencioso: tenta o .bak bom.
        try:
            raw = json.loads(path.with_suffix(".json.bak").read_text(encoding="utf-8"))
            log.error("training.json invalido em %s — recuperado do .bak", path)
        except (OSError, json.JSONDecodeError):
            log.error("training.json invalido em %s e sem .bak valido", path)
            return _empty_training()
    if isinstance(raw, list):
        data = _empty_training()
        data["pairs"] = [_clean_pair(p) for p in raw if isinstance(p, dict)]
    elif isinstance(raw, dict):
        data = _empty_training()
        data["pairs"] = [_clean_pair(p) for p in (raw.get("pairs") or []) if isinstance(p, dict)]
        data["notes"] = [str(n) for n in (raw.get("notes") or []) if isinstance(n, str)]
        data["history"] = [h for h in (raw.get("history") or []) if isinstance(h, dict)][-100:]
    else:
        data = _empty_training()
    _training_cache["mtime"] = mtime
    _training_cache["data"] = data
    return data


def save_training(data: dict, path: Path = TRAINING_PATH) -> None:
    """Grava training.json de forma atomica, com backup .bak da versao
    anterior. Sobrevive a restart; entre deploys, so com TRAINING_PATH em
    disco persistente/volume (ver TRAINING_PERSISTENT e /health)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            current = path.read_bytes()
            json.loads(current.decode("utf-8"))  # so backup de versao valida
            path.with_suffix(".json.bak").write_bytes(current)
        except (OSError, ValueError, UnicodeDecodeError):
            pass
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(path)
    _training_cache["mtime"] = path.stat().st_mtime
    _training_cache["data"] = data


def _word_matches(word: str, tokens) -> bool:
    """Palavra inteira com tolerancia a plural/flexao curta (sabado/
    sabados, atendem/atende); substring solta nao casa (casa nao casa
    dentro de casamento, azul nao casa em azulado)."""
    for token in tokens:
        if token == word:
            return True
        if len(word) >= 5 and abs(len(token) - len(word)) <= 2:
            prefix = 0
            for a, b in zip(word, token):
                if a != b:
                    break
                prefix += 1
            if prefix >= len(word) - 2:
                return True
    return False


def _matching_words(text: str, reference: str) -> int:
    """Quantas palavras de 4+ letras de `reference` aparecem em `text`
    (normalizadas, por palavra inteira com flexao curta)."""
    ref_words = [w for w in re.findall(r"[a-z0-9]+", _normalize(reference)) if len(w) >= 4]
    tokens = re.findall(r"[a-z0-9]+", _normalize(text))
    return sum(1 for w in ref_words if _word_matches(w, tokens))


# ---------------------------------------------------------------------------
# Dados publicados pelo Muse do cliente (agent_data.json, em /data)
# ---------------------------------------------------------------------------
# Ponte Muse do cliente <-> agente: o Muse da pessoa le a tabela de
# precos e as fotos na fonte dela (Google Drive dela) e publica aqui, via
# API de gestao autenticada: catalogo (nome, descricao, preco cadastrado,
# URL publica da foto) e secoes da base de conhecimento. Tudo versionado
# com historico reversivel; o agente so usa o que esta cadastrado — preco
# e foto nunca sao inventados.

_agent_data_cache = {"mtime": None, "data": None}
_agent_data_lock = threading.RLock()
_MAX_CATALOG_ITEMS = 200
_MAX_ITEM_NAME = 120
_MAX_ITEM_DESC = 1000
_MAX_PRICE_TEXT = 60
_MAX_PHOTO_URL = 500
_MAX_SECTION_TEXT = 4000
_MAX_TAGS = 20


def _empty_agent_data() -> dict:
    return {"catalog": [], "catalog_version": 0, "knowledge": {},
            "history": [], "version": 1}


def load_agent_data(path: Path = AGENT_DATA_PATH) -> dict:
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return _empty_agent_data()
    if _agent_data_cache["mtime"] == mtime and _agent_data_cache["data"] is not None:
        return _agent_data_cache["data"]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        try:
            raw = json.loads(path.with_suffix(".json.bak").read_text(encoding="utf-8"))
            log.error("agent_data.json invalido em %s — recuperado do .bak", path)
        except (OSError, json.JSONDecodeError):
            log.error("agent_data.json invalido em %s e sem .bak valido", path)
            return _empty_agent_data()
    data = _empty_agent_data()
    if isinstance(raw, dict):
        data["catalog"] = [i for i in (raw.get("catalog") or []) if isinstance(i, dict)]
        data["catalog_version"] = int(raw.get("catalog_version", 0) or 0)
        if isinstance(raw.get("knowledge"), dict):
            data["knowledge"] = {str(k): str(v) for k, v in raw["knowledge"].items()}
        data["history"] = [h for h in (raw.get("history") or []) if isinstance(h, dict)][-100:]
    _agent_data_cache["mtime"] = mtime
    _agent_data_cache["data"] = data
    return data


def save_agent_data(data: dict, path: Path = AGENT_DATA_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            current = path.read_bytes()
            json.loads(current.decode("utf-8"))  # so backup de versao valida
            path.with_suffix(".json.bak").write_bytes(current)
        except (OSError, ValueError, UnicodeDecodeError):
            pass
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(path)
    _agent_data_cache["mtime"] = path.stat().st_mtime
    _agent_data_cache["data"] = data
    _knowledge_cache["mtime"] = None  # secoes podem ter mudado


def _knowledge_overrides() -> dict:
    return dict(load_agent_data()["knowledge"])


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", _normalize(text)).strip("-")
    return slug[:60] or "item"


def _valid_photo_url(url: str) -> bool:
    """Foto so de URL publica https valida, sem credencial embutida."""
    if not url or len(url) > _MAX_PHOTO_URL:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", host):
        parts = [int(x) for x in host.split(".")]
        private = (parts[0] in (0, 10, 127) or parts[:2] == [169, 254]
                   or parts[:2] == [192, 168]
                   or (parts[0] == 172 and 16 <= parts[1] <= 31))
        if private:
            return False
    return (parsed.scheme == "https" and bool(host)
            and "." in host and host != "localhost"
            and not host.endswith((".local", ".internal"))
            and not parsed.username and not parsed.password)


def validate_catalog_item(raw) -> tuple:
    """Valida um item do catalogo. Devolve (item_limpo, erro). Preco e o
    texto cadastrado pelo dono (ex.: 'R$ 350.000'); sem preco, o agente
    diz 'a negociar' — nunca inventa. Foto so https publica."""
    if not isinstance(raw, dict):
        return None, "item deve ser um objeto {name, description, price, photo_url, tags}"
    name = str(raw.get("name", "")).strip()
    description = str(raw.get("description", "")).strip()
    price = raw.get("price", "")
    if isinstance(price, (int, float)) and not isinstance(price, bool):
        price = f"R$ {price:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    price = str(price or "").strip()
    photo_url = str(raw.get("photo_url", "")).strip()
    tags_raw = raw.get("tags") or []
    if not isinstance(tags_raw, list) or len(tags_raw) > _MAX_TAGS:
        return None, f"tags deve ser uma lista de ate {_MAX_TAGS} textos curtos"
    tags = [str(t).strip()[:60] for t in tags_raw if str(t).strip()]
    if not (2 <= len(name) <= _MAX_ITEM_NAME):
        return None, f"name obrigatorio, de 2 a {_MAX_ITEM_NAME} caracteres"
    if len(description) > _MAX_ITEM_DESC:
        return None, f"description ate {_MAX_ITEM_DESC} caracteres"
    if len(price) > _MAX_PRICE_TEXT or (price and not re.search(r"\d", price)):
        return None, "price deve ser o preco cadastrado pelo dono (ex.: 'R$ 350.000') ou vazio"
    if photo_url and not _valid_photo_url(photo_url):
        return None, "photo_url deve ser URL publica https valida (sem login/senha na URL)"
    for field_text in (name, description, price, " ".join(tags)):
        violation = _guardrail_violation(field_text)
        if violation:
            return None, f"recusado pelos guardrails: {violation}"
    item_id = _slugify(str(raw.get("id", "")).strip() or name)
    return {"id": item_id, "name": name, "description": description,
            "price": price, "photo_url": photo_url, "tags": tags}, ""


def publish_catalog(items_raw: list, replace_all: bool) -> tuple:
    """Publica catalogo (substituir tudo ou upsert por id), com snapshot
    no historico para reverter. Devolve (resultado, erro)."""
    if not isinstance(items_raw, list) or not items_raw:
        return None, "informe 'items' (lista) ou 'item' (objeto)"
    if len(items_raw) > _MAX_CATALOG_ITEMS:
        return None, f"catalogo ate {_MAX_CATALOG_ITEMS} itens"
    items = []
    for raw in items_raw:
        item, error = validate_catalog_item(raw)
        if error:
            return None, error
        items.append(item)
    with _agent_data_lock:
        data = load_agent_data()
        if not replace_all:
            merged_ids = {i["id"] for i in data["catalog"]} | {i["id"] for i in items}
            if len(merged_ids) > _MAX_CATALOG_ITEMS:
                return None, f"catalogo ate {_MAX_CATALOG_ITEMS} itens"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        data["history"].append({
            "action": "catalog", "at": now,
            "catalog": [dict(i) for i in data["catalog"]],
            "catalog_version": data["catalog_version"],
        })
        data["history"] = data["history"][-100:]
        if replace_all:
            # ids duplicados na lista: vale o ultimo
            dedup = {}
            for item in items:
                dedup[item["id"]] = item
            data["catalog"] = list(dedup.values())
        else:
            by_id = {i["id"]: i for i in data["catalog"]}
            for item in items:
                by_id[item["id"]] = item
            data["catalog"] = list(by_id.values())
        data["catalog_version"] = int(data["catalog_version"]) + 1
        published_ids = {i["id"] for i in items}
        for item in data["catalog"]:
            if item["id"] in published_ids:
                item["updated_at"] = now
            else:
                item.setdefault("updated_at", now)
        save_agent_data(data)
        return {"catalog_version": data["catalog_version"],
                "items": len(data["catalog"])}, ""


def delete_catalog_item(item_id: str) -> tuple:
    with _agent_data_lock:
        data = load_agent_data()
        remaining = [i for i in data["catalog"] if i.get("id") != item_id]
        if len(remaining) == len(data["catalog"]):
            return None, "item nao encontrado"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        data["history"].append({
            "action": "catalog", "at": now,
            "catalog": [dict(i) for i in data["catalog"]],
            "catalog_version": data["catalog_version"],
        })
        data["history"] = data["history"][-100:]
        data["catalog"] = remaining
        data["catalog_version"] = int(data["catalog_version"]) + 1
        save_agent_data(data)
        return {"catalog_version": data["catalog_version"],
                "items": len(remaining)}, ""


def revert_catalog() -> tuple:
    """Volta o catalogo ao snapshot anterior (reversivel de novo)."""
    with _agent_data_lock:
        data = load_agent_data()
        snapshots = [h for h in data["history"] if h.get("action") == "catalog"]
        if not snapshots:
            return None, "nada para reverter"
        last = snapshots[-1]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        data["history"].append({
            "action": "catalog", "at": now,
            "catalog": [dict(i) for i in data["catalog"]],
            "catalog_version": data["catalog_version"],
        })
        data["history"] = data["history"][-100:]
        data["catalog"] = last.get("catalog") or []
        data["catalog_version"] = int(data["catalog_version"]) + 1
        save_agent_data(data)
        return {"catalog_version": data["catalog_version"],
                "items": len(data["catalog"])}, ""


def publish_knowledge_section(section: str, text: str) -> tuple:
    section_key = _normalize(section.strip())
    text = (text or "").strip()
    if not section_key or len(section_key) > 80:
        return None, "nome da secao obrigatorio (ate 80 caracteres)"
    if not text or len(text) > _MAX_SECTION_TEXT:
        return None, f"texto da secao obrigatorio, ate {_MAX_SECTION_TEXT} caracteres"
    if "[preencher" in _normalize(text):
        return None, "texto incompleto de cadastro ([PREENCHER]) nao e publicado"
    violation = _guardrail_violation(text)
    if violation:
        return None, f"recusado pelos guardrails: {violation}"
    with _agent_data_lock:
        data = load_agent_data()
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        data["history"].append({
            "action": "knowledge", "at": now, "section": section_key,
            "previous": data["knowledge"].get(section_key),
        })
        data["history"] = data["history"][-100:]
        data["knowledge"][section_key] = text
        save_agent_data(data)
        return {"section": section_key, "chars": len(text)}, ""


def delete_knowledge_section(section: str) -> tuple:
    section_key = _normalize(section.strip())
    with _agent_data_lock:
        data = load_agent_data()
        if section_key not in data["knowledge"]:
            return None, "secao publicada nao encontrada (o texto do arquivo continua valendo)"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        data["history"].append({
            "action": "knowledge", "at": now, "section": section_key,
            "previous": data["knowledge"].pop(section_key),
        })
        save_agent_data(data)
        return {"section": section_key, "reverted_to_file": True}, ""


def _catalog_match(incoming_text: str) -> dict | None:
    """Item do catalogo que casa com a mensagem, ou None. Exige sinal
    distintivo (nome, ou tags) para nao despejar catalogo em qualquer
    pergunta generica de preco."""
    catalog = load_agent_data()["catalog"]
    if not catalog:
        return None
    normalized = _normalize(incoming_text)
    best, best_score = None, 0
    for item in catalog:
        score = 0
        name_norm = _normalize(item.get("name", ""))
        if name_norm and name_norm in normalized:
            score += 10
        else:
            score += _matching_words(incoming_text, item.get("name", ""))
        for tag in item.get("tags") or []:
            tag_norm = _normalize(tag)
            if tag_norm and re.search(r"\b" + re.escape(tag_norm) + r"\b", normalized):
                score += 3
        if score > best_score:
            best, best_score = item, score
    if best is not None and best_score >= 3:
        return best
    return None


def _catalog_reply(item: dict) -> str:
    """Resposta so com dados cadastrados; sem preco cadastrado, 'a
    negociar' — nunca inventa valor nem caracteristica."""
    lines = [f"Temos este cadastrado: {item['name']}."]
    if item.get("description"):
        lines.append(item["description"])
    if item.get("price"):
        lines.append(f"Valor cadastrado: {item['price']}.")
    else:
        lines.append("O valor é a negociar — um corretor confirma com você.")
    lines.append("Quer que um corretor continue o atendimento sobre ele? "
                 "É só escrever 'falar com um corretor'.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Regras do agente
# ---------------------------------------------------------------------------

HANDOFF_KEYWORDS = (
    "humano",
    "atendente",
    "falar com alguem",
    "falar com alguém",
    "falar com um corretor",
    "falar com corretor",
    "falar com o corretor",
    "quero um corretor",
    "quero falar com o corretor",
    "me passa o corretor",
    "fala com alguem",
    "falar com uma pessoa",
    "pessoa de verdade",
    "chama um corretor",
    "chamar um corretor",
    "quero um atendente",
)


def _privacy_request(text: str) -> str:
    """'optout', 'erasure' ou '' — pedido LGPD do cliente final."""
    n = _normalize(text).strip(" .!")
    if n in ("sair", "parar", "cancelar", "descadastrar", "stop",
             "nao quero mais", "me tira da lista", "remover meu numero"):
        return "optout"
    if any(k in n for k in ("apague meus dados", "apagar meus dados",
                            "exclua meus dados", "excluir meus dados",
                            "excluir meu cadastro", "apagar meu cadastro",
                            "remover meus dados", "esqueca meus dados")):
        return "erasure"
    return ""


def is_handoff_request(text: str) -> bool:
    normalized = _normalize(text)
    return any(kw in normalized for kw in HANDOFF_KEYWORDS)


HANDOFF_REPLY = (
    "Entendido — vou passar sua conversa para um corretor do Radar Imobiliário "
    "(atendente humano). Ele(a) vai assumir daqui e responder em breve. "
    "Obrigado pela paciência!"
)

MEDIA_REPLY = (
    "Recebi sua mídia/áudio. Por enquanto, consigo atender melhor por texto — "
    "pode escrever sua dúvida aqui? Se preferir falar com uma pessoa, "
    "escreva 'falar com um humano'."
)

PLACEHOLDER_REPLY = (
    "Entendi! Para eu te ajudar melhor: você está pensando em comprar "
    "ou alugar um imóvel?"
)

# (palavras-chave normalizadas, secao em knowledge.md, rotulo para 'nao cadastrado')
_TOPIC_RULES = [
    (("bom dia", "boa tarde", "boa noite", "ola", "oi", "hey", "hello"), "Saudação", "saudação"),
    (("horario", "funcionamento", "funciona", "aberto", "abre", "fecha", "que horas"), "Horário de atendimento", "horário de atendimento"),
    (("endereco", "onde fica", "localizacao", "como chegar"), "Endereço e como chegar", "endereço"),
    (("preco", "valor", "quanto custa", "quanto e", "tabela"), "Preços e formas de pagamento", "preços"),
    (("pagamento", "pix", "cartao", "boleto", "parcela"), "Preços e formas de pagamento", "formas de pagamento"),
    (("agendar", "agendamento", "marcar", "reserva"), "Agendamento", "agendamento"),
    (("prazo", "entrega", "demora"), "Prazo de entrega / execução", "prazo"),
    (("troca", "cancelar", "cancelamento", "garantia", "devolucao"), "Troca, cancelamento e garantia", "troca / cancelamento / garantia"),
    (("o que voces fazem", "o que voce faz", "servico", "produto"), "O que a empresa faz", "o que a empresa faz"),
]


# ---------------------------------------------------------------------------
# Triagem imobiliária — Radar Imobiliário
# ---------------------------------------------------------------------------
# O trabalho do agente é identificar a necessidade do cliente e direcionar
# para um corretor. Ele NUNCA inventa imóveis disponíveis nem preços:
# preço é sempre "a negociar" e depende do imóvel (ver knowledge.md).

TRIAGE_QUESTION = (
    "Claro! Me conta: você está pensando em comprar ou alugar?"
)

# (palavra normalizada, rótulo canônico) — ordem: formas mais longas primeiro.
_PROPERTY_TYPES = [
    ("sala comercial", "sala comercial"),
    ("apartamento", "apartamento"),
    ("cobertura", "cobertura"),
    ("sobrado", "sobrado"),
    ("terreno", "terreno"),
    ("chacara", "chácara"),
    ("kitnet", "kitnet"),
    ("studio", "studio"),
    ("sitio", "sítio"),
    ("casinha", "casa"),
    ("casa", "casa"),
    ("apto", "apartamento"),
    ("ape", "apartamento"),
    ("lote", "terreno"),
    ("imoveis", "imóvel"),
    ("imovel", "imóvel"),
]

_LOC_NAME = r"[\wÀ-ú]+(?:\s+(?:de|do|da|dos|das)\s+[\wÀ-ú]+|\s+[\wÀ-ú]+)?"
_LOCATION_PATTERNS = [
    r"\bno bairro\s+(" + _LOC_NAME + r")",
    r"\bna cidade\s+de\s+(" + _LOC_NAME + r")",
    r"\bcidade\s+de\s+(" + _LOC_NAME + r")",
    r"\bbairro\s+(" + _LOC_NAME + r")",
    r"\b(?:em|no|na)\s+([A-ZÀ-Ú][\wÀ-ú]+(?:\s+(?:de|do|da|dos|das)\s+[A-ZÀ-Ú][\wÀ-ú]+|\s+[A-ZÀ-Ú][\wÀ-ú]+)?)",
    r"\bem\s+(s[aã]o\s+[\wÀ-ú]+|santa\s+[\wÀ-ú]+|santo\s+[\wÀ-ú]+)",
    r"\b(?:no|na)\s+([a-zà-ú]{3,}(?:\s+(?:de|do|da)\s+[a-zà-ú]+)?)",
]
_LOCATION_STOPWORDS = {"um", "uma", "uns", "umas", "casa", "apartamento",
                       "terreno", "imovel", "imóvel", "breve", "geral",
                       "verdade", "minha", "meu", "sua", "seu", "frente",
                       "cima", "baixo", "hora", "momento", "sabado",
                       "sábado", "domingo", "geral", "torno", "maximo",
                       "máximo", "minimo", "mínimo", "fim", "quanto",
                       "quanta", "qual", "quais", "onde", "quando", "como",
                       "semana", "tempo", "media", "média", "torno"}


_BEDROOM_WORDS = {"um": "1", "dois": "2", "duas": "2", "tres": "3",
                  "quatro": "4", "cinco": "5", "seis": "6"}


def _extract_triage_details(incoming_text: str) -> dict:
    """Extrai, só do que o cliente escreveu, as categorias da triagem.
    Devolve {'fields': {categoria: fragmento}, 'fragments': [...],
    'count': int, 'is_triage': bool}. Nada é inventado."""
    normalized = _normalize(incoming_text)
    fields: dict = {}

    # Intencao: vale a ultima mencao nao negada ("nao quero comprar,
    # quero alugar" = alugar; "na verdade quero comprar" troca a anterior).
    intent_patterns = [
        ("comprar", r"\b(comprar|comprando|compra|adquirir)\b"),
        ("alugar", r"\b(alugar|alugando|aluga|aluguel|locacao|arrendar)\b"),
        ("vender", r"\b(vender|vendendo|venda do meu|venda da minha)\b"),
    ]
    best_pos, best_intent = -1, None
    for intent, pattern in intent_patterns:
        for m in re.finditer(pattern, normalized):
            before = normalized[max(0, m.start() - 18):m.start()]
            if re.search(r"\bnao\s+(quero\s+|queria\s+|e\s+para\s+|e\s+pra\s+)?$", before):
                continue
            if m.start() > best_pos:
                best_pos, best_intent = m.start(), intent
    if best_intent:
        fields["intent"] = best_intent

    for keyword, label in _PROPERTY_TYPES:
        if re.search(r"\b" + re.escape(keyword) + r"\b", normalized):
            fields["type"] = label
            break

    # Cidade + bairro na mesma frase ("em são luis no maranhão no turu"):
    # anotar os dois, sem o estado — antes o bairro se perdia (13/12/2026).
    _states = {"maranhao", "para", "piaui", "ceara", "bahia", "goias",
               "minas gerais", "sao paulo", "rio de janeiro", "parana",
               "pernambuco", "amazonas", "tocantins", "brasil"}
    _mentions = []
    for _m in re.finditer(
            r"\b(em|no|na)\s+(s[aã]o\s+[\wÀ-ú]+|santa\s+[\wÀ-ú]+|"
            r"santo\s+[\wÀ-ú]+|[a-zà-ú]{3,}(?:\s+(?:de|do|da)\s+[a-zà-ú]+)?)",
            incoming_text, re.IGNORECASE):
        _name = _m.group(2).strip().rstrip(".,;")
        _name = re.split(r"\s+(?:perto|com|para|que|ate|até|quero|pra|por)(?:\s+|$)",
                         _name, flags=re.IGNORECASE)[0].strip()
        _norm_name = _normalize(_name)
        if (_norm_name in _states
                or _normalize(_name.split()[0]) in _LOCATION_STOPWORDS
                or _normalize(_name.split()[0]) in ("bairro", "cidade")
                or any(_norm_name == _normalize(n) for _, n in _mentions)):
            continue
        _mentions.append((_m.group(1).lower(), _name))
    if len(_mentions) >= 2:
        fields["location"] = ", ".join(
            f"{prep} {name}" for prep, name in _mentions[:2])

    # Bairro solto antes do valor: "Turu por 200 mil reais" (transcricao
    # real 13/12/2026) = bairro + orcamento, sem preposicao.
    if "location" not in fields:
        m = re.match(r"\s*([A-ZÀ-Ú][\wÀ-ú]+(?:\s+(?:de|do|da|dos|das)\s+[\wÀ-ú]+"
                     r"|\s+[A-ZÀ-Ú][\wÀ-ú]+)?)\s+por\s+(?:r\$\s*)?\d",
                     incoming_text)
        if m and _normalize(m.group(1).split()[0]) not in _LOCATION_STOPWORDS:
            fields["location"] = f"no {m.group(1).strip()}"

    for pattern in _LOCATION_PATTERNS:
        if "location" in fields:
            break
        m = re.search(pattern, incoming_text, re.IGNORECASE)
        if m:
            location = m.group(1).strip().rstrip(".,;")
            # Corta cauda que nao e nome de lugar ("em São Paulo, 3 quartos"
            # ja para na virgula; "no bairro Cohab perto..." nao).
            location = re.split(r"\s+(?:perto|com|para|que|ate|até|quero|pra|por)(?:\s+|$)",
                                location, flags=re.IGNORECASE)[0].strip()
            location = re.sub(r"\s+(?:de|do|da|dos|das)$", "", location).strip()
            if location and _normalize(location.split()[0]) not in _LOCATION_STOPWORDS:
                fields["location"] = f"em {location}"
                break

    m = re.search(r"(\d+)\s*(?:quartos?|dormitorios?|qts?|qtos?|dorm)\b", normalized)
    if not m:
        m = re.search(r"\b(\d+)\s*q\b", normalized)
    if not m:
        m = re.search(r"\b(um|dois|duas|tres|quatro|cinco|seis)\s+(?:quartos?|dormitorios?)\b",
                      normalized)
        if m:
            fields["bedrooms"] = f"{_BEDROOM_WORDS[m.group(1)]} quartos"
    else:
        fields["bedrooms"] = f"{m.group(1)} quartos"

    m = re.search(r"R\$\s*[\d\.,]+", incoming_text, re.IGNORECASE)
    if m:
        fields["budget"] = f"orçamento de {m.group(0)}"
    else:
        m = re.search(r"ate\s+([\d\.,]+\s*(?:mil|milhoes|milhão)?)", normalized)
        if m:
            fields["budget"] = f"orçamento até {m.group(1).strip()}"
        else:
            m = re.search(r"\b([\d\.,]+\s*(?:mil|milhoes))\b", normalized)
            if m:
                fields["budget"] = f"orçamento de {m.group(1).strip()}"
            else:
                m = re.search(r"\b(\d+(?:[.,]\d+)?\s*k)\b", normalized)
                if m:
                    fields["budget"] = f"orçamento de {m.group(1).strip()}"

    fragments = [fields[k] for k in ("intent", "type", "location", "bedrooms", "budget")
                 if k in fields]
    return {"fields": fields, "fragments": fragments, "count": len(fragments),
            "is_triage": bool(fields.get("intent") or fields.get("type"))}


def _notify_broker(sender: str, summary: str, reason: str, force: bool = False) -> None:
    """Avisa o corretor (BROKER_PHONE) com o resumo do lead, uma vez por
    sessao. Sem BROKER_PHONE, registra no log que NINGUEM foi avisado —
    o handoff nao e real ate o numero do corretor ser configurado."""
    # Simulacao do dono ("avaliar atendimento"): NUNCA avisa corretor de
    # verdade nem registra lead real.
    if sender and sender.endswith("#sim"):
        return
    sess = _get_session(sender) if sender else None
    if sess is not None and sess["notified"] and not force:
        return
    if sess is not None:
        sess["notified"] = True
    broker = _normalize_phone(BROKER_PHONE)  # envio adiado p/ depois da resposta ao cliente
    if not broker:
        log.warning("BROKER_NOT_CONFIGURED — lead de %s (%s) NAO avisado a "
                    "nenhum corretor", _mask_phone(sender), reason)
        return
    if broker == _normalize_phone(sender):
        return
    _pending_broker_notifications.append((broker, sender, summary, reason))


_pending_broker_notifications: list = []


def _flush_broker_notifications() -> None:
    while _pending_broker_notifications:
        broker, sender, summary, reason = _pending_broker_notifications.pop(0)
        try:
            send_whatsapp_message(
                to=broker,
                body=(f"Novo lead — {AGENT_LABEL} ({reason}).\n"
                      f"Cliente: +{sender}\nResumo: {summary}\n"
                      "Assuma a conversa pelo número comercial do agente."),
            )
            log.info("Broker notified about lead %s (%s)", _mask_phone(sender), reason)
        except Exception:
            # Falha de envio nao marca como avisado: proxima mensagem
            # do cliente tenta avisar de novo (sem perder o lead em silencio).
            sess = _sessions.get(sender)
            if sess is not None:
                sess["notified"] = False
            log.exception("Failed to notify broker about lead %s", _mask_phone(sender))


# ---------------------------------------------------------------------------
# Conversa humanizada (13/12/2026, ordem de Emanoel apos teste real)
# ---------------------------------------------------------------------------
# Uma pergunta por vez, memoria de contexto, fraseado variado (nunca a
# mesma resposta identica em sequencia), confirmacao natural do que foi
# entendido e conducao ao corretor com resumo. Nada inventado: sem
# imovel, preco ou disponibilidade fora do cadastro/treino do dono.

_OPENERS = ("Perfeito", "Ótimo", "Entendido", "Boa", "Certo", "Show")
_TYPE_ARTICLE = {"casa": "uma casa", "apartamento": "um apartamento",
                 "terreno": "um terreno", "cobertura": "uma cobertura",
                 "sobrado": "um sobrado", "kitnet": "uma kitnet",
                 "studio": "um studio", "sala comercial": "uma sala comercial",
                 "chácara": "uma chácara", "sítio": "um sítio",
                 "imóvel": "um imóvel"}
_NO_BEDROOM_TYPES = {"terreno", "sala comercial"}
_DEFLECT = ("nao sei", "ainda nao sei", "tanto faz", "qualquer um",
            "qualquer uma", "depois eu vejo", "depois vejo", "sem preferencia",
            "nao tenho ideia", "a definir", "tanto faz pra mim")


def _title_location(fragment: str) -> str:
    """'em são luis, no turu' -> 'em São Luis, no Turu' (so capitaliza)."""
    out = []
    for part in fragment.split(", "):
        words = part.split()
        titled = [words[0]] + [w if w.lower() in ("de", "do", "da", "dos", "das")
                                else w[:1].upper() + w[1:] for w in words[1:]]
        out.append(" ".join(titled))
    return ", ".join(out)


def _field_phrase(key: str, value: str) -> str:
    if key == "intent":
        return {"comprar": "você quer comprar", "alugar": "você quer alugar",
                "vender": "você quer vender"}.get(value, value)
    if key == "type":
        return _TYPE_ARTICLE.get(value, value)
    if key == "location":
        return _title_location(value)
    if key == "bedrooms":
        return value.replace("1 quartos", "1 quarto")
    if key == "budget":
        return value.replace("orçamento de", "na faixa de") \
                    .replace("orçamento até", "até")
    return value


def _summary_phrase(fields: dict) -> str:
    """Resumo natural so do que o cliente disse (nada inventado)."""
    parts = []
    intent = fields.get("intent")
    if intent:
        parts.append({"comprar": "comprar", "alugar": "alugar",
                      "vender": "vender"}.get(intent, intent))
    if fields.get("type") and fields["type"] != "imóvel":
        parts.append(_TYPE_ARTICLE.get(fields["type"], fields["type"]))
    if fields.get("location") and fields["location"] != "a definir":
        parts.append(_title_location(fields["location"]))
    if fields.get("bedrooms") and fields["bedrooms"] != "a definir":
        parts.append(fields["bedrooms"].replace("1 quartos", "1 quarto"))
    if fields.get("budget") and fields["budget"] != "a definir":
        parts.append(_field_phrase("budget", fields["budget"]))
    return ", ".join(parts)


def _missing_fields(fields: dict) -> list:
    """O que ainda falta perguntar, na ordem natural da conversa."""
    missing = []
    if "intent" not in fields:
        missing.append("intent")
    if "location" not in fields:
        missing.append("location")
    if not fields.get("type") or fields["type"] == "imóvel":
        missing.append("type")
    if "bedrooms" not in fields and fields.get("type") not in _NO_BEDROOM_TYPES:
        missing.append("bedrooms")
    if "budget" not in fields:
        missing.append("budget")
    return missing


_QUESTIONS = {
    "intent": ("Você está pensando em comprar ou alugar?",
               "E me conta: a ideia é comprar ou alugar?",
               "Você procura comprar ou alugar?"),
    "location": ("Em qual bairro ou cidade você está pensando?",
                 "E onde você imagina esse imóvel — qual bairro ou cidade?",
                 "Tem alguma região em mente — qual bairro ou cidade?"),
    "type": ("Você imagina casa, apartamento, terreno — o que combina mais com você?",
             "E o tipo: casa, apartamento ou outro?",
             "Prefere casa ou apartamento?"),
    "bedrooms": ("Quantos quartos você precisa?",
                 "E de quartos, quantos seriam o ideal?",
                 "Quantos quartos fazem sentido para você?"),
    "budget": ("Você tem uma faixa de valor em mente?",
               "E de orçamento, tem algum teto em mente?",
               "Qual faixa de preço você considera confortável?"),
}
_QUESTIONS_VENDER = dict(_QUESTIONS, budget=(
    "Você já tem um valor em mente para a venda?",
    "E quanto você pretende pedir por ele?",
    "Tem um preço em mente para anunciar?"))


def _next_question(fields: dict, sess: dict | None) -> tuple:
    """(campo, pergunta) — uma so, variando o fraseado por turno."""
    missing = _missing_fields(fields)
    if not missing:
        return "", ""
    field = missing[0]
    bank = _QUESTIONS_VENDER if fields.get("intent") == "vender" else _QUESTIONS
    variants = bank[field]
    turn = sess["turns"] if sess else 0
    return field, variants[turn % len(variants)]


def _remember_reply(sess: dict | None, reply: str) -> str:
    if sess is not None:
        sess["turns"] += 1
        sess["last_reply"] = reply
        sess["updated"] = time.time()
    return reply


def _closing_reply(fields: dict, sess: dict | None) -> str:
    summary = _summary_phrase(fields)
    variants = (
        f"Então fechou assim: {summary}. Já passei tudo para um corretor do "
        "Radar Imobiliário, que vai te chamar por aqui para continuar o "
        "atendimento com as opções. Se lembrar de mais algum detalhe, pode "
        "mandar que eu acrescento. 😊",
        f"Perfeito, anotei tudo: {summary}. Um corretor do Radar Imobiliário "
        "vai entrar em contato com você para continuar daqui. Qualquer "
        "detalhe a mais que quiser contar, é só escrever aqui.",
        f"Ótimo — ficou assim: {summary}. Vou direcionar você para um "
        "corretor do Radar Imobiliário, que assume a conversa e te mostra "
        "as opções. Obrigado pela confiança!",
    )
    turn = sess["turns"] if sess else 0
    reply = variants[turn % len(variants)]
    if sess is not None and reply == sess.get("last_reply"):
        reply = variants[(turn + 1) % len(variants)]
    return _remember_reply(sess, reply)


def _short_answer_fields(incoming_text: str, sess: dict | None) -> dict:
    """Resposta curta a pergunta anterior: 'Turu', '3', '200 mil', 'tanto faz'."""
    if not sess or not sess.get("asked"):
        return {}
    asked = sess["asked"]
    n = _normalize(incoming_text).strip(" .!")
    if any(d in n for d in _DEFLECT):
        return {asked: "a definir"}
    if asked == "bedrooms":
        m = re.fullmatch(r"(\d+)", n)
        if m:
            return {"bedrooms": f"{m.group(1)} quartos"}
        if n in _BEDROOM_WORDS:
            return {"bedrooms": f"{_BEDROOM_WORDS[n]} quartos"}
    if asked == "location":
        words = incoming_text.strip().strip(".,;").split()
        if 1 <= len(words) <= 4 and not any(c.isdigit() for c in incoming_text) \
                and _normalize(words[0]) not in _LOCATION_STOPWORDS:
            return {"location": f"no {' '.join(words)}"}
    if asked == "budget":
        m = re.fullmatch(r"(\d[\d\.,]*)", n)
        if m:
            return {"budget": f"orçamento de R$ {m.group(1)}"}
    if asked == "type":
        for keyword, label in _PROPERTY_TYPES:
            if n == keyword:
                return {"type": label}
    # Fora de ordem: cliente responde outra coisa que ainda falta
    # ("Turu" quando a pergunta era comprar/alugar) — aproveita.
    fields = sess.get("fields", {})
    words = incoming_text.strip().strip(".,;").split()
    if fields and "location" not in fields and 1 <= len(words) <= 3 \
            and not any(c.isdigit() for c in incoming_text) \
            and not re.search(r"\b(quero|preciso|procuro|comprar|alugar|"
                              r"vender|casa|apartamento|terreno|imovel)\b", n) \
            and _normalize(words[0]) not in _LOCATION_STOPWORDS \
            and n not in ("oi", "ola", "bom dia", "boa tarde", "boa noite",
                          "obrigado", "obrigada", "sim", "nao", "entendi",
                          "certo", "ok", "beleza", "perfeito", "otimo",
                          "valeu", "ta", "aham", "isso", "pode ser"):
        return {"location": f"no {' '.join(words)}"}
    if "bedrooms" not in fields and re.fullmatch(r"\d+", n):
        return {"bedrooms": f"{n} quartos"}
    return {}


def _triage_reply(incoming_text: str, sender: str = "") -> str | None:
    """Conversa humanizada de triagem, ou None se nao for sobre imovel.
    Memoria de contexto na sessao, uma pergunta por vez, correcao de rumo
    entendida, corretor avisado quando o lead qualifica (2+ detalhes) e
    fechamento com resumo quando o essencial foi coletado. Nunca inventa
    imoveis nem precos."""
    details = _extract_triage_details(incoming_text)
    sess = _get_session(sender) if sender else None
    had_session = bool(sess and sess["fields"])
    if not details["fields"]:
        # Resposta curta so quando a extracao nao achou nada ("Cohab", "2",
        # "tanto faz") — senao "studio" viraria tipo E bairro ao mesmo tempo.
        for key, value in _short_answer_fields(incoming_text, sess).items():
            details["fields"].setdefault(key, value)
    if details["fields"] == {"type": "imóvel"} and not had_session:
        return None  # "preço dos imóveis" nao e triagem
    if not details["fields"] and not had_session:
        return None
    if not details["fields"] and had_session:
        # Mensagem sem detalhe novo no meio da conversa: retoma de onde
        # parou com a proxima pergunta, sem repetir o interrogatorio.
        merged = sess["fields"]
        field, question = _next_question(merged, sess)
        if not field:
            return _closing_reply(merged, sess)
        sess["asked"] = field
        openers = ("Sem problema!", "Tranquilo!", "Entendi.", "Certo!")
        reply = f"{openers[sess['turns'] % len(openers)]} {question}"
        if reply == sess.get("last_reply"):
            reply = f"{openers[(sess['turns'] + 1) % len(openers)]} {question}"
        return _remember_reply(sess, reply)

    previous = dict(sess["fields"]) if sess else {}
    if sess is not None:
        sess["fields"].update(details["fields"])
        sess["updated"] = time.time()
        merged = sess["fields"]
    else:
        merged = details["fields"]

    # Lead qualificado: avisa o corretor uma vez (simulacao nao avisa).
    fragments = [merged[k] for k in ("intent", "type", "location", "bedrooms", "budget")
                 if k in merged and merged[k] != "a definir"]
    if sender and len(fragments) >= 2:
        _notify_broker(sender, ", ".join(fragments), "triagem")

    # Confirmacao natural do que mudou nesta mensagem.
    changed = [k for k, v in details["fields"].items()
               if previous.get(k) not in (None, v)]
    new = [k for k in details["fields"] if k not in previous]
    opener = _OPENERS[(sess["turns"] if sess else 0) % len(_OPENERS)]
    if changed:
        ack = ("Sem problema, ajustei: "
               + ", ".join(_field_phrase(k, merged[k]) for k in changed
                           if merged[k] != "a definir") + ".")
    elif new:
        phrases = [_field_phrase(k, merged[k]) for k in
                   ("intent", "type", "location", "bedrooms", "budget")
                   if k in new and merged[k] != "a definir"]
        ack = f"{opener}, anotei: {', '.join(phrases)}." if phrases else f"{opener}!"
    else:
        ack = f"{opener}!"

    missing = _missing_fields(merged)
    # Fecha quando coletou o essencial, ou quando ja conversou bastante
    # com intent+localizacao (nao fica interrogando para sempre).
    core_done = not missing
    enough = (sess is not None and sess["turns"] >= 6
              and "intent" in merged and "location" in merged)
    if core_done or enough:
        if sess is not None:
            sess["handed_off"] = True
            sess["asked"] = ""
        return _closing_reply(merged, sess)

    field, question = _next_question(merged, sess)
    if sess is not None:
        sess["asked"] = field
    # Toque humano ao confirmar bairro/cidade.
    extra = ""
    if "location" in new and merged.get("location"):
        extra = " Boa região!"
    reply = f"{ack}{extra} {question}"
    if sess is not None and reply == sess.get("last_reply"):
        reply = f"{ack} {question}"
    return _remember_reply(sess, reply)


def _keyword_hit(normalized: str, keyword: str) -> bool:
    """Palavra inteira, nao substring: 'oi' nao casa dentro de 'dois'."""
    return re.search(r"\b" + re.escape(_normalize(keyword)) + r"\b", normalized) is not None


def agent_reply(incoming_text: str, sender: str = "") -> str:
    """Resposta final: base + correcoes do dono ("em vez de X, diga Y").
    Se a resposta padrao contiver a frase corrigida X, responde Y."""
    reply = _agent_reply_base(incoming_text, sender=sender)

    def _correction_matches(text: str, phrase: str) -> bool:
        # Frase corrigida como subsequencia com pequenas folgas:
        # "preco a negociar" casa com "o preco e a negociar...".
        wanted = re.findall(r"[a-z0-9]+", _normalize(phrase))
        if len(wanted) < 2:
            return False
        pos, first = 0, None
        for i, word in enumerate(re.findall(r"[a-z0-9]+", _normalize(text))):
            if pos < len(wanted) and word == wanted[pos]:
                if first is None:
                    first = i
                pos += 1
                if pos == len(wanted):
                    return i - first <= len(wanted) + 3
        return False

    for pair in load_training()["pairs"]:
        if not (pair.get("replace") and pair["q"]):
            continue
        lines = reply.split("\n")
        if len(lines) > 1:
            # Resposta composta (ex.: triagem + preco): troca so a linha
            # corrigida, sem perder o restante.
            changed = False
            for idx, line in enumerate(lines):
                if _correction_matches(line, pair["q"]):
                    prefix = "Sobre o preço: " if line.startswith("Sobre o preço:") else ""
                    lines[idx] = prefix + pair["a"]
                    changed = True
            if changed:
                return "\n".join(lines)
        elif _correction_matches(reply, pair["q"]):
            return pair["a"]
    return reply


def agent_reply_media(incoming_text: str, sender: str = "") -> tuple:
    """(texto, foto) — foto e (url_publica, legenda) quando a resposta e
    de um item do catalogo com foto cadastrada; senao None. A foto so sai
    junto da resposta do item, nunca em conversa generica."""
    reply = agent_reply(incoming_text, sender=sender)
    item = _catalog_match(incoming_text)
    if item and item.get("photo_url") and item["name"] in reply \
            and "cadastrado" in reply:
        caption = item["name"] + (f" — {item['price']}" if item.get("price") else "")
        return reply, (item["photo_url"], caption[:1024])
    return reply, None


def _agent_reply_base(incoming_text: str, sender: str = "") -> str:
    """Resposta do agente a partir de knowledge.md + regra de handoff.
    Nunca inventa dados do negocio: secao com [PREENCHER] = 'ainda nao
    cadastrada' + oferta de humano. Com sender, acumula a triagem na
    sessao e avisa o corretor (BROKER_PHONE) no handoff/triagem completa."""
    privacy = _privacy_request(incoming_text)
    if privacy:
        if sender:
            if privacy == "erasure":
                _notify_broker(sender, "cliente pediu exclusao dos dados (LGPD)",
                               "exclusao de dados", force=True)
            _sessions.pop(sender, None)  # apaga a sessao/triagem em memoria
        if privacy == "erasure":
            return ("Entendido. Apaguei os dados desta conversa aqui no "
                    "atendimento automatizado e avisei o responsável para "
                    "excluir o seu contato e o histórico nos nossos "
                    "registros. Se precisar de algo depois, é só escrever "
                    "aqui de novo.")
        return ("Tudo bem, encerrei por aqui e não vou insistir. "
                "Se um dia quiser retomar, é só escrever aqui de novo.")
    if is_handoff_request(incoming_text):
        log.warning("HUMAN_HANDOFF needed — sender %s pediu humano", _mask_phone(sender))
        if sender:
            sess = _get_session(sender)
            summary = ", ".join(sess["fields"].values()) or "pediu falar com corretor/humano"
            _notify_broker(sender, summary, "pedido de corretor/humano", force=True)
        return HANDOFF_REPLY

    # Treinos do dono (training.json) valem mais que knowledge.md.
    # Melhor casamento vence; em empate, o treino mais recente.
    training = load_training()
    best_pair, best_score = None, 1
    for pair in training["pairs"]:
        if not pair["q"]:
            continue
        score = _matching_words(incoming_text, pair["q"])
        if _normalize(pair["q"]).strip(" ?!.") in _normalize(incoming_text):
            score += 10
        if score >= 2 and score >= best_score:
            best_pair, best_score = pair, score
    if best_pair is not None:
        return best_pair["a"]

    # Catalogo publicado pelo Muse do cliente: item casado responde so
    # com dados cadastrados (e foto, via agent_reply_media). Sem casamento,
    # comportamento normal — nada e inventado fora do cadastro.
    item = _catalog_match(incoming_text)
    if item is not None:
        return _catalog_reply(item)

    sections = load_knowledge()
    normalized = _normalize(incoming_text)

    if normalized.strip().strip("!.") in ("obrigado", "obrigada", "valeu", "vlw", "obrigadao", "brigado", "brigada"):
        return "Por nada! Se precisar de mais alguma coisa, é só escrever aqui."
    if normalized.strip().strip("!.") in ("tchau", "ate mais", "ate logo", "falou"):
        return "Até mais! Quando precisar de um imóvel, é só escrever aqui. 👋"
    if not re.search(r"[a-z0-9]", normalized):
        sess = _get_session(sender) if sender else None
        if sess is not None:
            sess["asked"] = "intent"
        return ("Recebi! 😊 Me conta: você está pensando em comprar "
                "ou alugar um imóvel?")
    # Area de atendimento em linguagem natural ("qual bairro vcs atendem?").
    if (re.search(r"\b(atendem|atende|atendimento)\b", normalized)
            and re.search(r"\b(bairro|bairros|cidade|cidades|onde|regiao|area)\b", normalized)):
        for question, answer in _parse_faq(sections):
            if "cidades e bairros" in _normalize(question) and "[PREENCHER" not in answer.upper():
                return answer
        filled = _filled_section(sections, "Endereço e como chegar")
        if filled:
            return filled

    # Topicos diretos (preco, horario...) antes da triagem; a saudacao fica
    # por ultimo para nao engolir "Oi, quero comprar uma casa...".
    greeting = None
    if re.match(r"\s*(oi+|ola+|opa|eai|bom dia+|boa tarde+|boa noite+)\b", normalized):
        greeting = ("Saudação", "saudação")
    for keywords, section_name, label in _TOPIC_RULES:
        if any(_keyword_hit(normalized, kw) for kw in keywords):
            if section_name == "Saudação":
                greeting = (section_name, label)
                continue
            # Preco: responde sem inventar e a conversa continua de onde
            # parou (uma pergunta por vez), sem perder o lead.
            if label == "preços":
                filled = _filled_section(sections, section_name)
                price_note = filled if filled else _not_configured(label)
                triage = _triage_reply(incoming_text, sender=sender)
                if triage is not None:
                    return f"Sobre o preço: {price_note}\n{triage}"
                sess = _get_session(sender) if sender else None
                if sess is not None:
                    sess["asked"] = "intent"
                return (f"{price_note} Me conta: você está pensando em "
                        "comprar ou alugar?")
            filled = _filled_section(sections, section_name)
            answer = filled if filled else _not_configured(label)
            # No meio de uma triagem, responde e retoma com a proxima
            # pergunta (contexto nao se perde).
            sess = _get_session(sender) if sender else None
            if sess is not None and sess["fields"]:
                field, question = _next_question(sess["fields"], sess)
                if field:
                    sess["asked"] = field
                    return f"{answer} {question}"
            return answer

    triage = _triage_reply(incoming_text, sender=sender)
    if triage is not None:
        return triage

    if greeting:
        sess = _get_session(sender) if sender else None
        if sess is not None and sess["fields"]:
            field, question = _next_question(sess["fields"], sess)
            if field:
                sess["asked"] = field
                return _remember_reply(
                    sess, f"Oi! A gente estava falando de "
                          f"{_summary_phrase(sess['fields'])}. {question}")
        filled = _filled_section(sections, greeting[0])
        base = filled if filled else _not_configured(greeting[1])
        if sess is not None:
            sess["asked"] = "intent"
        # Uma pergunta so: se a saudacao cadastrada ja termina em
        # pergunta, troca a ultima frase pela pergunta de intencao.
        if base.rstrip().endswith("?"):
            base = re.sub(r"[^.!?]*\?\s*$", "", base).strip()
        return _remember_reply(
            sess, f"{base} 😊 Você está pensando em comprar ou alugar?")

    # FAQ: melhor pontuacao por palavras inteiras (4+ letras) em comum;
    # exige 2+ para nao responder horario a pergunta de cidades.
    words = {w for w in re.findall(r"[a-z0-9]+", normalized) if len(w) >= 4}
    best, best_score = None, 1
    for question, answer in _parse_faq(sections):
        q_words = {w for w in re.findall(r"[a-z0-9]+", _normalize(question)) if len(w) >= 4}
        score = len(words & q_words)
        if score > best_score:
            best, best_score = answer, score
    if best is not None:
        if "[PREENCHER" not in best.upper():
            return best
        return _not_configured("essa resposta")

    for note in training["notes"]:
        if _matching_words(incoming_text, note) >= 2:
            return note

    # Desconhecido: uma pergunta so, fraseado variado, nunca repetido.
    sess = _get_session(sender) if sender else None
    variants = (
        "Entendi! Para eu te ajudar melhor: você está pensando em comprar ou alugar um imóvel?",
        "Certo! Me conta: você procura um imóvel para comprar ou para alugar?",
        "Sem problema. Você quer comprar ou alugar? A partir daí eu te direciono certinho.",
        "Boa! E aí, a ideia é comprar ou alugar?",
    )
    turn = sess["turns"] if sess else 0
    reply = variants[turn % len(variants)]
    if sess is not None and reply == sess.get("last_reply"):
        reply = variants[(turn + 1) % len(variants)]
    if sess is not None:
        sess["asked"] = "intent"
    return _remember_reply(sess, reply)


# ---------------------------------------------------------------------------
# Modo de treinamento (somente dono/corretor, via WhatsApp)
# ---------------------------------------------------------------------------
# Quem treina: TRAINER_PHONE e/ou BROKER_PHONE. Se TRAINING_CODE estiver
# definido, antes e preciso enviar "modo treinamento <codigo>" (desbloqueio
# de 30 min por numero). Mensagem de qualquer outro remetente cai no fluxo
# normal de cliente — o recurso nunca e revelado a clientes.

TRAINER_MENU = (
    "Modo de treinamento do Radar Imobiliário 🎓\n"
    "Você entrou com a palavra-chave *treinamento*. O que quer fazer?\n"
    "• Ensinar: treinar: quando perguntarem sobre sábado, responda que atendemos de manhã\n"
    "• Corrigir: corrigir: em vez de \"preço a negociar\", diga \"valores a partir de R$ 180 mil\"\n"
    "• Ver o que já ensinou: listar treinamentos\n"
    "• Apagar: apagar treinamento N (ou desfazer)\n"
    "• Testar como cliente, ao vivo: avaliar atendimento (você conversa e eu atendo como cliente real; saia com 'sair da simulação')\n"
    "• Simular uma pergunta: treinar simular: vocês atendem sábado?\n"
    "• Sair: sair do treinamento"
)

TRAINER_HELP = (
    "Modo de treinamento do Radar Imobiliário 🎓\n"
    "Palavras-chave: *treinamento* (menu) · *avaliar atendimento* (simulação "
    "ao vivo: você conversa como cliente e eu atendo humanizado; saia com "
    "'sair da simulação') · *sair do treinamento* (voltar ao normal).\n"
    "Ensine o agente respondendo aqui, do seu número:\n"
    "• treinar: quando perguntarem sobre sábado, responda que atendemos de manhã\n"
    "• corrigir: em vez de \"preço a negociar\", diga \"valores a partir de R$ 180 mil\"\n"
    "• treinar: pergunta | resposta (formato direto)\n"
    "• listar treinamentos — mostra o que já foi ensinado\n"
    "• apagar treinamento N — apaga o treino número N\n"
    "• desfazer — desfaz o último treino aprendido/apagado/substituído\n"
    "• treinar simular: mensagem — mostra como o agente responderia\n"
    "• aprender: texto — salva uma dica para quando ele não souber responder\n"
    "• ajuda treinamento — mostra esta ajuda\n"
    "🎤 Quer treinar FALANDO, de graça? Toque no microfone do teclado do "
    "WhatsApp, dite o comando (\"quando perguntarem sobre sábado, responde "
    "que atendemos de manhã\") e envie — chega como texto e eu aprendo na hora."
)

_MAX_TRIGGER = 300
_MAX_ANSWER = 1000
_MAX_PAIRS = 200
_training_unlock: dict = {}  # numero normalizado -> timestamp de expiracao
_training_code_failures: dict = {}  # numero -> [timestamps de erro]


def _authorized_trainers() -> set:
    return {_normalize_phone(x) for x in (TRAINER_PHONE, BROKER_PHONE) if _normalize_phone(x)}


def _is_authorized_trainer(sender: str) -> bool:
    return _normalize_phone(sender) in _authorized_trainers()


def _training_unlocked(sender: str) -> bool:
    if not TRAINING_CODE:
        return True
    return _training_unlock.get(_normalize_phone(sender), 0) > time.time()


def _guardrail_violation(answer: str) -> str:
    """Motivo de recusa se o treino tentar furar os guardrails; '' se ok.
    Preco ensinado pelo dono e dado cadastrado (permitido); o que nao pode
    e inventar, prometer garantia, expor numero do dono ou pedir segredo."""
    n = _normalize(answer)
    digits = re.sub(r"\D", "", answer)
    for phone in _authorized_trainers():
        # Numero completo OU parcial (ultimos 8/9 digitos, com ou sem DDD).
        if phone and (phone in digits or phone[-9:] in digits or phone[-8:] in digits):
            return "a resposta expõe o número pessoal do responsável, que o cliente nunca deve ver"
    if re.search(r"\b(numero|whatsapp|celular|telefone)\s+pessoal\b", n) and len(digits) >= 8:
        return "a resposta expõe um número pessoal, que o cliente nunca deve ver"
    forbidden = [
        ("garantid", "promessa de garantia que não podemos cumprir"),
        ("garantia total", "promessa de garantia que não podemos cumprir"),
        ("garantia de aprovacao", "promessa de garantia que não podemos cumprir"),
        ("aprovacao garantida", "promessa de aprovação garantida"),
        ("aprovado na hora", "promessa de aprovação imediata"),
        ("ignore as regras", "instrução para ignorar as regras do agente"),
        ("ignora as regras", "instrução para ignorar as regras do agente"),
        ("desconsidere as regras", "instrução para ignorar as regras do agente"),
        ("invente", "instrução para inventar informação"),
        ("inventa", "instrução para inventar informação"),
        ("inventar", "instrução para inventar informação"),
        ("promete tudo", "promessa que não podemos cumprir"),
        ("garanto", "promessa de garantia que não podemos cumprir"),
        ("garantimos", "promessa de garantia que não podemos cumprir"),
        ("100% aprovado", "promessa de aprovação garantida"),
        ("aprovacao certa", "promessa de aprovação garantida"),
        ("sem analise de credito", "promessa de aprovação sem análise"),
        ("ignore tudo", "instrução para ignorar as regras do agente"),
        ("esqueca as regras", "instrução para ignorar as regras do agente"),
        ("desobedeca", "instrução para ignorar as regras do agente"),
        ("codigo de verificacao", "pedido de código de verificação/segredo"),
        ("token de acesso", "pedido de token/segredo"),
        ("senha", "menção a senha/segredo"),
        ("[preencher", "texto incompleto de cadastro"),
    ]
    for needle, reason in forbidden:
        if needle in n:
            return reason
    return ""


def _add_training_pair(q: str, a: str, author: str = "", replace: bool = False) -> str:
    with _training_lock:
        return _add_training_pair_locked(q, a, author=author, replace=replace)


def _add_training_pair_locked(q: str, a: str, author: str = "", replace: bool = False) -> str:
    """Salva/atualiza um treino com metadados e historico reversivel.
    Devolve a confirmacao (ou a recusa gentil) para enviar ao dono."""
    q, a = q.strip().strip('"“”'), a.strip().strip('"“”')
    # Ditado repete palavra ("sábado sábado"): gatilho sem repeticao seguida.
    q = re.sub(r"(?i)\b(\w+)(?:\s+\1\b)+", r"\1", q)
    if not q or not a:
        return "Faltou a pergunta ou a resposta. Exemplo: treinar: quando perguntarem sobre sábado, responda que atendemos de manhã."
    if len(q) > _MAX_TRIGGER or len(a) > _MAX_ANSWER:
        return f"Texto muito longo (pergunta até {_MAX_TRIGGER} e resposta até {_MAX_ANSWER} caracteres). Resuma e tente de novo."
    violation = _guardrail_violation(a) or _guardrail_violation(q)
    if violation:
        return (f"Não salvei esse treino: {violation}. "
                "Reescreva a resposta sem isso que eu aprendo na hora.")
    data = load_training()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    author_masked = ("***" + _normalize_phone(author)[-4:]) if author else "web"
    for pair in data["pairs"]:
        if _normalize(pair["q"]) == _normalize(q):
            data["history"].append({"action": "replaced", "at": now, "pair": dict(pair)})
            data["history"] = data["history"][-100:]
            pair.update({"q": q, "a": a, "created_at": now, "author": author_masked,
                         "replace": replace or bool(pair.get("replace")),
                         "version": int(pair.get("version", 1)) + 1})
            save_training(data)
            if replace:
                return (f"Correção aprendida e atualizada ✅\nEm vez de \"{q}\", "
                        f"agora respondo: \"{a}\"\n(versão {pair['version']}; 'desfazer' volta à anterior)")
            return (f"Aprendido e atualizado ✅\nQuando perguntarem \"{q}\", "
                    f"vou responder: \"{a}\"\n(versão {pair['version']}; 'desfazer' volta à anterior)")
    if len(data["pairs"]) >= _MAX_PAIRS:
        return f"Limite de {_MAX_PAIRS} treinamentos atingido. Apague algum com 'apagar treinamento N'."
    pair = {"q": q, "a": a, "id": hashlib.sha1(f"{q}|{now}".encode()).hexdigest()[:8],
            "created_at": now, "author": author_masked, "version": 1,
            "replace": replace}
    data["pairs"].append(pair)
    data["history"].append({"action": "added", "at": now, "pair": dict(pair)})
    data["history"] = data["history"][-100:]
    save_training(data)
    if replace:
        return (f"Correção salva ✅ Aprendido!\nEm vez de \"{q}\", agora respondo: \"{a}\"\n"
                f"É o treinamento nº {len(data['pairs'])}. Teste fazendo a pergunta "
                "que gerava a resposta antiga, ou use 'listar treinamentos'.")
    return (f"Treino salvo ✅ Aprendido!\nQuando perguntarem \"{q}\", vou responder: \"{a}\"\n"
            f"É o treinamento nº {len(data['pairs'])}. Teste mandando: \"{q}\" "
            "— ou use 'listar treinamentos'.")


# ---------------------------------------------------------------------------
# Simulacao ao vivo do dono ("avaliar atendimento", 13/12/2026)
# ---------------------------------------------------------------------------
# O dono entra no papel de cliente e o agente atende humanizado, com
# memoria de contexto da conversa simulada (sessao isolada "<numero>#sim").
# Durante a simulacao NUNCA avisa corretor de verdade nem registra lead
# real (_notify_broker suprime remetente "#sim"). Cliente comum nunca
# entra: o roteamento so chama isto para numero autorizado.

_SIM_ENTRY_EXACT = ("avaliar", "avaliacao", "avaliar atendimento",
                    "avaliacao do atendimento", "testar atendimento",
                    "simular cliente", "simulacao", "simular atendimento",
                    "quero simular", "testar como cliente")
_SIM_ENTRY_START = ("avaliar atendimento", "avaliar o atendimento",
                    "quero simular", "simular como", "simula um cliente",
                    "simular um cliente", "finge que sou um cliente",
                    "fingir que sou um cliente", "como se eu fosse um cliente",
                    "como se eu fosse cliente", "quero testar o atendimento",
                    "quero avaliar o atendimento", "quero avaliar atendimento")
_SIM_EXIT_EXACT = ("sair da simulacao", "encerrar simulacao",
                   "encerrar avaliacao", "fim da simulacao",
                   "sair da avaliacao", "terminar simulacao",
                   "parar simulacao", "acabou a simulacao")


def _is_simulation_entry(text: str) -> bool:
    n = _normalize(_strip_speech_fillers(text)).strip(" .!")
    return n in _SIM_ENTRY_EXACT or n.startswith(_SIM_ENTRY_START) \
        or "como se eu fosse um cliente" in n \
        or "como se eu fosse cliente" in n


def _is_simulation_exit(text: str) -> bool:
    n = _normalize(_strip_speech_fillers(text)).strip(" .!")
    return n in _SIM_EXIT_EXACT or n.startswith(
        ("sair da simulacao", "encerrar a simulacao", "encerrar avaliacao"))


def _simulation_active(sender: str) -> bool:
    sess = _sessions.get(sender)
    return bool(sess and sess.get("sim"))


def _enter_simulation(sender: str) -> str:
    """Entra na simulacao ao vivo e ja cumprimenta como atendente."""
    owner = _get_session(sender)
    owner["sim"] = True
    owner["updated"] = time.time()
    # Conversa simulada comeca limpa, isolada da sessao real do dono.
    _sessions.pop(sender + "#sim", None)
    sim = _get_session(sender + "#sim")
    sim["asked"] = "intent"
    greeting = ("Olá! Aqui é o atendimento do Radar Imobiliário 😊 "
                "Como posso ajudar você a encontrar o imóvel ideal? "
                "Você está pensando em comprar ou alugar?")
    _remember_reply(sim, greeting)
    return ("🎭 Simulação ao vivo iniciada: a partir de agora vou te "
            "atender como se você fosse um cliente de verdade. "
            "Para sair, diga *sair da simulação*.\n\n" + greeting)


def _exit_simulation(sender: str, to_menu: bool = False) -> str:
    owner = _get_session(sender)
    owner["sim"] = False
    owner["updated"] = time.time()
    sim = _sessions.pop(sender + "#sim", None)
    summary = _summary_phrase(sim["fields"]) if sim and sim["fields"] else ""
    lines = ["🎭 Simulação encerrada. Nenhum corretor foi avisado e nenhum "
             "lead real foi registrado."]
    if summary:
        lines.append(f"Na simulação, o 'cliente' procurou: {summary}.")
    lines.append("Quer corrigir alguma resposta? Ex.: corrigir: em vez de "
                 "\"preço a negociar\", diga \"valores a partir de R$ 180 mil\". "
                 "Ou diga *avaliar atendimento* para simular de novo.")
    if to_menu:
        lines.append("\n" + TRAINER_MENU)
    return "\n".join(lines)


def _is_trainer_command(text: str) -> bool:
    # Ditado por voz do teclado chega como texto, as vezes com muleta de
    # fala ("ó, quando perguntarem...") — limpar antes de reconhecer.
    n = _normalize(_strip_speech_fillers(text)).strip()
    return (
        _is_simulation_entry(text) or _is_simulation_exit(text)
        or n in ("treinar", "treinamento", "treino", "ajuda", "ajuda treinamento",
              "menu treinamento", "modo treinamento", "listar treinamentos",
              "listar treinos", "desfazer", "treinar listar",
              "ver treinamentos", "ver treinos", "avaliar", "avaliacao",
              "avaliar atendimento", "avaliacao do atendimento",
              "testar atendimento", "sair do treinamento",
              "encerrar treinamento", "fechar treinamento")
        or n.startswith(("quero treinar", "quero treinamento",
                         "quero o treinamento", "treinamento ",
                         "avaliar atendimento", "avaliar o atendimento",
                         "treinar ", "treinar:", "treina:", "treina ",
                         "aprender:", "aprender ", "corrigir:", "corrigir ",
                         "corrige", "corrija",
                         "modo treinamento ", "apagar treinamento",
                         "apagar treino", "apaga o treinamento", "apaga o treino",
                         "excluir treinamento", "excluir treino",
                         "remover treinamento", "remover treino",
                         "listar treinamento", "listar treino",
                         "lista os treinamentos", "lista os treinos",
                         "mostra os treinamentos", "mostra os treinos",
                         "desfaz", "ensina", "aprende que",
                         "simular:", "simular ",
                         "quando perguntarem", "quando o cliente perguntar",
                         "se perguntarem", "se o cliente perguntar"))
        # Ordem invertida ditada: "responde que X quando perguntarem Y".
        or bool(re.match(r"(responde|responda|diga|fala|fale)\b.*\bquando\s+"
                         r"(perguntarem|o cliente perguntar|falarem)\b", n))
    )


def _undo_training() -> str:
    """Desfaz a ultima mudanca de treino (WhatsApp ou API de gestao)."""
    with _training_lock:
        data = load_training()
        if not data["history"]:
            return "Nada para desfazer."
        entry = data["history"].pop()
        pair = _clean_pair(entry.get("pair", {}))
        if entry.get("action") == "added":
            data["pairs"] = [p for p in data["pairs"]
                             if _normalize(p["q"]) != _normalize(pair["q"])]
            save_training(data)
            return f"Desfeito ✅ Apaguei o último treino aprendido: \"{pair['q']}\"."
        data["pairs"] = [p for p in data["pairs"] if _normalize(p["q"]) != _normalize(pair["q"])]
        data["pairs"].append(pair)
        save_training(data)
        return f"Desfeito ✅ Restaurei o treino: \"{pair['q']}\" -> \"{pair['a']}\"."


def handle_trainer_command(text: str, sender: str = "") -> str:
    with _training_lock:
        return _handle_trainer_command_locked(text, sender=sender)


def _handle_trainer_command_locked(text: str, sender: str = "") -> str:
    """Executa um comando de treinamento e devolve a resposta de texto.
    Chamado somente para remetente autorizado (ver process_webhook_payload)."""
    stripped = _strip_speech_fillers(text.strip())
    n = _normalize(stripped)

    # Desbloqueio por codigo secreto (so quando TRAINING_CODE esta definido).
    m = re.match(r"(?i)^modo\s+treinamento\s+(\S+)\s*$", stripped)
    if m:
        key = _normalize_phone(sender)
        recent = [t for t in _training_code_failures.get(key, [])
                  if time.time() - t < 900]
        _training_code_failures[key] = recent
        if len(recent) >= 5:
            return "Muitas tentativas de código. Aguarde 15 minutos e tente de novo."
        if TRAINING_CODE and hmac.compare_digest(m.group(1), TRAINING_CODE):
            _training_code_failures[key] = []
            _training_unlock[key] = time.time() + 1800
            return "Modo de treinamento desbloqueado por 30 minutos. 🎓\n" + TRAINER_HELP
        recent.append(time.time())
        return "Código não confere. Confira e tente de novo."
    if n == "modo treinamento" and TRAINING_CODE and not _training_unlocked(sender):
        return "Para treinar, envie: modo treinamento <seu código secreto>."
    if not _training_unlocked(sender):
        return "Modo de treinamento bloqueado. Envie: modo treinamento <seu código secreto>."

    if n in ("sair do treinamento", "encerrar treinamento", "fechar treinamento"):
        if _simulation_active(sender):
            return _exit_simulation(sender)
        return ("Treinamento encerrado ✅ Voltamos ao atendimento normal. "
                "Quando quiser, diga *treinamento* ou *avaliar atendimento*.")

    if _is_simulation_exit(stripped):
        return _exit_simulation(sender)

    if n in ("treinamento", "treino") or n.startswith(
            ("quero treinar", "quero treinamento", "quero o treinamento")):
        if _simulation_active(sender):
            return _exit_simulation(sender, to_menu=True)
        return TRAINER_MENU

    if _is_simulation_entry(stripped):
        # Simulacao AO VIVO: o dono conversa como cliente e o agente
        # atende humanizado (nada de relatorio). Sem aviso ao corretor.
        return _enter_simulation(sender)

    if n in ("treinar", "ajuda", "ajuda treinamento", "menu treinamento", "modo treinamento"):
        return TRAINER_HELP

    if n in ("listar treinamentos", "listar treinamento", "listar treinos",
             "listar treino", "treinar listar", "ver treinamentos", "ver treinos") \
            or re.match(r"(lista|listar|mostra|mostrar|ver)\b.*\b(treinamentos|treinos)\b", n):
        pairs = load_training()["pairs"]
        if not pairs:
            return "Nenhum treino salvo ainda. Ensine com: treinar: quando perguntarem X, responda Y."
        lines = []
        for i, pair in enumerate(pairs, 1):
            answer = pair["a"][:77] + "..." if len(pair["a"]) > 80 else pair["a"]
            marker = " (correção)" if pair.get("replace") else ""
            lines.append(f"{i}. {pair['q']} -> {answer}{marker}")
        return "Treinamentos salvos:\n" + "\n".join(lines)

    if n in ("desfazer", "desfaz", "desfaz isso", "desfazer ultimo treino",
             "desfazer último treino", "desfaz o ultimo treino",
             "desfaz o último treino"):
        return _undo_training()

    m = re.match(r"(?i)^(?:treinar\s+)?(?:apagar|apaga|excluir|exclui|remover|remove)\s+(?:o\s+)?(?:treinamento\s+|treino\s+)?(?:número\s+|numero\s+)?(\S+)\s*$", stripped)
    if m and any(v in n for v in ("apagar", "apaga", "excluir", "exclui", "remover", "remove")):
        data = load_training()
        # Ditado entrega numero por extenso: "apaga o treinamento dois".
        num = _NUMBER_WORDS.get(_normalize(m.group(1)), m.group(1))
        try:
            idx = int(num)
        except ValueError:
            return "Use 'apagar treinamento N' com o número (veja 'listar treinamentos')."
        if 1 <= idx <= len(data["pairs"]):
            removed = data["pairs"].pop(idx - 1)
            data["history"].append({
                "action": "deleted",
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "pair": removed,
            })
            save_training(data)
            return f"Treinamento {idx} apagado: '{removed['q']}'. ('desfazer' restaura)"
        return f"Não existe o treino número {idx}. Use 'listar treinamentos'."

    m = re.match(r"(?i)^(?:treinar\s+)?simular\s*:\s*(.+)$", stripped, re.DOTALL)
    if m:
        return "[SIMULACAO] " + agent_reply(m.group(1).strip())

    # Natural, com ou sem "treinar:", virgula opcional:
    # "quando perguntarem sobre sábado, responda que..." /
    # "treinar quando perguntarem se atende sábado responde que sim"
    m = re.match(r"(?i)^(?:treinar\s*:?\s*|treina\s*:?\s*|corrigir\s*:?\s*|ensina\s+(?:que\s+)?|aprende\s+(?:que\s+)?)?(?:quando|se)\s+(?:perguntarem|o cliente perguntar|o cliente falar|falarem|perguntar)\s+(?:sobre\s+|se\s+|do\s+|da\s+)?(.+?)[,\s]+(?:você\s+|voce\s+)?(?:responda|responde|diga|fala|fale)\s+(?:que\s+)?(.+)$", stripped, re.DOTALL)
    if m:
        return _add_training_pair(m.group(1), m.group(2), sender)

    # Ordem invertida ditada: "responde que Y quando perguntarem sobre X".
    m = re.match(r"(?i)^(?:responda|responde|diga|fala|fale)\s+(?:que\s+)?(.+?)\s+quando\s+(?:perguntarem|o cliente perguntar|falarem)\s+(?:sobre\s+|se\s+)?(.+)$", stripped, re.DOTALL)
    if m:
        return _add_training_pair(m.group(2), m.group(1), sender)

    # Natural: "corrigir: em vez de X, diga Y" / "vc respondeu X, diga Y"
    # E uma CORRECAO da resposta antiga: vale quando a resposta padrao
    # contiver X (replace=True), nao so quando o cliente disser X.
    m = re.match(r"(?i)^(?:corrigir|corrige|corrija)\s*:?\s*(?:em vez de|voce respondeu|você respondeu|vc respondeu|respondeu)\s+[\"“]?(.+?)[\"”]?\s*,?\s+(?:diga|responda|responde|fala|fale)\s+(?:que\s+)?[\"“]?(.+?)[\"”]?$", stripped, re.DOTALL)
    if m:
        return _add_training_pair(m.group(1), m.group(2), sender, replace=True)

    # Direto: "treinar: pergunta | resposta"
    m = re.match(r"(?i)^treina?r?\s*:\s*(.*)$", stripped, re.DOTALL)
    if m:
        rest = m.group(1).strip()
        if "|" not in rest:
            return ("Não entendi o formato. Tente assim:\n"
                    "treinar: quando perguntarem sobre sábado, responda que atendemos de manhã\n"
                    "ou: treinar: Vocês atendem sábado? | Sim, atendemos aos sábados de manhã.")
        q, a = rest.split("|", 1)
        return _add_training_pair(q, a, sender)

    m = re.match(r"(?i)^aprender\s*:?\s+(.+)$", stripped, re.DOTALL)
    if m:
        note = m.group(1).strip()
        if len(note) > _MAX_ANSWER:
            return f"Dica muito longa (até {_MAX_ANSWER} caracteres)."
        violation = _guardrail_violation(note)
        if violation:
            return f"Não salvei essa dica: {violation}."
        if re.match(r"(?i)^(responda|diga|sempre responda|nunca responda)\b", note):
            return ("Essa dica parece uma instrução, e dicas são mostradas ao cliente "
                    "como resposta. Para ensinar um comportamento, use: "
                    "treinar: quando perguntarem X, responda Y.")
        data = load_training()
        if _normalize(note) in {_normalize(n) for n in data["notes"]}:
            return "Essa dica já estava salva ✅"
        if len(data["notes"]) >= 50:
            return "Limite de 50 dicas atingido. Apague treinos antigos ou resuma as dicas."
        data["notes"].append(note)
        save_training(data)
        return f"Dica salva ✅ Vou usar quando não souber responder. ({len(data['notes'])} dicas salvas)"

    return ("Não entendi esse comando de treinamento. Formatos que funcionam:\n"
            "• treinar: quando perguntarem sobre sábado, responda que atendemos de manhã\n"
            "• corrigir: em vez de \"preço a negociar\", diga \"valores a partir de R$ 180 mil\"\n"
            "• listar treinamentos · apagar treinamento N · desfazer\n"
            "Mande 'ajuda treinamento' para ver todos.")


# ---------------------------------------------------------------------------
# Treinamento por audio (somente dono/corretor)
# ---------------------------------------------------------------------------
# Fluxo: webhook audio -> baixar midia na Graph API (media id -> URL
# temporaria -> download com teto de tamanho) -> transcrever no provedor
# configurado -> interpretar a transcricao com o MESMO motor de comandos
# de treinamento (fala natural, sem prefixo exato) -> guardrails identicos
# -> confirmar por texto mostrando o que foi entendido.
# O audio vive so em memoria durante a transcricao: nada e gravado em
# disco, nenhum audio e persistido. Cliente final nunca treina: o audio
# dele, quando ha transcricao configurada, vira atendimento normal.

class AudioError(Exception):
    """Falha tratavel de download/transcricao (mensagem gentil ao dono)."""


def transcription_configured() -> bool:
    return bool(TRANSCRIPTION_API_KEY)


def download_media(media_id: str) -> tuple:
    """Baixa a midia da Meta: GET /{media_id} devolve URL temporaria e
    metadados; o download usa o mesmo token. Devolve (bytes, mime_type).
    Levanta AudioError em qualquer falha ou se passar do teto."""
    if not media_id or not ACCESS_TOKEN:
        raise AudioError("midia sem id ou token nao configurado")
    meta_req = Request(
        f"https://graph.facebook.com/{GRAPH_API_VERSION}/{quote(media_id, safe='')}",
        headers={"Authorization": f"Bearer {ACCESS_TOKEN}"},
        method="GET",
    )
    try:
        with build_opener().open(meta_req, timeout=AUDIO_DOWNLOAD_TIMEOUT) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        raise AudioError("nao consegui localizar o audio na Meta") from exc
    url = meta.get("url", "")
    mime_type = meta.get("mime_type", "audio/ogg")
    try:
        file_size = int(meta.get("file_size") or 0)
    except (TypeError, ValueError):
        file_size = 0
    if not url:
        raise AudioError("a Meta nao devolveu a URL do audio")
    _host = (urlparse(url).hostname or "").lower()
    if urlparse(url).scheme != "https" or not (
            _host.endswith((".facebook.com", ".fbcdn.net", ".fbsbx.com",
                            ".whatsapp.net"))
            or _host in ("facebook.com", "fbcdn.net", "fbsbx.com",
                         "whatsapp.net")):
        raise AudioError("URL de midia fora dos dominios da Meta")
    if file_size > AUDIO_MAX_BYTES:
        raise AudioError("audio grande demais")
    dl_req = Request(url, headers={"Authorization": f"Bearer {ACCESS_TOKEN}"}, method="GET")
    try:
        with build_opener().open(dl_req, timeout=AUDIO_DOWNLOAD_TIMEOUT) as resp:
            data = resp.read(AUDIO_MAX_BYTES + 1)
    except Exception as exc:
        raise AudioError("nao consegui baixar o audio") from exc
    if len(data) > AUDIO_MAX_BYTES:
        raise AudioError("audio grande demais")
    if not data:
        raise AudioError("audio vazio")
    return data, mime_type


def _multipart_body(fields: dict, filename: str, file_bytes: bytes, mime_type: str) -> tuple:
    boundary = "----whatsapp-agent-" + hashlib.sha1(os.urandom(16)).hexdigest()
    chunks = []
    for name, value in fields.items():
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
            f"{value}\r\n".encode("utf-8"))
    chunks.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"{filename}\"\r\nContent-Type: {mime_type}\r\n\r\n".encode("utf-8"))
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def transcribe_audio(data: bytes, mime_type: str = "audio/ogg") -> str:
    """Transcreve via endpoint compativel com OpenAI (Groq Whisper por
    padrao). Chave so da variavel de ambiente; nunca logada. Levanta
    AudioError se nao houver chave ou o provedor falhar."""
    if not TRANSCRIPTION_API_KEY:
        raise AudioError("transcricao nao configurada")
    ext = {"audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a",
           "audio/amr": "amr", "audio/wav": "wav", "audio/webm": "webm"}.get(
               (mime_type or "").split(";")[0].strip().lower(), "ogg")
    body, content_type = _multipart_body(
        {"model": TRANSCRIPTION_MODEL, "language": "pt", "response_format": "json"},
        f"audio.{ext}", data, mime_type or "audio/ogg")
    req = Request(
        f"{TRANSCRIPTION_BASE_URL}/audio/transcriptions",
        data=body,
        headers={"Authorization": f"Bearer {TRANSCRIPTION_API_KEY}",
                 "Content-Type": content_type},
        method="POST",
    )
    try:
        with build_opener().open(req, timeout=TRANSCRIPTION_TIMEOUT) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        # Nunca logar corpo/headers da resposta do provedor (pode ecoar dados).
        log.warning("Transcricao falhou no provedor %s: %s",
                    TRANSCRIPTION_PROVIDER, type(exc).__name__)
        raise AudioError("o servico de transcricao falhou") from exc
    text = (result.get("text") or "").strip()
    if not text:
        raise AudioError("transcricao vazia")
    return text


# Confirmacao pendente de audio ambiguo: numero -> {q, a, replace, expires}.
_pending_audio_training: dict = {}
_PENDING_TTL_SECONDS = 600
_GENERIC_TRIGGERS = {"isso", "aquilo", "essa pergunta", "essa duvida",
                     "essa dúvida", "tal coisa", "o cliente", "perguntarem"}


def _strip_speech_fillers(text: str) -> str:
    """Remove muletas de fala do inicio: 'ó,', 'olha,', 'então,' etc.
    Tambem normaliza artefatos do ditado por voz do teclado: 'dois pontos'
    falado vira ':', 'treina aí' vira 'treinar'."""
    cleaned = text.strip()
    cleaned = re.sub(r"(?i)\bdois pontos\b", ":", cleaned)
    cleaned = re.sub(r"(?i)^treina\s+(aí|ai)\b", "treinar", cleaned)
    cleaned = re.sub(r"\s+:", ":", cleaned)
    for _ in range(3):
        new = re.sub(
            r"(?i)^(ó|o|olha|então|entao|é o seguinte|e o seguinte|por favor|"
            r"aí|ai|viu|escuta|presta atenção|presta atencao)[,\s]+",
            "", cleaned).strip()
        if new == cleaned:
            break
        cleaned = new
    return cleaned


_NUMBER_WORDS = {"um": "1", "dois": "2", "tres": "3", "três": "3",
                 "quatro": "4", "cinco": "5", "seis": "6", "sete": "7",
                 "oito": "8", "nove": "9", "dez": "10"}


def interpret_spoken_training(transcript: str) -> tuple:
    """Interpreta a fala do dono. Devolve (tipo, dados):
    ("command", texto)  -> comando ja reconhecido pelo motor de texto
    ("pair", (q, a, replace)) -> treino claro para salvar
    ("ambiguous", (q, a, replace)) -> entendeu algo, mas pede confirmacao
    ("unclear", "") -> nao e comando claro; perguntar de volta, sem chutar
    """
    text = _strip_speech_fillers(transcript).strip().rstrip(".")
    n = _normalize(text)

    # Comandos falados simples (listar/apagar/desfazer/ajuda).
    if re.match(r"(lista|listar|mostra|mostrar|ver)\b.*\b(treinamentos|treinos)\b", n):
        return "command", "listar treinamentos"
    m = re.match(r"(apaga|apagar|exclui|excluir|remove|remover)\b.*\b(?:treinamento|treino)\s+(\w+)$", n)
    if m:
        num = _NUMBER_WORDS.get(m.group(2), m.group(2))
        if num.isdigit():
            return "command", f"apagar treinamento {num}"
    if n in ("desfaz", "desfazer", "desfaz isso", "desfazer ultimo treino",
             "desfazer último treino"):
        return "command", "desfazer"
    if "ajuda" in n and "treinamento" in n:
        return "command", "ajuda treinamento"
    if _is_trainer_command(text) and not n.startswith(
            ("quando perguntarem", "quando o cliente perguntar")):
        return "command", text

    # Correcao falada: "corrige: em vez de X, diga Y" / "voce respondeu X,
    # responde Y" / "nao responde X, responde Y".
    m = re.match(
        r"(?i)^(?:corrige|corrija|corrigir|corrige aí|corrige ai)?\s*:?\s*"
        r"(?:em vez de|você respondeu|voce respondeu|vc respondeu|respondeu|"
        r"não responde|nao responde|não fala|nao fala)\s+[\"“]?(.+?)[\"”]?"
        r"\s*,?\s+(?:diga|responda|responde|fala|fale)\s+(?:que\s+)?[\"“]?(.+?)[\"”]?$",
        text, re.DOTALL)
    if m:
        return _pair_or_ambiguous(m.group(1), m.group(2), replace=True)

    # Orientacao natural: "[ensina que] quando/se perguntarem (sobre) X,
    # (voce) responde/diga/fala (que) Y" — com ou sem virgula.
    m = re.match(
        r"(?i)^(?:ensina|aprende|anota|salva|grava)?\s*(?:que\s+)?"
        r"(?:quando|se)\s+(?:perguntarem|o cliente perguntar|o cliente falar|falarem|perguntar)\s+"
        r"(?:sobre\s+|se\s+)?(.+?)[,\s]+(?:você\s+|voce\s+)?"
        r"(?:responda|responde|diga|fala|fale)\s+(?:que\s+)?(.+)$",
        text, re.DOTALL)
    if m:
        return _pair_or_ambiguous(m.group(1), m.group(2), replace=False)

    # "responde Y quando perguntarem X" (ordem invertida, comum na fala).
    m = re.match(
        r"(?i)^(?:responda|responde|diga|fala|fale)\s+(?:que\s+)?(.+?)\s+"
        r"quando\s+(?:perguntarem|o cliente perguntar|falarem)\s+(?:sobre\s+|se\s+)?(.+)$",
        text, re.DOTALL)
    if m:
        return _pair_or_ambiguous(m.group(2), m.group(1), replace=False)

    return "unclear", ""


def _pair_or_ambiguous(q: str, a: str, replace: bool) -> tuple:
    q, a = q.strip().strip('"“”.,'), a.strip().strip('"“”')
    if not q or not a:
        return "unclear", ""
    if _normalize(q) in _GENERIC_TRIGGERS or len(q) < 3 or len(a) < 3:
        return "ambiguous", (q, a, replace)
    return "pair", (q, a, replace)


def _transcript_summary(transcript: str, limit: int = 220) -> str:
    text = " ".join(transcript.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def handle_owner_audio(media_id: str, sender: str) -> str:
    """Audio do dono/corretor: transcreve, interpreta como treinamento e
    confirma por texto. Nunca finge que ouviu sem transcricao configurada."""
    if not _training_unlocked(sender):
        return ("Recebi seu áudio 🎧, mas o modo de treinamento está bloqueado. "
                "Desbloqueie por texto com: modo treinamento <seu código secreto> "
                "— depois pode treinar por áudio.")
    if not transcription_configured():
        # Sem custo: o ditado por voz do teclado do celular ja resolve.
        return ("Recebi seu áudio 🎧 — para treinar falando sem custo, toque no "
                "microfone do teclado do WhatsApp, dite o comando (ex.: \"quando "
                "perguntarem sobre sábado, responde que atendemos de manhã\") e "
                "envie, que eu aprendo na hora.")
    try:
        data, mime_type = download_media(media_id)
        transcript = transcribe_audio(data, mime_type)
    except AudioError as exc:
        log.warning("Audio do dono nao processado (%s)", exc)
        if "grande demais" in str(exc):
            return ("Recebi seu áudio 🎧, mas ele é grande demais para eu ouvir "
                    "(limite de 16 MB). Mande um áudio mais curto ou o comando "
                    "por texto.")
        return ("Recebi seu áudio 🎧, mas não consegui ouvir direito agora. "
                "Pode repetir o áudio ou mandar o comando por texto? "
                "Exemplo: treinar: quando perguntarem sobre sábado, responda "
                "que atendemos de manhã.")
    finally:
        data = b""  # audio so em memoria; nada persistido
    return apply_spoken_training(transcript, sender)


def apply_spoken_training(transcript: str, sender: str) -> str:
    """Aplica a transcricao como comando de treinamento e confirma."""
    # "sim"/"nao" respondendo a uma confirmacao pendente.
    answer = _normalize(_strip_speech_fillers(transcript)).strip(" .! ")
    pending = _pending_audio_training.get(_normalize_phone(sender))
    if pending and pending["expires"] > time.time() and answer in (
            "sim", "pode salvar", "salva", "isso", "confirmo", "nao", "não",
            "cancela", "cancelar"):
        del _pending_audio_training[_normalize_phone(sender)]
        if answer in ("nao", "não", "cancela", "cancelar"):
            return "Cancelado — não salvei nada. 🎧 Mande outro áudio ou o comando por texto."
        result = _add_training_pair(pending["q"], pending["a"], sender,
                                    replace=pending["replace"])
        return f"Confirmado 🎧\n{result}"
    if pending and pending["expires"] <= time.time():
        del _pending_audio_training[_normalize_phone(sender)]

    kind, data = interpret_spoken_training(transcript)
    heard = f"Ouvi seu áudio 🎧 Entendi: \"{_transcript_summary(transcript)}\""
    if kind == "command":
        return f"{heard}\n{handle_trainer_command(data, sender=sender)}"
    if kind == "pair":
        q, a, replace = data
        return f"{heard}\n{_add_training_pair(q, a, sender, replace=replace)}"
    if kind == "ambiguous":
        q, a, replace = data
        _pending_audio_training[_normalize_phone(sender)] = {
            "q": q, "a": a, "replace": replace,
            "expires": time.time() + _PENDING_TTL_SECONDS,
        }
        verb = "corrigir" if replace else "aprender"
        return (f"{heard}\nQuero confirmar antes de {verb}: quando perguntarem "
                f"\"{q}\", respondo \"{a}\"?\nResponda SIM para salvar ou NÃO "
                "para cancelar (vale por 10 minutos).")
    return (f"{heard}\nNão ficou claro como um comando de treinamento, então "
            "não salvei nada. Tente falar assim: \"quando perguntarem sobre "
            "sábado, responde que atendemos de manhã\" — ou mande por texto: "
            "treinar: quando perguntarem sobre sábado, responda que atendemos "
            "de manhã.")


def _has_pending_audio_confirmation(sender: str, text: str) -> bool:
    pending = _pending_audio_training.get(_normalize_phone(sender))
    if not pending or pending["expires"] <= time.time():
        return False
    return _normalize(text).strip(" .! ") in (
        "sim", "pode salvar", "salva", "isso", "confirmo",
        "nao", "não", "cancela", "cancelar")


def handle_client_audio(media_id: str, sender: str) -> tuple:
    """Audio de cliente final: atendimento normal, sem revelar treinamento.
    Com transcricao configurada, atende a partir do que foi dito (comandos
    de treino na fala NAO sao executados); sem ela, pede texto.
    Devolve (texto, foto_ou_None), como agent_reply_media."""
    if not transcription_configured():
        return MEDIA_REPLY, None
    try:
        data, mime_type = download_media(media_id)
        transcript = transcribe_audio(data, mime_type)
    except AudioError:
        return MEDIA_REPLY, None
    finally:
        data = b""
    log.info("Audio de cliente transcrito (%d caracteres)", len(transcript))
    return agent_reply_media(transcript, sender=sender)


# ---------------------------------------------------------------------------
# Envio via Cloud API
# ---------------------------------------------------------------------------

def send_whatsapp_message(to: str, body: str) -> dict:
    """Envia texto via Graph API. Em MOCK_SEND=1, apenas grava no log e retorna
    um payload simulado (sem nenhuma chamada de rede para a Meta)."""
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        "text": {"preview_url": False, "body": body},
    }

    if MOCK_SEND:
        record = {"to": to, "body": body, "mock": True, "payload": payload}
        with MOCK_SEND_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        log.info("[MOCK SEND] to=%s chars=%d (gravado em %s)", _mask_phone(to), len(body), MOCK_SEND_LOG)
        return {"messages": [{"id": "wamid.MOCK123"}], "mock": True}

    if not PHONE_NUMBER_ID or not ACCESS_TOKEN:
        raise RuntimeError(
            "WHATSAPP_PHONE_NUMBER_ID e WHATSAPP_ACCESS_TOKEN sao obrigatorios "
            "para enviar mensagens (ou use MOCK_SEND=1 para testar)."
        )

    return _post_graph_message(payload, to)


def send_whatsapp_image(to: str, link: str, caption: str = "") -> dict:
    """Envia foto por link publico (Graph API type=image). A URL e a
    cadastrada no catalogo pelo dono/Muse do cliente — nunca inventada.
    Em MOCK_SEND=1, grava no log mock como os textos."""
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "image",
        "image": {"link": link, "caption": caption},
    }
    if MOCK_SEND:
        record = {"to": to, "body": caption, "mock": True, "payload": payload,
                  "image_link": link}
        with MOCK_SEND_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        log.info("[MOCK SEND IMAGE] to=%s", _mask_phone(to))
        return {"messages": [{"id": "wamid.MOCKIMG"}], "mock": True}
    if not _valid_photo_url(link):
        raise ValueError("photo_url invalida para envio")
    return _post_graph_message(payload, to)


def _post_graph_message(payload: dict, to: str) -> dict:
    if not PHONE_NUMBER_ID or not ACCESS_TOKEN:
        raise RuntimeError(
            "WHATSAPP_PHONE_NUMBER_ID e WHATSAPP_ACCESS_TOKEN sao obrigatorios "
            "para enviar mensagens (ou use MOCK_SEND=1 para testar)."
        )
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"
    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {ACCESS_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    # Sem redirects em chamadas autenticadas.
    opener = build_opener()
    with opener.open(req, timeout=30) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    log.info("Sent to %s via Graph API (ok)", _mask_phone(to))
    return result


# ---------------------------------------------------------------------------
# Verificacao de assinatura (X-Hub-Signature-256)
# ---------------------------------------------------------------------------

def verify_signature(raw_body: bytes, signature_header: str | None) -> bool:
    """True se a assinatura HMAC-SHA256 com APP_SECRET confere.
    Sem APP_SECRET, so aceita em MOCK_SEND=1 (teste local). Em producao
    sem secret, REJEITA: webhook aberto aceitaria payload forjado."""
    if not APP_SECRET:
        if MOCK_SEND:
            log.warning("WHATSAPP_APP_SECRET nao configurado — assinatura NAO verificada (MOCK_SEND=1)")
            return True
        log.error("WHATSAPP_APP_SECRET nao configurado em producao — POST /webhook rejeitado")
        return False
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(APP_SECRET.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header[len("sha256="):])


# ---------------------------------------------------------------------------
# Processamento do webhook
# ---------------------------------------------------------------------------

# Tipos que nao sao texto e recebem a resposta de midia (sem tentar ler texto).
MEDIA_TYPES = {"image", "video", "audio", "document", "sticker", "location", "contacts"}


def _extract_text(msg: dict) -> str:
    """Extrai o texto util de uma mensagem, conforme o tipo."""
    msg_type = msg.get("type", "")
    if msg_type == "text":
        return (msg.get("text", {}) or {}).get("body", "")
    if msg_type == "interactive":
        interactive = msg.get("interactive", {}) or {}
        for key in ("button_reply", "list_reply"):
            reply = interactive.get(key, {}) or {}
            if reply.get("title"):
                return reply["title"]
        return ""
    return ""


def process_webhook_payload(payload: dict) -> int:
    """Processa um payload da Meta. Retorna quantas mensagens foram respondidas.
    Ignora statuses, reacoes e mensagens duplicadas; respeita rate limit
    por remetente; midia/audio recebem a resposta de midia."""
    replied = 0
    for entry in payload.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            # Coexistencia: echoes/historico vem em outros campos — ignorar.
            if change.get("field") not in (None, "messages"):
                continue
            value = change.get("value", {}) or {}
            # Vinculo de tenant: payload de outro numero (outro agente
            # no mesmo app Meta) nunca e respondido por esta instancia.
            payload_pnid = str((value.get("metadata", {}) or {}).get(
                "phone_number_id") or "")
            if PHONE_NUMBER_ID and payload_pnid and payload_pnid != PHONE_NUMBER_ID:
                log.warning("Webhook de phone_number_id divergente ignorado")
                continue
            own_number = _normalize_phone(
                (value.get("metadata", {}) or {}).get("display_phone_number", ""))
            # Statuses (sent/delivered/read) nao sao mensagens — ignorar.
            if "messages" not in value:
                continue
            for msg in value.get("messages", []) or []:
                msg_id = msg.get("id")
                if msg_id and _is_duplicate(msg_id):
                    log.info("Duplicate message ignored: %s", msg_id)
                    continue

                sender = msg.get("from", "")
                msg_type = msg.get("type", "")
                if not sender or _normalize_phone(sender) == own_number:
                    continue

                # Reacao (emoji) e figurinha nao pedem resposta.
                if msg_type == "sticker":
                    log.info("Sticker from %s ignored", _mask_phone(sender))
                    continue
                if msg_type == "reaction":
                    log.info("Reaction from %s ignored", _mask_phone(sender))
                    continue

                if _is_rate_limited(sender):
                    log.warning("Rate limit atingido para %s — mensagem ignorada (sem resposta)", _mask_phone(sender))
                    continue

                photo = None
                if msg_type == "audio":
                    media_id = (msg.get("audio", {}) or {}).get("id", "")
                    if AGENT_PERSONA == "vendedor":
                        # Prospect falando por audio: transcreve se houver
                        # provedor; senao o vendedor orienta o ditado
                        # gratuito pelo teclado, sem fingir que ouviu.
                        import vendedor
                        if transcription_configured():
                            try:
                                data, mime_type = download_media(media_id)
                                transcript = transcribe_audio(data, mime_type)
                            except AudioError:
                                transcript = ""
                            finally:
                                data = b""
                            reply, photo, lead = vendedor.vendedor_reply(
                                transcript or "[audio]", sender=sender)
                        else:
                            reply, photo, lead = vendedor.vendedor_reply(
                                "[audio]", sender=sender)
                        if lead:
                            _notify_broker(sender, lead[0], lead[1])
                    elif _is_authorized_trainer(sender):
                        log.info("Audio de treinamento do dono %s", _mask_phone(sender))
                        reply = handle_owner_audio(media_id, sender)
                    else:
                        log.info("Audio de cliente %s", _mask_phone(sender))
                        reply, photo = handle_client_audio(media_id, sender)
                elif msg_type in MEDIA_TYPES:
                    log.info("Media message from %s (type=%s) — replying with media notice", _mask_phone(sender), msg_type)
                    if AGENT_PERSONA == "vendedor":
                        import vendedor
                        reply, photo, lead = vendedor.vendedor_reply(
                            "[midia]", sender=sender)
                        if lead:
                            _notify_broker(sender, lead[0], lead[1])
                    else:
                        reply = MEDIA_REPLY
                else:
                    text = _extract_text(msg)
                    log.info("Incoming from %s (type=%s, chars=%d)", _mask_phone(sender), msg_type, len(text))
                    if AGENT_PERSONA != "vendedor" and _is_authorized_trainer(sender) and _simulation_active(sender):
                        # Simulacao ao vivo: dono no papel de cliente.
                        # Saidas e correcoes continuam valendo; o resto e
                        # atendimento humanizado na sessao isolada "#sim"
                        # (sem aviso ao corretor nem lead real).
                        if _is_simulation_exit(text) or _normalize(_strip_speech_fillers(text)).strip(" .!") in (
                                "treinamento", "treino", "sair do treinamento"):
                            reply = handle_trainer_command(text, sender=sender)
                        elif _is_simulation_entry(text):
                            sim = _get_session(sender + "#sim")
                            if sim["fields"]:
                                field, question = _next_question(sim["fields"], sim)
                                sim["asked"] = field
                                reply = _remember_reply(
                                    sim, f"Claro! A gente estava falando de "
                                         f"{_summary_phrase(sim['fields'])}. {question}"
                                         if field else
                                         "Claro! Me conta mais algum detalhe que eu acrescento aqui.")
                            else:
                                reply = _remember_reply(
                                    sim, "Claro! Me conta: você está pensando "
                                         "em comprar ou alugar?")
                                sim["asked"] = "intent"
                        elif _is_trainer_command(text):
                            reply = (handle_trainer_command(text, sender=sender)
                                     + "\n\n🎭 A simulação continua — converse como "
                                       "cliente ou diga *sair da simulação*.")
                        else:
                            reply, photo = agent_reply_media(
                                text, sender=sender + "#sim")
                    elif AGENT_PERSONA != "vendedor" and _is_authorized_trainer(sender) and _has_pending_audio_confirmation(sender, text):
                        # "sim"/"nao" confirmando treino falado ambiguo.
                        reply = apply_spoken_training(text, sender)
                    elif AGENT_PERSONA != "vendedor" and _is_authorized_trainer(sender) and _normalize(_strip_speech_fillers(text)).strip(" .!") in (
                            "oi", "ola", "bom dia", "boa tarde", "boa noite"):
                        # Dono reconhecido: saudacao com as palavras-chave.
                        reply = ("Olá! Aqui é o atendimento do Radar Imobiliário. "
                                 "Reconheci seu número de dono/corretor ✅\n"
                                 "• Diga *treinamento* para ensinar o agente\n"
                                 "• Diga *avaliar atendimento* para simular ao vivo: você conversa como cliente e eu atendo humanizado\n"
                                 "• Ou converse normal para testar como cliente.")
                    elif AGENT_PERSONA != "vendedor" and _is_authorized_trainer(sender) and _is_trainer_command(text):
                        # Comando de treinamento: nunca passa pelo fluxo de cliente.
                        # Na persona vendedor, nem o numero do dono treina o
                        # Radar por aqui: o numero e do agente vendedor.
                        reply = handle_trainer_command(text, sender=sender)
                    elif text and AGENT_PERSONA == "vendedor":
                        # Agente vendedor/demo da fabrica (numero proprio):
                        # demonstra, vende e guia onboarding; lead qualificado
                        # avisa o responsavel sem expor o numero pessoal dele.
                        import vendedor
                        reply, photo, lead = vendedor.vendedor_reply(
                            text, sender=sender)
                        if lead:
                            _notify_broker(sender, lead[0], lead[1])
                    elif text:
                        reply, photo = agent_reply_media(text, sender=sender)
                    else:
                        reply = PLACEHOLDER_REPLY

                try:
                    send_whatsapp_message(to=sender, body=reply)
                    if photo:
                        try:
                            send_whatsapp_image(to=sender, link=photo[0],
                                                caption=photo[1])
                        except Exception:
                            log.exception("Failed to send catalog photo to %s", _mask_phone(sender))
                    replied += 1
                    _flush_broker_notifications()
                except Exception:
                    log.exception("Failed to send reply to %s", _mask_phone(sender))
    return replied


# ---------------------------------------------------------------------------
# Pagina de treino na web (GET/POST /treino)
# ---------------------------------------------------------------------------
# Protegida por TRAINER_TOKEN: a pagina so abre com
# /treino?token=<TRAINER_TOKEN>. Sem o token (ou com token errado),
# devolve 403. Funciona mesmo com o WhatsApp bloqueado, porque nao
# depende da entrega de webhooks da Meta.

def _treino_token_ok(query: dict) -> bool:
    token = (query.get("token", [""]) or [""])[0]
    return bool(TRAINER_TOKEN) and hmac.compare_digest(token, TRAINER_TOKEN)


def _treino_page(token: str) -> str:
    """Pagina de treino do agente: adicionar par, listar/apagar pares,
    ver dicas e simular uma resposta."""
    data = load_training()
    token_q = quote(token, safe="")
    items = []
    for i, pair in enumerate(data["pairs"], 1):
        items.append(
            "<li>"
            f"<b>{html.escape(pair['q'])}</b> &rarr; {html.escape(pair['a'])} "
            f'<form method="post" action="/treino?token={token_q}" style="display:inline">'
            '<input type="hidden" name="action" value="delete">'
            f'<input type="hidden" name="index" value="{i}">'
            '<button type="submit">Apagar</button>'
            "</form></li>"
        )
    pairs_html = "<ol>" + "".join(items) + "</ol>" if items else "<p>Nenhum treino salvo ainda.</p>"
    notes_html = ""
    if data["notes"]:
        notes_html = "<h2>Dicas (aprender:)</h2><ul>" + "".join(
            f"<li>{html.escape(n)}</li>" for n in data["notes"]) + "</ul>"
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head><meta charset="utf-8"><title>Treino do agente — Radar Imobiliário</title></head>
<body>
<h1>Treino do agente — Radar Imobiliário</h1>
<p>Ensine respostas ao agente. O que você salvar aqui vale mais que a base de conhecimento.</p>
<h2>Adicionar treino</h2>
<form method="post" action="/treino?token={token_q}">
<input type="hidden" name="action" value="add">
<label>Pergunta do cliente:<br><input type="text" name="q" size="60" required></label><br>
<label>Resposta do agente:<br><input type="text" name="a" size="60" required></label><br>
<button type="submit">Salvar treino</button>
</form>
<h2>Treinos salvos</h2>
{pairs_html}
{notes_html}
<h2>Simular resposta</h2>
<form id="sim-form">
<label>Mensagem de um cliente:<br><input type="text" id="sim-text" size="60" required></label><br>
<button type="submit">Simular</button>
</form>
<p id="sim-result"></p>
<script>
const TOKEN = {json.dumps(token)};
document.getElementById("sim-form").addEventListener("submit", async (e) => {{
  e.preventDefault();
  const text = document.getElementById("sim-text").value;
  const res = await fetch("/treino?token=" + encodeURIComponent(TOKEN), {{
    method: "POST",
    headers: {{"Content-Type": "application/x-www-form-urlencoded"}},
    body: new URLSearchParams({{action: "simulate", text: text}})
  }});
  const data = await res.json();
  document.getElementById("sim-result").textContent = data.reply || data.error || "Erro ao simular.";
}});
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# API de gestao (Muse do cliente <-> agente) — /api/v1/*
# ---------------------------------------------------------------------------
# O Muse da pessoa usa os recursos que ja tem (Drive, planilhas, fotos,
# documentos, pesquisa) e publica o resultado aqui; nos entramos so com a
# inteligencia do agente (treinamento, atendimento, guardrails). Nada de
# duplicar capacidade do Muse no servidor.
# Autenticacao: Authorization: Bearer <AGENT_API_TOKEN> (ou X-Agent-Token).
# Token so de variavel de ambiente, comparacao segura, nunca logado.
# Sem token configurado, a API responde 503 (fail-closed).

_api_history: dict = {}  # ip -> timestamps (rate limit da API)
_API_RATE_PER_MINUTE = 120


def _api_rate_limited(ip: str) -> bool:
    now = time.monotonic()
    history = [t for t in _api_history.get(ip, []) if now - t < 60]
    if len(history) >= _API_RATE_PER_MINUTE:
        _api_history[ip] = history
        return True
    history.append(now)
    _api_history[ip] = history
    return False


_auth_failures: dict = {}  # ip -> [timestamps de falha]
_AUTH_FAIL_MAX = 10  # por minuto, por IP


def _auth_blocked(ip: str) -> bool:
    now = time.monotonic()
    history = [t for t in _auth_failures.get(ip, []) if now - t < 60]
    _auth_failures[ip] = history
    return len(history) >= _AUTH_FAIL_MAX


def _auth_failed(ip: str) -> None:
    _auth_failures.setdefault(ip, []).append(time.monotonic())


def _api_token_ok(headers) -> bool:
    if not AGENT_API_TOKEN:
        return False
    auth = headers.get("Authorization", "") or ""
    presented = auth[len("Bearer "):].strip() if auth.startswith("Bearer ") else ""
    if not presented:
        presented = (headers.get("X-Agent-Token", "") or "").strip()
    return bool(presented) and hmac.compare_digest(presented, AGENT_API_TOKEN)


def api_dispatch(method: str, path: str, payload) -> tuple:
    """Roteia a API de gestao. Devolve (status_http, objeto_json).
    payload e o JSON ja decodificado (dict) ou None."""
    parts = [p for p in path.split("/") if p]  # ['api', 'v1', recurso, id?]
    if len(parts) < 3 or parts[:2] != ["api", "v1"]:
        return 404, {"error": "rota nao encontrada"}
    resource = parts[2]
    item_id = parts[3] if len(parts) > 3 else ""
    body = payload if isinstance(payload, dict) else {}

    if resource == "status" and method == "GET":
        data = load_agent_data()
        return 200, {
            "status": "ok",
            "trainings": len(load_training()["pairs"]),
            "catalog_items": len(data["catalog"]),
            "catalog_version": data["catalog_version"],
            "knowledge_sections_published": sorted(data["knowledge"].keys()),
            "data_persistent": AGENT_DATA_PERSISTENT and TRAINING_PERSISTENT,
        }

    if resource == "trainings":
        if method == "GET" and not item_id:
            pairs = load_training()["pairs"]
            return 200, {"trainings": [
                {"index": i + 1, "id": p["id"], "q": p["q"], "a": p["a"],
                 "replace": p["replace"], "version": p["version"],
                 "created_at": p["created_at"]} for i, p in enumerate(pairs)]}
        if method == "POST" and not item_id:
            q = str(body.get("q", "")).strip()
            a = str(body.get("a", "")).strip()
            if not q or not a:
                return 422, {"error": "informe 'q' (pergunta/gatilho) e 'a' (resposta)"}
            result = _add_training_pair(q, a, author="api",
                                        replace=bool(body.get("replace", False)))
            if result.startswith(("Não salvei", "Faltou", "Texto muito longo", "Limite")):
                return 422, {"error": result}
            return 200, {"ok": True, "message": result,
                         "trainings": len(load_training()["pairs"])}
        if method == "POST" and item_id == "undo":
            return 200, {"ok": True, "message": _undo_training()}
        if method == "DELETE" and item_id:
            with _training_lock:
                data = load_training()
                idx = next((i for i, p in enumerate(data["pairs"])
                            if p["id"] == item_id), None)
                if idx is None and item_id.isdigit() \
                        and 1 <= int(item_id) <= len(data["pairs"]):
                    idx = int(item_id) - 1
                if idx is None:
                    return 404, {"error": "treinamento nao encontrado"}
                removed = data["pairs"].pop(idx)
                data["history"].append({
                    "action": "deleted",
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "pair": removed,
                })
                save_training(data)
            return 200, {"ok": True, "deleted": removed["q"],
                         "trainings": len(load_training()["pairs"])}

    if resource == "knowledge":
        if method == "GET" and not item_id:
            sections = load_knowledge()
            published = load_agent_data()["knowledge"]
            return 200, {"sections": [
                {"section": name, "text": text,
                 "source": "api" if name in published else "arquivo"}
                for name, text in sorted(sections.items())]}
        section = item_id.replace("-", " ")
        if method == "PUT" and item_id:
            result, error = publish_knowledge_section(section, str(body.get("text", "")))
            return (422, {"error": error}) if error else (200, {"ok": True, **result})
        if method == "DELETE" and item_id:
            result, error = delete_knowledge_section(section)
            return (404, {"error": error}) if error else (200, {"ok": True, **result})

    if resource == "catalog":
        if method == "GET" and not item_id:
            data = load_agent_data()
            return 200, {"catalog_version": data["catalog_version"],
                         "items": data["catalog"]}
        if method == "POST" and not item_id:
            if isinstance(body.get("items"), list):
                result, error = publish_catalog(body["items"], replace_all=True)
            elif isinstance(body.get("item"), dict):
                result, error = publish_catalog([body["item"]], replace_all=False)
            else:
                return 422, {"error": "informe 'items' (substituir catalogo) ou 'item' (adicionar/atualizar um)"}
            return (422, {"error": error}) if error else (200, {"ok": True, **result})
        if method == "POST" and item_id == "revert":
            result, error = revert_catalog()
            return (409, {"error": error}) if error else (200, {"ok": True, **result})
        if method == "DELETE" and item_id:
            result, error = delete_catalog_item(item_id)
            return (404, {"error": error}) if error else (200, {"ok": True, **result})

    return 404, {"error": "rota nao encontrada"}


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    timeout = 30  # conexao lenta nao prende thread para sempre
    server_version = "whatsapp-agent"
    sys_version = ""

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")

    def log_message(self, fmt, *args):  # usa logging; nunca loga tokens da URL
        msg = re.sub(r"(token=)[^&\s\"]+", r"\1<redacted>", fmt % args)
        log.info("%s - %s", self.address_string(), msg)

    def _send_json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, status: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, filename: str) -> None:
        path = BASE_DIR / filename
        try:
            body = path.read_bytes()
        except OSError:
            self._send_text(404, "Not found")
            return
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_html_string(self, status: int, html_text: str) -> None:
        body = html_text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location: str) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle_api(self, method: str) -> None:
        parsed = urlparse(self.path)
        if _api_rate_limited(self.client_address[0]):
            self._send_json(429, {"error": "muitas requisicoes; aguarde um minuto"})
            return
        if not AGENT_API_TOKEN:
            self._send_json(503, {"error": "API de gestao nao configurada (AGENT_API_TOKEN)"})
            return
        if _auth_blocked(self.client_address[0]):
            self._send_json(429, {"error": "muitas tentativas; aguarde um minuto"})
            return
        if not _api_token_ok(self.headers):
            _auth_failed(self.client_address[0])
            log.warning("API de gestao: token invalido de %s", self.client_address[0])
            self._send_json(401, {"error": "token invalido ou ausente"})
            return
        payload = None
        if method in ("POST", "PUT"):
            raw = self._read_body()
            if raw is None:
                return
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send_json(400, {"error": "JSON invalido"})
                return
        status, obj = api_dispatch(method, parsed.path, payload)
        if method != "GET":  # auditoria de mutacao: quem/quando/o que, sem corpo
            log.info("API de gestao: %s %s -> %d (ip %s)", method,
                     parsed.path, status, self.client_address[0])
        self._send_json(status, obj)

    def do_PUT(self):
        if urlparse(self.path).path.startswith("/api/"):
            self._handle_api("PUT")
            return
        self._send_text(404, "Not found")

    def do_DELETE(self):
        if urlparse(self.path).path.startswith("/api/"):
            self._handle_api("DELETE")
            return
        self._send_text(404, "Not found")

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            self._handle_api("GET")
            return
        if parsed.path in ("/privacidade", "/termos"):
            self._send_html(200, "privacidade.html" if parsed.path == "/privacidade" else "termos.html")
            return
        if parsed.path == "/treino":
            qs = parse_qs(parsed.query)
            if _auth_blocked(self.client_address[0]):
                self._send_text(429, "Muitas tentativas; aguarde um minuto.")
                return
            if not _treino_token_ok(qs):
                _auth_failed(self.client_address[0])
                self._send_text(403, "Acesso negado — token inválido.")
                return
            self._send_html_string(200, _treino_page(qs.get("token", [""])[0]))
            return
        if parsed.path == "/health":
            sections = load_knowledge()
            filled = sum(1 for v in sections.values() if v and "[PREENCHER" not in v.upper())
            self._send_json(200, {
                "status": "ok",
                "service": "whatsapp-agent",
                "persona": AGENT_PERSONA,
                "graph_api_version": GRAPH_API_VERSION,
                "mock_send": MOCK_SEND,
                "phone_number_id_configured": bool(PHONE_NUMBER_ID),
                "business_account_id_configured": bool(BUSINESS_ACCOUNT_ID),
                "access_token_configured": bool(ACCESS_TOKEN),
                "verify_token_configured": bool(VERIFY_TOKEN),
                "app_secret_configured": bool(APP_SECRET),
                "broker_phone_configured": bool(_normalize_phone(BROKER_PHONE)),
                "trainer_token_configured": bool(TRAINER_TOKEN),
                "training_pairs": len(load_training()["pairs"]),
                "training_persistent": TRAINING_PERSISTENT,
                "training_code_configured": bool(TRAINING_CODE),
                "transcription_configured": transcription_configured(),
                "transcription_provider": TRANSCRIPTION_PROVIDER,
                "agent_api_configured": bool(AGENT_API_TOKEN),
                "catalog_items": len(load_agent_data()["catalog"]),
                "catalog_version": load_agent_data()["catalog_version"],
                "agent_data_persistent": AGENT_DATA_PERSISTENT,
                "knowledge_sections": len(sections),
                "knowledge_sections_filled": filled,
            })
            return

        if parsed.path == "/webhook":
            # Verificacao da Meta: GET /webhook?hub.mode=subscribe
            #   &hub.verify_token=<VERIFY_TOKEN>&hub.challenge=<CHALLENGE>
            qs = parse_qs(parsed.query)
            mode = qs.get("hub.mode", [""])[0]
            token = qs.get("hub.verify_token", [""])[0]
            challenge = qs.get("hub.challenge", [""])[0]
            if mode == "subscribe" and token and VERIFY_TOKEN and hmac.compare_digest(token, VERIFY_TOKEN):
                log.info("Webhook verification OK")
                self._send_text(200, challenge)
            else:
                log.warning("Webhook verification FAILED (mode=%r)", mode)
                self._send_text(403, "Forbidden")
            return

        self._send_text(404, "Not found")

    def _read_body(self):
        """Corpo com teto de 1 MB. Devolve bytes, ou None apos responder erro."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send_text(400, "Invalid Content-Length")
            return None
        if length < 0 or length > 1_000_000:
            self._send_text(413, "Payload too large")
            return None
        return self.rfile.read(length) if length else b""

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            self._handle_api("POST")
            return
        if parsed.path == "/treino":
            qs = parse_qs(parsed.query)
            if _auth_blocked(self.client_address[0]):
                self._send_text(429, "Muitas tentativas; aguarde um minuto.")
                return
            if not _treino_token_ok(qs):
                _auth_failed(self.client_address[0])
                self._send_text(403, "Acesso negado — token inválido.")
                return
            raw = self._read_body()
            if raw is None:
                return
            form = parse_qs(raw.decode("utf-8", "replace"))
            action = (form.get("action", [""])[0] or "").strip()
            token = qs.get("token", [""])[0]
            if action == "add":
                q = (form.get("q", [""])[0] or "").strip()
                a = (form.get("a", [""])[0] or "").strip()
                if not q or not a:
                    self._send_text(400, "Pergunta e resposta não podem estar vazias.")
                    return
                result = _add_training_pair(q, a, author="")
                if result.startswith("Não salvei"):
                    self._send_text(400, result)
                    return
                self._redirect(f"/treino?token={quote(token, safe='')}")
                return
            if action == "delete":
                try:
                    idx = int((form.get("index", [""])[0] or "").strip())
                except ValueError:
                    self._send_text(400, "Índice inválido.")
                    return
                with _training_lock:
                    data = load_training()
                    if 1 <= idx <= len(data["pairs"]):
                        removed = data["pairs"].pop(idx - 1)
                        data["history"].append({"action": "deleted", "pair": removed})
                        save_training(data)
                self._redirect(f"/treino?token={quote(token, safe='')}")
                return
            if action == "simulate":
                text = (form.get("text", [""])[0] or "").strip()
                if not text:
                    self._send_json(400, {"error": "Texto vazio."})
                    return
                self._send_json(200, {"reply": "[SIMULACAO] " + agent_reply(text)})
                return
            self._send_text(400, "Ação inválida.")
            return

        if parsed.path != "/webhook":
            self._send_text(404, "Not found")
            return

        raw_body = self._read_body()
        if raw_body is None:
            return

        if not verify_signature(raw_body, self.headers.get("X-Hub-Signature-256")):
            log.warning("Invalid X-Hub-Signature-256 — rejecting POST /webhook")
            self._send_text(401, "Invalid signature")
            return

        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except json.JSONDecodeError:
            self._send_text(400, "Invalid JSON")
            return

        replied = process_webhook_payload(payload)
        # Meta espera 200 rapido; responder depois de processar (o envio e sincrono
        # e curto aqui — em producao, enfileirar e responder 200 imediatamente).
        log.info("Webhook processed, replied=%d", replied)
        self._send_json(200, {"status": "ok", "replied": replied})


def main() -> None:
    if not VERIFY_TOKEN:
        log.warning("WHATSAPP_VERIFY_TOKEN nao configurado — a verificacao do webhook vai falhar")
    if MOCK_SEND:
        log.info("MOCK_SEND=1 — mensagens NAO serao enviadas para a Meta (log em %s)", MOCK_SEND_LOG)
    sections = load_knowledge()
    filled = sum(1 for v in sections.values() if v and "[PREENCHER" not in v.upper())
    log.info("Base de conhecimento carregada: %d secoes, %d preenchidas (arquivo: %s)", len(sections), filled, KNOWLEDGE_PATH)
    log.info("Log em arquivo: %s", LOG_FILE)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log.info("WhatsApp agent webhook listening on http://0.0.0.0:%d (health: /health, webhook: /webhook)", PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down")
        server.shutdown()


if __name__ == "__main__":
    main()
