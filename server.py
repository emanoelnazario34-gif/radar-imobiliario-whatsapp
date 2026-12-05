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
import json
import logging
import os
import re
import time
import unicodedata
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse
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


def _is_rate_limited(sender: str) -> bool:
    now = time.monotonic()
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
        return {}
    if _knowledge_cache["mtime"] == mtime and _knowledge_cache["sections"]:
        return _knowledge_cache["sections"]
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
    _knowledge_cache["mtime"] = mtime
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
)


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
    "Ola! Recebi sua mensagem e sou o agente de atendimento (versao inicial). "
    "Em breve vou responder com as informacoes do negocio. "
    "Se preferir falar com uma pessoa, escreva 'falar com um humano'."
)

# (palavras-chave normalizadas, secao em knowledge.md, rotulo para 'nao cadastrado')
_TOPIC_RULES = [
    (("bom dia", "boa tarde", "boa noite", "ola", "oi", "hey", "hello"), "Saudação", "saudação"),
    (("horario", "funcionamento", "abre", "fecha", "que horas"), "Horário de atendimento", "horário de atendimento"),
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
    "Claro! Para eu direcionar você ao corretor certo, me conta: "
    "quer comprar ou alugar? Qual o tipo de imóvel? Em qual cidade/bairro? "
    "Quantos quartos? E qual a faixa de orçamento? "
    "Com essas respostas, um corretor do Radar Imobiliário vai assumir "
    "e ajudar você."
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
    ("casa", "casa"),
    ("apto", "apartamento"),
    ("lote", "terreno"),
    ("imoveis", "imóvel"),
    ("imovel", "imóvel"),
]

_LOCATION_PATTERNS = [
    r"\bno bairro\s+([A-ZÀ-Ú][\wÀ-ú]+(?:\s+[A-ZÀ-Ú][\wÀ-ú]+)?)",
    r"\bna cidade\s+de\s+([A-ZÀ-Ú][\wÀ-ú]+(?:\s+[A-ZÀ-Ú][\wÀ-ú]+)?)",
    r"\bcidade\s+de\s+([A-ZÀ-Ú][\wÀ-ú]+(?:\s+[A-ZÀ-Ú][\wÀ-ú]+)?)",
    r"\bbairro\s+([A-ZÀ-Ú][\wÀ-ú]+(?:\s+[A-ZÀ-Ú][\wÀ-ú]+)?)",
    r"\bem\s+([A-ZÀ-Ú][\wÀ-ú]+(?:\s+[A-ZÀ-Ú][\wÀ-ú]+)?)",
]


def _extract_triage_details(incoming_text: str) -> dict:
    """Extrai, só do que o cliente escreveu, as categorias da triagem:
    intenção (comprar/alugar), tipo de imóvel, localização, quartos e
    orçamento. Devolve {'fragments': [...], 'count': int, 'is_triage': bool}.
    Nada é inventado: cada fragmento vem literalmente da mensagem."""
    normalized = _normalize(incoming_text)
    fragments: list = []

    intent = None
    if re.search(r"\b(comprar|compra)\b", normalized):
        intent = "comprar"
    elif re.search(r"\b(alugar|aluguel)\b", normalized):
        intent = "alugar"
    if intent:
        fragments.append(intent)

    prop_type = None
    for keyword, label in _PROPERTY_TYPES:
        if re.search(r"\b" + re.escape(keyword) + r"\b", normalized):
            prop_type = label
            break
    if prop_type:
        fragments.append(prop_type)

    location = None
    for pattern in _LOCATION_PATTERNS:
        m = re.search(pattern, incoming_text)
        if m:
            location = m.group(1).strip().rstrip(".,;")
            # "em um apartamento" não é cidade: só aceita nome próprio
            # (a regex já exige inicial maiúscula), e ignora "em São"
            # incompleto — o padrão de 1-2 palavras já cobre "São Paulo".
            if location:
                fragments.append(f"em {location}")
            break

    bedrooms = None
    m = re.search(r"(\d+)\s*(?:quartos?|dormitorios?|qts?)\b", normalized)
    if m:
        bedrooms = f"{m.group(1)} quartos"
        fragments.append(bedrooms)

    budget = None
    m = re.search(r"R\$\s*[\d\.,]+", incoming_text, re.IGNORECASE)
    if m:
        budget = f"orçamento de {m.group(0)}"
    else:
        m = re.search(r"ate\s+([\d\.,]+\s*(?:mil)?)", normalized)
        if m:
            budget = f"orçamento até {m.group(1).strip()}"
    if budget:
        fragments.append(budget)

    is_triage = bool(intent or prop_type)
    return {"fragments": fragments, "count": len(fragments), "is_triage": is_triage}


def _triage_reply(incoming_text: str) -> str | None:
    """Resposta de triagem, ou None se a mensagem não for sobre imóvel.
    Com 2+ detalhes já informados: resume o que foi entendido e diz que
    um corretor vai entrar em contato (sem inventar imóveis ou preços).
    Com 0-1 detalhe: faz as perguntas de qualificação em uma só mensagem."""
    details = _extract_triage_details(incoming_text)
    if not details["is_triage"]:
        return None
    if details["count"] >= 2:
        understood = ", ".join(details["fragments"])
        return (
            f"Perfeito, anotei: {understood}. "
            "Vou direcionar você para um corretor do Radar Imobiliário, "
            "que vai entrar em contato com você para continuar o atendimento. "
            "Se quiser, já pode me dizer mais detalhes — e, se preferir falar "
            "direto com um corretor, escreva 'falar com um corretor'."
        )
    return TRIAGE_QUESTION


def agent_reply(incoming_text: str) -> str:
    """Resposta do agente a partir de knowledge.md + regra de handoff.
    Nunca inventa dados do negocio: secao com [PREENCHER] = 'ainda nao
    cadastrada' + oferta de humano."""
    if is_handoff_request(incoming_text):
        log.warning("HUMAN_HANDOFF needed — sender asked for a human: %r", incoming_text)
        return HANDOFF_REPLY

    sections = load_knowledge()
    normalized = _normalize(incoming_text)

    if normalized.strip() in ("obrigado", "obrigada", "valeu", "obrigado!"):
        return "Por nada! Se precisar de mais alguma coisa, é só escrever aqui."

    for keywords, section_name, label in _TOPIC_RULES:
        if any(kw in normalized for kw in keywords):
            filled = _filled_section(sections, section_name)
            if filled:
                return filled
            return _not_configured(label)

    # Triagem imobiliária: identificar a necessidade e direcionar ao corretor.
    # Fica depois das regras de preço/horário/saudação, para que uma pergunta
    # direta ("qual o preço?", "qual o horário?") responda o dado certo
    # em vez de iniciar a triagem.
    triage = _triage_reply(incoming_text)
    if triage is not None:
        return triage

    # FAQ: procura palavra relevante (4+ letras) da mensagem na pergunta.
    words = [w for w in re.findall(r"[a-z0-9]+", normalized) if len(w) >= 4]
    for question, answer in _parse_faq(sections):
        q_norm = _normalize(question)
        if any(w in q_norm for w in words):
            if "[PREENCHER" not in answer.upper():
                return answer
            return _not_configured("essa resposta")

    return PLACEHOLDER_REPLY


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
        log.info("[MOCK SEND] to=%s body=%r (gravado em %s)", to, body, MOCK_SEND_LOG)
        return {"messages": [{"id": "wamid.MOCK123"}], "mock": True}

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
    log.info("Sent to %s via Graph API: %s", to, result)
    return result


# ---------------------------------------------------------------------------
# Verificacao de assinatura (X-Hub-Signature-256)
# ---------------------------------------------------------------------------

def verify_signature(raw_body: bytes, signature_header: str | None) -> bool:
    """True se a assinatura HMAC-SHA256 com APP_SECRET confere.
    Se APP_SECRET nao estiver configurado, aceita (com aviso) — util apenas
    para teste local. Em producao, configure o secret."""
    if not APP_SECRET:
        log.warning("WHATSAPP_APP_SECRET nao configurado — assinatura NAO verificada (apenas para teste local)")
        return True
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
            value = change.get("value", {}) or {}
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

                # Reacao (emoji) nao pede resposta.
                if msg_type == "reaction":
                    log.info("Reaction from %s ignored (id=%s)", sender, msg_id)
                    continue

                if _is_rate_limited(sender):
                    log.warning("Rate limit atingido para %s — mensagem %s ignorada (sem resposta)", sender, msg_id)
                    continue

                if msg_type in MEDIA_TYPES:
                    log.info("Media message from %s (id=%s, type=%s) — replying with media notice", sender, msg_id, msg_type)
                    reply = MEDIA_REPLY
                else:
                    text = _extract_text(msg)
                    log.info("Incoming from %s (id=%s, type=%s): %r", sender, msg_id, msg_type, text)
                    reply = agent_reply(text) if text else PLACEHOLDER_REPLY

                try:
                    send_whatsapp_message(to=sender, body=reply)
                    replied += 1
                except Exception:
                    log.exception("Failed to send reply to %s", sender)
    return replied


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # usa logging em vez de stderr cru
        log.info("%s - %s", self.address_string(), fmt % args)

    def _send_json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, status: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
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
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/privacidade", "/termos"):
            self._send_html(200, "privacidade.html" if parsed.path == "/privacidade" else "termos.html")
            return
        if parsed.path == "/health":
            sections = load_knowledge()
            filled = sum(1 for v in sections.values() if v and "[PREENCHER" not in v.upper())
            self._send_json(200, {
                "status": "ok",
                "service": "whatsapp-agent",
                "graph_api_version": GRAPH_API_VERSION,
                "mock_send": MOCK_SEND,
                "phone_number_id_configured": bool(PHONE_NUMBER_ID),
                "business_account_id_configured": bool(BUSINESS_ACCOUNT_ID),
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
            if mode == "subscribe" and token and token == VERIFY_TOKEN:
                log.info("Webhook verification OK")
                self._send_text(200, challenge)
            else:
                log.warning("Webhook verification FAILED (mode=%r)", mode)
                self._send_text(403, "Forbidden")
            return

        self._send_text(404, "Not found")

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/webhook":
            self._send_text(404, "Not found")
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw_body = self.rfile.read(length) if length else b""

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
