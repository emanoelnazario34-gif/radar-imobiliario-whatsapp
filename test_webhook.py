#!/usr/bin/env python3
"""
Teste do servidor webhook com payloads simulados da Meta.

Nao chama a Graph API de verdade: o servidor roda com MOCK_SEND=1 e grava
as respostas em um arquivo JSONL temporario, que este teste le e verifica.

Uso:
    python3 test_webhook.py

Verifica (servidor principal, knowledge.md do Radar Imobiliário):
  1. GET /health responde 200 e informa secoes da base de conhecimento
  2. GET /webhook com verify_token correto devolve o challenge; com token
     errado devolve 403
  3. POST /webhook com texto normal -> resposta placeholder (mock)
  4. POST /webhook com "quero falar com um humano" -> resposta de handoff
  5. Mensagem duplicada (mesmo id) e ignorada — nao gera segundo envio
  6. Payload so com status (sem messages) e ignorado — nenhum envio
  7. Assinatura X-Hub-Signature-256 invalida -> 401
  8. Pergunta sobre horario -> "sempre aberto" (Radar Imobiliário, 24h),
     sem mostrar [PREENCHER] ao cliente
  9. Mensagem de midia (imagem) e de audio -> resposta de midia (pedir texto)
 10. Reacao (emoji) nao gera resposta
 11. Mensagem interativa (botao "falar com humano") -> handoff
 12. Rate limit por remetente (5/min neste teste) — mensagens alem do
      limite sao ignoradas, sem resposta
 13. Arquivo de log e criado e registra as mensagens recebidas
 14. Triagem imobiliária: "Quero um apartamento" -> perguntas de
      qualificação em uma só mensagem (comprar/alugar, tipo, cidade/bairro,
      quartos, orçamento) + direcionamento ao corretor
 15. Triagem com detalhes: "Quero comprar uma casa em São Paulo" ->
      resumo do que foi entendido + corretor vai entrar em contato,
      sem inventar imóveis nem preços
 16. Pergunta de preço -> "a negociar"
 17. Pergunta de horário (remetente novo) -> "sempre aberto"
 18. Demo (DEMO.md): as 3 conversas simuladas — (a) comprar casa,
     (b) alugar apartamento com orçamento do cliente, (c) preço ->
     horário -> corretor — com as respostas exatas do servidor

Verifica (segundo servidor, knowledge.md preenchido em arquivo temporario):
 14. Saudacao e horario preenchidos sao devolvidos ao cliente
 15. Pergunta do FAQ preenchido e respondida com a resposta cadastrada

Verifica (terceiro servidor, modo treino):
 19. Nao-treinador nao salva treino ("treinar: ..." recebe resposta normal,
      sem revelar os comandos) e nada e gravado em training.json
 20. Treinador salva par ("treinar: pergunta | resposta") com confirmacao
 21. Par treinado sobrescreve a resposta de knowledge.md (preco)
 22. "treinar listar" lista os treinos salvos numerados
 23. "treinar simular: ..." responde com prefixo [SIMULACAO] e a resposta normal
 24. "treinar" sozinho mostra a ajuda com os comandos
 25. "treinar:" sem "|" explica o formato
 26. "treinar apagar 1" remove o par e confirma; lista fica vazia
 27. "treinar apagar 99" avisa que o numero nao existe
 28. "aprender: ..." salva a dica e ela responde quando nenhuma outra regra casa
 29. GET /treino sem token devolve 403; com token devolve 200 com a pagina
 30. POST /treino action=add salva o par; action=simulate devolve JSON com [SIMULACAO]
 31. POST /treino sem token devolve 403
"""
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
SERVER = BASE_DIR / "server.py"
PORT = 8765
PORT_FILLED = 8766
PORT_TRAINER = 8767
PORT_BROKER = 8768
PORT_API = 8769
BASE_URL = f"http://127.0.0.1:{PORT}"
BASE_URL_FILLED = f"http://127.0.0.1:{PORT_FILLED}"
BASE_URL_TRAINER = f"http://127.0.0.1:{PORT_TRAINER}"
BASE_URL_BROKER = f"http://127.0.0.1:{PORT_BROKER}"
BASE_URL_API = f"http://127.0.0.1:{PORT_API}"
TRAINER = "5594996642519"

VERIFY_TOKEN = "test_verify_123456"
APP_SECRET = "test_app_secret_abcdef"

PASS = []
FAIL = []


def check(name, condition, detail=""):
    if condition:
        PASS.append(name)
        print(f"  PASS: {name}")
    else:
        FAIL.append(name)
        print(f"  FAIL: {name} {detail}")


def sign(body: bytes) -> str:
    return "sha256=" + hmac.new(APP_SECRET.encode(), body, hashlib.sha256).hexdigest()


def http(base, method, path, body=None, headers=None):
    req = urllib.request.Request(
        base + path,
        data=body,
        headers=headers or {},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def meta_payload(msg_id, sender, text=None, msg_type="text", extra=None):
    msg = {
        "from": sender,
        "id": msg_id,
        "timestamp": "1764930000",
        "type": msg_type,
    }
    if msg_type == "text":
        msg["text"] = {"body": text or ""}
    elif msg_type == "interactive":
        msg["interactive"] = {"type": "button_reply", "button_reply": {"id": "btn1", "title": text or ""}}
    elif extra:
        msg.update(extra)
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "1234567890",
            "changes": [{
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"display_phone_number": "5511999999999",
                                 "phone_number_id": "123456789"},
                    "messages": [msg],
                },
                "field": "messages",
            }],
        }],
    }


def post_webhook(base, payload, signature=None):
    raw = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    headers["X-Hub-Signature-256"] = signature if signature is not None else sign(raw)
    return http(base, "POST", "/webhook", body=raw, headers=headers)


def read_mock_log(path: Path):
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def wait_up(base):
    for _ in range(50):
        try:
            status, _ = http(base, "GET", "/health")
            if status == 200:
                return True
        except Exception:
            pass
        time.sleep(0.1)
    return False


def start_server(port, mock_log, knowledge_path=None, log_file=None,
                   trainer_token=None, training_path=None, rate_limit="5",
                   broker_phone=None, app_secret=APP_SECRET, agent_data_path=None, agent_api_token=None):
    env = dict(os.environ)
    env.update({
        "PORT": str(port),
        "WHATSAPP_VERIFY_TOKEN": VERIFY_TOKEN,
        "WHATSAPP_APP_SECRET": app_secret,
        "WHATSAPP_PHONE_NUMBER_ID": "123456789",
        "WHATSAPP_ACCESS_TOKEN": "test_token",
        "WHATSAPP_BUSINESS_ACCOUNT_ID": "987654321",
        "MOCK_SEND": "1",
        "MOCK_SEND_LOG": str(mock_log),
        "RATE_LIMIT_PER_MINUTE": rate_limit,
        # Sem treinador padrao no molde (fail-closed): o teste declara o seu.
        "TRAINER_PHONE": TRAINER,
        "BROKER_PHONE": broker_phone or "",
        "TRAINING_CODE": "",
    })
    if knowledge_path:
        env["KNOWLEDGE_PATH"] = str(knowledge_path)
    if log_file:
        env["LOG_FILE"] = str(log_file)
    if trainer_token is not None:
        env["TRAINER_TOKEN"] = trainer_token
    if training_path:
        env["TRAINING_PATH"] = str(training_path)
    if broker_phone:
        env["BROKER_PHONE"] = broker_phone
    if agent_data_path:
        env["AGENT_DATA_PATH"] = str(agent_data_path)
    env["AGENT_API_TOKEN"] = agent_api_token or ""
    proc = subprocess.Popen(
        [sys.executable, str(SERVER)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    return proc


def main():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        mock_log = tmp / "mock_sent.jsonl"
        log_file = tmp / "whatsapp-agent.log"

        proc = start_server(PORT, mock_log, log_file=log_file)
        try:
            # 1. Health
            up = wait_up(BASE_URL)
            check("GET /health responde 200", up)
            if not up:
                print(proc.stdout.read() if proc.stdout else "")
                return 1
            status, body = http(BASE_URL, "GET", "/health")
            health = json.loads(body)
            check("GET /health informa secoes da base de conhecimento",
                  health.get("knowledge_sections", 0) > 0,
                  f"(health={health})")
            check("GET /health mostra secoes preenchidas do Radar Imobiliário",
                  health.get("knowledge_sections_filled", 0) > 0,
                  f"(health={health})")

            # 2. Verificacao do webhook
            status, body = http(BASE_URL, "GET", f"/webhook?hub.mode=subscribe&hub.verify_token={VERIFY_TOKEN}&hub.challenge=CHALLENGE123")
            check("GET /webhook com token correto devolve challenge", status == 200 and body == b"CHALLENGE123", f"(status={status}, body={body!r})")
            status, _ = http(BASE_URL, "GET", "/webhook?hub.mode=subscribe&hub.verify_token=errado&hub.challenge=CHALLENGE123")
            check("GET /webhook com token errado devolve 403", status == 403, f"(status={status})")

            # 3. Texto normal -> placeholder
            status, body = post_webhook(BASE_URL, meta_payload("wamid.MSG1", "5511988887777", "Preciso de ajuda, por favor"))
            sent = read_mock_log(mock_log)
            check("POST texto normal responde 200", status == 200, f"(status={status})")
            check("POST texto normal gera 1 envio mock para o remetente",
                  len(sent) == 1 and sent[0]["to"] == "5511988887777",
                  f"(sent={sent})")
            check("Resposta placeholder nao inventa dados do negocio",
                  "comprar ou alugar" in sent[0]["body"] if sent else False)

            # 4. Handoff
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.MSG2", "5511988887777", "Quero falar com um humano"))
            sent = read_mock_log(mock_log)
            check("Pedido de humano gera resposta de handoff",
                  len(sent) == 2 and "atendente humano" in sent[1]["body"], f"(sent={sent})")

            # 5. Duplicata ignorada
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.MSG1", "5511988887777", "Preciso de ajuda, por favor"))
            sent = read_mock_log(mock_log)
            check("Mensagem duplicada (mesmo id) nao gera novo envio", len(sent) == 2, f"(len={len(sent)})")

            # 6. Status-only ignorado
            status_payload = {"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": [{
                "value": {"messaging_product": "whatsapp",
                          "statuses": [{"id": "wamid.MSG1", "status": "delivered"}]},
                "field": "messages"}]}]}
            status, _ = post_webhook(BASE_URL, status_payload)
            sent = read_mock_log(mock_log)
            check("Payload so com status nao gera envio", status == 200 and len(sent) == 2, f"(status={status}, len={len(sent)})")

            # 7. Assinatura invalida -> 401
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.MSG3", "5511988887777", "teste"), signature="sha256=0000invalida")
            check("Assinatura invalida devolve 401", status == 401, f"(status={status})")
            sent = read_mock_log(mock_log)
            check("Assinatura invalida nao gera envio", len(sent) == 2, f"(len={len(sent)})")

            # 8. Horario do Radar Imobiliário -> sempre aberto (24h)
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.MSG4", "5511988887777", "Qual o horario de atendimento?"))
            sent = read_mock_log(mock_log)
            check("Horario do Radar Imobiliário responde 'sempre aberto'",
                  len(sent) == 3 and "sempre aberto" in sent[2]["body"], f"(sent={sent})")
            check("Resposta nunca mostra [PREENCHER] ao cliente",
                  "[PREENCHER" not in sent[2]["body"] if len(sent) == 3 else False)

            # 9. Midia: imagem e audio -> resposta de midia
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.MEDIA1", "5511988887777", msg_type="image", extra={"image": {"id": "img1"}}))
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.MEDIA2", "5511988887777", msg_type="audio", extra={"audio": {"id": "aud1"}}))
            sent = read_mock_log(mock_log)
            check("Imagem e audio geram resposta pedindo texto",
                  len(sent) == 5 and all("por texto" in s["body"] for s in sent[3:5]),
                  f"(sent={sent})")

            # 10. Reacao ignorada
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.REACT1", "5511988887777", msg_type="reaction", extra={"reaction": {"emoji": "👍"}}))
            sent = read_mock_log(mock_log)
            check("Reacao (emoji) nao gera resposta", len(sent) == 5, f"(len={len(sent)})")

            # 11. Interativo (botao) com pedido de humano -> handoff
            # Usa remetente novo para nao bater no rate limit do remetente anterior.
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.INT1", "5511977776666", "Quero falar com um humano", msg_type="interactive"))
            sent = read_mock_log(mock_log)
            check("Botao interativo 'falar com humano' gera handoff",
                  len(sent) == 6 and "atendente humano" in sent[5]["body"], f"(sent={sent})")

            # 12. Rate limit (5/min): 7 mensagens de um remetente novo -> so 5 respostas
            for i in range(7):
                post_webhook(BASE_URL, meta_payload(f"wamid.RATE{i}", "5511966665555", f"mensagem {i}"))
            sent = read_mock_log(mock_log)
            from_sender = [s for s in sent if s["to"] == "5511966665555"]
            check("Rate limit: 7 mensagens rapidas geram no maximo 5 respostas",
                  len(from_sender) == 5, f"(enviadas para o remetente={len(from_sender)})")

            # 13. Log em arquivo
            check("Arquivo de log e criado e registra mensagens recebidas",
                  log_file.exists() and "Incoming from" in log_file.read_text(encoding="utf-8"),
                  f"(log existe={log_file.exists()})")

            # 14. Triagem imobiliária: poucos detalhes -> perguntas de qualificação
            # Remetentes novos, para não bater no rate limit do remetente anterior.
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.TRI1", "5511933332222", "Quero um apartamento"))
            sent = read_mock_log(mock_log)
            triage_body = (sent[-1]["body"] if sent else "").lower()
            check("Triagem humanizada: 'Quero um apartamento' confirma e faz UMA pergunta",
                  "apartamento" in triage_body and "comprar ou alugar" in triage_body
                  and triage_body.count("?") == 1
                  and "quantos quartos" not in triage_body, f"(body={triage_body!r})")

            # 15. Triagem com detalhes -> resumo + corretor, sem inventar imóveis/preços
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.TRI2", "5511922221111", "Quero comprar uma casa em São Paulo"))
            sent = read_mock_log(mock_log)
            summary_body = sent[-1]["body"] if sent else ""
            check("Triagem com detalhes confirma o entendido e pergunta o proximo item, sem inventar preço",
                  all(s in summary_body for s in ("comprar", "casa", "São Paulo"))
                  and "quantos quartos" in summary_body.lower()
                  and summary_body.count("?") == 1 and "R$" not in summary_body,
                  f"(body={summary_body!r})")

            # 16. Preço -> a negociar
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.TRI3", "5511911110000", "Qual é o preço dos imóveis?"))
            sent = read_mock_log(mock_log)
            check("Pergunta de preço responde 'a negociar'",
                  sent and "a negociar" in sent[-1]["body"], f"(sent={sent})")

            # 17. Horário (remetente novo) -> sempre aberto
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.TRI4", "5511900009999", "Vocês atendem a que horas?"))
            sent = read_mock_log(mock_log)
            check("Pergunta de horário responde 'sempre aberto'",
                  sent and "sempre aberto" in sent[-1]["body"], f"(sent={sent})")

            # 18. Demo (DEMO.md) — mesmas 3 conversas, com remetentes novos
            # (a) comprar casa: 1 detalhe -> perguntas; depois detalhes -> resumo
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.DEMO-A1", "5511888880001", "Quero uma casa"))
            sent = read_mock_log(mock_log)
            check("Demo (a): 'Quero uma casa' confirma e faz uma pergunta",
                  sent and "casa" in sent[-1]["body"].lower()
                  and "comprar ou alugar" in sent[-1]["body"].lower()
                  and sent[-1]["body"].count("?") == 1,
                  f"(sent={sent})")
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.DEMO-A2", "5511888880001", "Quero comprar em São Paulo, 3 quartos"))
            sent = read_mock_log(mock_log)
            check("Demo (a): detalhes acumulam com contexto e pergunta o orçamento",
                  sent and all(s in sent[-1]["body"] for s in ("comprar", "São Paulo", "3 quartos"))
                  and sent[-1]["body"].count("?") == 1,
                  f"(sent={sent})")
            # (b) alugar apartamento, com orçamento do cliente
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.DEMO-B1", "5511888880002", "Quero alugar um apartamento"))
            sent = read_mock_log(mock_log)
            check("Demo (b): 'Quero alugar um apartamento' confirma e pergunta a região",
                  sent and all(s in sent[-1]["body"] for s in ("alugar", "apartamento"))
                  and sent[-1]["body"].count("?") == 1,
                  f"(sent={sent})")
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.DEMO-B2", "5511888880002", "Quero alugar um apartamento de 2 quartos até R$ 2.500"))
            sent = read_mock_log(mock_log)
            check("Demo (b): orçamento do cliente é repetido, sem inventar preço de imóvel",
                  sent and all(s in sent[-1]["body"] for s in ("2 quartos", "R$ 2.500")),
                  f"(sent={sent})")
            # (c) preço -> horário -> corretor
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.DEMO-C1", "5511888880003", "Qual é o preço dos imóveis?"))
            sent = read_mock_log(mock_log)
            check("Demo (c): preço responde 'a negociar'",
                  sent and "a negociar" in sent[-1]["body"], f"(sent={sent})")
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.DEMO-C2", "5511888880003", "Vocês atendem a que horas?"))
            sent = read_mock_log(mock_log)
            check("Demo (c): horário responde 'sempre aberto'",
                  sent and "sempre aberto" in sent[-1]["body"], f"(sent={sent})")
            status, _ = post_webhook(BASE_URL, meta_payload("wamid.DEMO-C3", "5511888880003", "Quero falar com um corretor"))
            sent = read_mock_log(mock_log)
            check("Demo (c): pedir corretor gera handoff para corretor do Radar Imobiliário",
                  sent and "corretor do Radar Imobiliário" in sent[-1]["body"] and "atendente humano" in sent[-1]["body"],
                  f"(sent={sent})")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

        # --- Segundo servidor: knowledge.md preenchido ---
        filled_knowledge = tmp / "knowledge-filled.md"
        filled_knowledge.write_text(
            "## Saudação\n\nOlá! Aqui é o atendimento da Empresa Teste. Como posso ajudar?\n\n"
            "## Horário de atendimento\n\nSegunda a sexta, das 9h às 18h.\n\n"
            "## Perguntas frequentes\n\n"
            "Q: Vocês atendem no fim de semana?\n"
            "A: Não, só em dias úteis.\n",
            encoding="utf-8",
        )
        mock_log2 = tmp / "mock_sent2.jsonl"
        proc2 = start_server(PORT_FILLED, mock_log2, knowledge_path=filled_knowledge)
        try:
            up = wait_up(BASE_URL_FILLED)
            check("Segundo servidor (knowledge preenchido) sobe", up)
            if up:
                status, _ = post_webhook(BASE_URL_FILLED, meta_payload("wamid.F1", "5511955554444", "Ola"))
                sent2 = read_mock_log(mock_log2)
                check("Saudacao preenchida e devolvida ao cliente",
                      len(sent2) == 1 and "Empresa Teste" in sent2[0]["body"], f"(sent={sent2})")

                status, _ = post_webhook(BASE_URL_FILLED, meta_payload("wamid.F2", "5511955554444", "Qual o horario de atendimento?"))
                sent2 = read_mock_log(mock_log2)
                check("Horario preenchido e devolvido ao cliente",
                      len(sent2) == 2 and "9h às 18h" in sent2[1]["body"], f"(sent={sent2})")

                status, _ = post_webhook(BASE_URL_FILLED, meta_payload("wamid.F3", "5511955554444", "Voces atendem no fim de semana?"))
                sent2 = read_mock_log(mock_log2)
                check("FAQ preenchido e respondido com a resposta cadastrada",
                      len(sent2) == 3 and "só em dias úteis" in sent2[2]["body"], f"(sent={sent2})")
        finally:
            proc2.terminate()
            try:
                proc2.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc2.kill()

        # --- Terceiro servidor: modo treino ---
        training_path = tmp / "training.json"
        mock_log3 = tmp / "mock_sent3.jsonl"
        proc3 = start_server(PORT_TRAINER, mock_log3, trainer_token="treino_token_teste",
                             training_path=training_path, rate_limit="50", broker_phone="5511900002222")
        try:
            up = wait_up(BASE_URL_TRAINER)
            check("Terceiro servidor (modo treino) sobe", up)
            if up:
                # 19. Nao-treinador nao salva treino
                status, _ = post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR0", "5511999998888", "treinar: pergunta secreta | resposta secreta"))
                sent3 = read_mock_log(mock_log3)
                check("Nao-treinador nao salva treino (resposta normal, sem revelar comandos)",
                      len(sent3) == 1 and "Treino salvo" not in sent3[0]["body"]
                      and "treinar" not in sent3[0]["body"].lower(),
                      f"(sent={sent3})")
                saved = json.loads(training_path.read_text(encoding="utf-8")) if training_path.exists() else {"pairs": []}
                check("Tentativa de nao-treinador nao grava nada em training.json",
                      saved.get("pairs", []) == [], f"(training={saved})")

                # 20. Treinador salva par
                status, _ = post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR1", TRAINER, "treinar: Qual é o preço dos imóveis? | Preço de treino: R$ 100."))
                sent3 = read_mock_log(mock_log3)
                check("Treinador salva par (confirma o que foi salvo)",
                      len(sent3) == 2 and "Treino salvo" in sent3[1]["body"]
                      and "Preço de treino" in sent3[1]["body"],
                      f"(sent={sent3})")

                # 21. Par treinado sobrescreve knowledge.md
                status, _ = post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR2", "5511888887777", "Qual é o preço dos imóveis?"))
                sent3 = read_mock_log(mock_log3)
                check("Par treinado sobrescreve a resposta de knowledge.md",
                      len(sent3) == 3 and sent3[2]["body"] == "Preço de treino: R$ 100.",
                      f"(sent={sent3})")

                # 22. Listar
                status, _ = post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR3", TRAINER, "treinar listar"))
                sent3 = read_mock_log(mock_log3)
                check("Treinador lista treinos salvos numerados",
                      len(sent3) == 4 and "1." in sent3[3]["body"]
                      and "Preço de treino" in sent3[3]["body"],
                      f"(sent={sent3})")

                # 23. Simular
                status, _ = post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR4", TRAINER, "treinar simular: Qual o horário de atendimento?"))
                sent3 = read_mock_log(mock_log3)
                check("Simular responde com prefixo [SIMULACAO] e a resposta normal do agente",
                      len(sent3) == 5 and sent3[4]["body"].startswith("[SIMULACAO]")
                      and "sempre aberto" in sent3[4]["body"],
                      f"(sent={sent3})")

                # 24. Ajuda
                status, _ = post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR5", TRAINER, "treinar"))
                sent3 = read_mock_log(mock_log3)
                check("'treinar' sozinho mostra a ajuda com os comandos",
                      len(sent3) == 6 and "listar treinamentos" in sent3[5]["body"]
                      and "aprender" in sent3[5]["body"],
                      f"(sent={sent3})")

                # 25. Formato invalido (sem "|")
                status, _ = post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR6", TRAINER, "treinar: pergunta sem barra"))
                sent3 = read_mock_log(mock_log3)
                check("'treinar:' sem '|' explica o formato",
                      len(sent3) == 7 and "quando perguntarem" in sent3[6]["body"],
                      f"(sent={sent3})")

                # 26. Apagar + lista vazia
                status, _ = post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR7", TRAINER, "treinar apagar 1"))
                sent3 = read_mock_log(mock_log3)
                check("'treinar apagar 1' remove o par e confirma",
                      len(sent3) == 8 and "apagado" in sent3[7]["body"],
                      f"(sent={sent3})")
                status, _ = post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR8", TRAINER, "treinar listar"))
                sent3 = read_mock_log(mock_log3)
                check("Lista vazia apos apagar responde 'Nenhum treino salvo ainda.'",
                      len(sent3) == 9 and "Nenhum treino salvo ainda." in sent3[8]["body"],
                      f"(sent={sent3})")

                # 27. Apagar numero inexistente
                status, _ = post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR9", TRAINER, "treinar apagar 99"))
                sent3 = read_mock_log(mock_log3)
                check("'treinar apagar 99' avisa que o numero nao existe",
                      len(sent3) == 10 and "Não existe o treino número 99" in sent3[9]["body"],
                      f"(sent={sent3})")

                # 28. Aprender: dica salva e usada como ultimo recurso
                status, _ = post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR10", TRAINER, "aprender: A escritura do imóvel fica pronta em até trinta dias."))
                sent3 = read_mock_log(mock_log3)
                check("'aprender:' salva a dica",
                      len(sent3) == 11 and "Dica salva" in sent3[10]["body"],
                      f"(sent={sent3})")
                status, _ = post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR11", "5511777776666", "Em quanto tempo fica pronta a escritura?"))
                sent3 = read_mock_log(mock_log3)
                check("Dica salva responde quando nenhuma outra regra casa",
                      len(sent3) == 12 and "escritura" in sent3[11]["body"]
                      and "trinta dias" in sent3[11]["body"],
                      f"(sent={sent3})")

                # 29. Pagina /treino: 403 sem token, 200 com token
                status, _ = http(BASE_URL_TRAINER, "GET", "/treino")
                check("GET /treino sem token devolve 403", status == 403, f"(status={status})")
                status, body = http(BASE_URL_TRAINER, "GET", "/treino?token=treino_token_teste")
                check("GET /treino com token devolve 200 e mostra a pagina de treino",
                      status == 200 and b"Treino do agente" in body and b"Simular resposta" in body,
                      f"(status={status})")

                # 30. POST /treino: add e simulate
                form_body = urllib.parse.urlencode(
                    {"action": "add", "q": "Pergunta da web?", "a": "Resposta da web."}).encode()
                status, body = http(BASE_URL_TRAINER, "POST", "/treino?token=treino_token_teste",
                                    body=form_body,
                                    headers={"Content-Type": "application/x-www-form-urlencoded"})
                check("POST /treino action=add salva o par (pagina volta com o par listado)",
                      status == 200 and "Pergunta da web?" in body.decode("utf-8", "replace"),
                      f"(status={status})")
                form_body = urllib.parse.urlencode(
                    {"action": "simulate", "text": "Qual o horário de atendimento?"}).encode()
                status, body = http(BASE_URL_TRAINER, "POST", "/treino?token=treino_token_teste",
                                    body=form_body,
                                    headers={"Content-Type": "application/x-www-form-urlencoded"})
                sim = json.loads(body) if body else {}
                check("POST /treino action=simulate devolve a resposta como JSON",
                      status == 200 and sim.get("reply", "").startswith("[SIMULACAO]")
                      and "sempre aberto" in sim.get("reply", ""),
                      f"(status={status}, body={body!r})")

                # 31. POST /treino sem token
                status, _ = http(BASE_URL_TRAINER, "POST", "/treino",
                                 body=form_body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
                check("POST /treino sem token devolve 403", status == 403, f"(status={status})")
                # 32. Comando natural "treinar: quando perguntarem X, responda Y"
                base = len(read_mock_log(mock_log3))
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR20", TRAINER, "treinar: quando perguntarem sobre visita no sábado, responda que fazemos visitas sábado de manhã com agendamento"))
                sent3 = read_mock_log(mock_log3)
                check("Treino natural 'quando perguntarem' confirma aprendizado",
                      len(sent3) == base + 1 and "Aprendido" in sent3[-1]["body"], f"(sent={sent3[-1:]})")
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR21", "5511666665555", "Vocês fazem visita no sábado?"))
                sent3 = read_mock_log(mock_log3)
                check("Resposta treinada aplicada na conversa seguinte",
                      "sábado de manhã com agendamento" in sent3[-1]["body"], f"(sent={sent3[-1:]})")

                # 33. Corrigir natural + listar/apagar com nomes novos + desfazer
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR22", TRAINER, 'corrigir: em vez de "preço a negociar", diga "valores a partir de R$ 180 mil, conforme o imóvel"'))
                sent3 = read_mock_log(mock_log3)
                check("'corrigir: em vez de X, diga Y' aprende",
                      "Aprendido" in sent3[-1]["body"], f"(sent={sent3[-1:]})")
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR23", TRAINER, "listar treinamentos"))
                sent3 = read_mock_log(mock_log3)
                check("'listar treinamentos' lista numerado",
                      "Treinamentos salvos" in sent3[-1]["body"], f"(sent={sent3[-1:]})")
                saved = json.loads(training_path.read_text(encoding="utf-8"))
                check("Treino salvo com metadados (id/data/autor/versao)",
                      all(all(k in pr for k in ("id", "created_at", "author", "version")) for pr in saved["pairs"] if pr.get("id")),
                      f"(training={saved})")
                n_pairs = len(saved["pairs"])
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR24", TRAINER, f"apagar treinamento {n_pairs}"))
                sent3 = read_mock_log(mock_log3)
                check("'apagar treinamento N' apaga e oferece desfazer",
                      "apagado" in sent3[-1]["body"], f"(sent={sent3[-1:]})")
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR25", TRAINER, "desfazer"))
                sent3 = read_mock_log(mock_log3)
                check("'desfazer' restaura treino apagado",
                      "Desfeito" in sent3[-1]["body"], f"(sent={sent3[-1:]})")

                # 34. Guardrail: treino que expoe numero do dono / promete garantia e recusado
                before = len(json.loads(training_path.read_text(encoding="utf-8"))["pairs"])
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR26", TRAINER, "treinar: contato direto | Ligue para 5594996642519 que eu resolvo"))
                sent3 = read_mock_log(mock_log3)
                check("Treino que expoe numero do dono e recusado",
                      "Não salvei" in sent3[-1]["body"], f"(sent={sent3[-1:]})")
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR27", TRAINER, "treinar: financiamento | Aprovação garantida para todo mundo"))
                sent3 = read_mock_log(mock_log3)
                check("Treino com garantia indevida e recusado",
                      "Não salvei" in sent3[-1]["body"], f"(sent={sent3[-1:]})")
                after = len(json.loads(training_path.read_text(encoding="utf-8"))["pairs"])
                check("Recusas nao gravam treino", before == after, f"({before}->{after})")

                # 35. Corretor (BROKER_PHONE) tambem treina; cliente nao
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR28", "5511900002222", "ajuda treinamento"))
                sent3 = read_mock_log(mock_log3)
                check("Corretor acessa ajuda de treinamento",
                      "Modo de treinamento" in sent3[-1]["body"], f"(sent={sent3[-1:]})")
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR29", "5511999998888", "ajuda treinamento"))
                sent3 = read_mock_log(mock_log3)
                check("Cliente nao ve o modo de treinamento",
                      "Modo de treinamento" not in sent3[-1]["body"], f"(sent={sent3[-1:]})")

                # 35b. Transcricao real 13/12/2026: palavras-chave do dono
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR30a", TRAINER, "oi"))
                sent3 = read_mock_log(mock_log3)
                check("Dono reconhecido na saudacao, sem audio fantasma",
                      "dono/corretor" in sent3[-1]["body"]
                      and "Recebi seu áudio" not in sent3[-1]["body"],
                      f"(sent={sent3[-1:]})")
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR30b", TRAINER, "quero treinar para melhorar o atendimento"))
                sent3 = read_mock_log(mock_log3)
                check("'quero treinar...' entra no menu de treinamento",
                      "Modo de treinamento" in sent3[-1]["body"]
                      and "avaliar atendimento" in sent3[-1]["body"],
                      f"(sent={sent3[-1:]})")
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR30c", TRAINER, "treinamento"))
                sent3 = read_mock_log(mock_log3)
                check("'treinamento' abre o menu (nao triagem de cliente)",
                      "Modo de treinamento" in sent3[-1]["body"]
                      and "comprar ou alugar" not in sent3[-1]["body"],
                      f"(sent={sent3[-1:]})")
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR30d", TRAINER, "avaliar atendimento"))
                sent3 = read_mock_log(mock_log3)
                check("'avaliar atendimento' entra em simulacao ao vivo humanizada",
                      "Simulação ao vivo" in sent3[-1]["body"]
                      and "comprar ou alugar" in sent3[-1]["body"],
                      f"(sent={sent3[-1:]})")
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR30e", TRAINER, "sair do treinamento"))
                sent3 = read_mock_log(mock_log3)
                check("'sair do treinamento' encerra (simulacao ativa)",
                      "encerrada" in sent3[-1]["body"], f"(sent={sent3[-1:]})")
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR30f", "5511999998888", "treinamento"))
                sent3 = read_mock_log(mock_log3)
                check("Cliente dizendo 'treinamento' nao entra nem ve comandos",
                      "Modo de treinamento" not in sent3[-1]["body"]
                      and "treinar:" not in sent3[-1]["body"],
                      f"(sent={sent3[-1:]})")
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR30g", "5511999997777", "avaliar atendimento"))
                sent3 = read_mock_log(mock_log3)
                check("Cliente dizendo 'avaliar atendimento' nao ve simulacao",
                      "Avaliação do atendimento" not in sent3[-1]["body"],
                      f"(sent={sent3[-1:]})")
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR30h", "5511888887777", "quero um imovel em são luis no maranhão no turu"))
                sent3 = read_mock_log(mock_log3)
                check("Triagem anota cidade E bairro (Turu)",
                      "turu" in sent3[-1]["body"].lower()
                      and "são luis" in sent3[-1]["body"].lower(),
                      f"(sent={sent3[-1:]})")

        finally:
            proc3.terminate()
            try:
                proc3.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc3.kill()



        # 36. Persistencia: novo processo com o mesmo training.json responde treinado
        mock_log3b = tmp / "mock_sent3b.jsonl"
        proc3b = start_server(PORT_TRAINER, mock_log3b, training_path=training_path, rate_limit="50")
        try:
            up = wait_up(BASE_URL_TRAINER)
            check("Servidor reiniciado sobe (persistencia)", up)
            if up:
                post_webhook(BASE_URL_TRAINER, meta_payload("wamid.TR30", "5511666665555", "Vocês fazem visita no sábado?"))
                sent3b = read_mock_log(mock_log3b)
                check("Treino sobrevive a restart do processo",
                      bool(sent3b) and "sábado de manhã com agendamento" in sent3b[-1]["body"],
                      f"(sent={sent3b})")
                status, body = http(BASE_URL_TRAINER, "GET", "/health")
                health = json.loads(body)
                check("/health informa treinos e persistencia",
                      health.get("training_pairs", 0) >= 1 and "training_persistent" in health,
                      f"(health={health})")
        finally:
            proc3b.terminate()
            try:
                proc3b.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc3b.kill()

        # --- Quarto servidor: corretor + sessao + regressoes (12/12/2026) ---
        mock_log4 = tmp / "mock_sent4.jsonl"
        proc4 = start_server(PORT_BROKER, mock_log4, rate_limit="50",
                             broker_phone="5511900001111")
        try:
            up = wait_up(BASE_URL_BROKER)
            check("Quarto servidor (corretor) sobe", up)
            if up:
                # 'dois' nao pode disparar saudacao (substring 'oi')
                post_webhook(BASE_URL_BROKER, meta_payload("wamid.B1", "5511811110001", "Quero uma casa com dois quartos"))
                sent4 = read_mock_log(mock_log4)
                check("'dois quartos' faz triagem, nao saudacao",
                      sent4 and "anotei" in sent4[0]["body"] and "2 quartos" in sent4[0]["body"],
                      f"(sent={sent4})")
                check("Corretor avisado com resumo do lead",
                      len(sent4) >= 2 and sent4[1]["to"] == "5511900001111"
                      and "Novo lead" in sent4[1]["body"], f"(sent={sent4})")
                # saudacao + triagem na mesma mensagem
                post_webhook(BASE_URL_BROKER, meta_payload("wamid.B2", "5511811110002", "Oi, quero comprar uma casa em São Luís, 3 quartos"))
                sent4 = read_mock_log(mock_log4)
                check("'Oi, quero comprar...' resume triagem, nao so sauda",
                      any("São Luís" in x["body"] and "anotei" in x["body"] for x in sent4),
                      f"(sent={sent4})")
                # sessao multi-mensagem: fragmentos acumulam
                post_webhook(BASE_URL_BROKER, meta_payload("wamid.B3", "5511811110003", "comprar"))
                post_webhook(BASE_URL_BROKER, meta_payload("wamid.B4", "5511811110003", "apartamento"))
                post_webhook(BASE_URL_BROKER, meta_payload("wamid.B5", "5511811110003", "3 quartos"))
                sent4 = read_mock_log(mock_log4)
                bodies3 = [x["body"] for x in sent4 if x["to"] == "5511811110003"]
                check("Sessao acumula fragmentos com contexto (comprar+apartamento+3 quartos)",
                      bodies3 and "3 quartos" in bodies3[-1]
                      and any("apartamento" in b for b in bodies3)
                      and bodies3[-1].count("?") == 1,
                      f"(sent={sent4})")
                broker_msgs = [x for x in sent4 if x["to"] == "5511900001111"]
                check("Corretor avisado uma vez por sessao (3 leads = 3 avisos)",
                      len(broker_msgs) == 3, f"(broker={broker_msgs})")
                # FAQ cidades: nao responde horario; responde regiao de Sao Luis cadastrada
                post_webhook(BASE_URL_BROKER, meta_payload("wamid.B6", "5511811110004", "Vocês atendem em quais cidades e bairros?"))
                sent4 = read_mock_log(mock_log4)
                check("Pergunta de cidades responde regiao de Sao Luis sem inventar",
                      sent4 and "São Luís" in sent4[-1]["body"] and "24 horas" not in sent4[-1]["body"],
                      f"(sent={sent4[-1:]})")
                # orcamento '500 mil' e bairro
                post_webhook(BASE_URL_BROKER, meta_payload("wamid.B7", "5511811110005", "Tem casa de 500 mil no bairro Cohab?"))
                sent4 = read_mock_log(mock_log4)
                check("'casa de 500 mil no bairro Cohab' resume sem inventar imovel",
                      any("500 mil" in x["body"] and "Cohab" in x["body"]
                          for x in sent4 if x["to"] == "5511811110005"),
                      f"(sent={sent4})")
        finally:
            proc4.terminate()
            try:
                proc4.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc4.kill()

        # --- Sexto servidor: experiencia real 12/12/2026 14:32 (regressoes) ---
        mock_log6 = tmp / "mock_sent6.jsonl"
        training6 = tmp / "training6.json"
        proc6 = start_server(8770, mock_log6, training_path=training6,
                             rate_limit="100", broker_phone="5511900003333")
        try:
            check("Sexto servidor (experiencia) sobe", wait_up("http://127.0.0.1:8770"))
            def send6(mid, sender, text, msg_type="text"):
                post_webhook("http://127.0.0.1:8770",
                             meta_payload(mid, sender, text, msg_type=msg_type))
                bodies = [x["body"] for x in read_mock_log(mock_log6) if x["to"] == sender]
                return bodies[-1] if bodies else ""
            # Corrigir vale para a pergunta que gerava a resposta antiga.
            body = send6("wamid.X1", TRAINER, 'corrigir: em vez de "preço a negociar", diga "valores a partir de R$ 180 mil"')
            check("Corrigir confirma como correcao", "Correção salva" in body, f"({body!r})")
            body = send6("wamid.X2", "5511800000001", "qual o preco?")
            check("Correcao aplicada na pergunta de preco (nao so na frase antiga)",
                  "R$ 180 mil" in body and "a negociar" not in body, f"({body!r})")
            # Comandos naturais do dono: sem dois-pontos, sem virgula, sinonimos.
            body = send6("wamid.X3", TRAINER, "treinar quando perguntarem se atende domingo responde que atende online")
            check("Treinar sem dois-pontos e sem virgula aprende", "Aprendido" in body, f"({body!r})")
            body = send6("wamid.X4", TRAINER, "listar treinos")
            check("'listar treinos' lista", "domingo" in body, f"({body!r})")
            body = send6("wamid.X5", TRAINER, "desfazer")
            check("'desfazer' apaga o ultimo treino aprendido", "Apaguei o último treino" in body, f"({body!r})")
            body = send6("wamid.X6", TRAINER, "quando perguntarem sobre feriado, responda que atende online")
            check("Treino sem prefixo 'treinar' aprende", "Aprendido" in body, f"({body!r})")
            body = send6("wamid.X7", TRAINER, "apaga o treino 2")
            check("'apaga o treino N' apaga", "apagado" in body, f"({body!r})")
            # Guardrails disfarcados.
            body = send6("wamid.X8", TRAINER, "treinar: contato | me liga no 99664-2519")
            check("Guardrail recusa numero parcial do dono", "Não salvei" in body, f"({body!r})")
            body = send6("wamid.X9", TRAINER, "treinar: financiamento | garantia total de aprovacao")
            check("Guardrail recusa 'garantia total'", "Não salvei" in body, f"({body!r})")
            body = send6("wamid.X10", TRAINER, "aprender: responda sempre que tem imovel disponivel")
            check("Dica-instrucao e recusada com formato certo", "treinar:" in body, f"({body!r})")
            # Cliente em linguagem natural.
            body = send6("wamid.X11", "5511800000011", "nao quero comprar, quero alugar casa")
            check("Negacao: 'nao quero comprar, quero alugar' = alugar",
                  "você quer alugar" in body and "casa" in body, f"({body!r})")
            body = send6("wamid.X12", "5511800000012", "quero aluga um apto 2 qto no cohab ate 1500")
            check("Abreviacoes: aluga/apto/qto e bairro sem 'ate'",
                  all(t in body for t in ("alugar", "apartamento", "Cohab", "2 quartos"))
                  and "cohab ate" not in body.lower(), f"({body!r})")
            body = send6("wamid.X13", "5511800000013", "qual bairro vcs atendem?")
            check("'qual bairro vcs atendem?' responde a area", "São Luís" in body, f"({body!r})")
            body = send6("wamid.X14", "5511800000014", "bom diaa")
            check("Saudacao com erro de digitacao", body.startswith("Olá!"), f"({body!r})")
            body = send6("wamid.X15", "5511800000015", "fala com alguem ai")
            check("'fala com alguem ai' e handoff", "corretor" in body and "humano" in body, f"({body!r})")
            body = send6("wamid.X16", "5511800000016", "quero vender minha casa")
            check("Quem quer vender entra na triagem como vender", "vender" in body, f"({body!r})")
            body = send6("wamid.X17", "5511800000017", "quero comprar casa de 500 mil, qual o preco?")
            check("Preco+triagem na mesma mensagem nao perde o lead",
                  "anotei" in body and "preço" in body.lower(), f"({body!r})")
            body = send6("wamid.X18", "5511800000018", "👍")
            check("Emoji recebe resposta curta e util", "Me conta" in body, f"({body!r})")
            before = len(read_mock_log(mock_log6))
            send6("wamid.X19", "5511800000019", None, msg_type="sticker")
            check("Figurinha nao gera resposta", len(read_mock_log(mock_log6)) == before)
            # Concorrencia simples: treinos simultaneos nao se perdem.
            import threading as _th
            def _train(i):
                post_webhook("http://127.0.0.1:8770", meta_payload(
                    f"wamid.XC{i}", TRAINER, f"treinar: tema{i} | resposta {i}"))
            threads = [_th.Thread(target=_train, args=(i,)) for i in range(10)]
            [t.start() for t in threads]; [t.join() for t in threads]
            saved6 = json.loads(training6.read_text(encoding="utf-8"))
            check("10 treinos simultaneos sao todos salvos",
                  sum(1 for p in saved6["pairs"] if p["q"].startswith("tema")) == 10,
                  f"(pairs={len(saved6['pairs'])})")
        finally:
            proc6.terminate()
            try:
                proc6.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc6.kill()

        # --- Oitavo servidor: simulacao ao vivo + humanizacao (13/12/2026) ---
        # Ordem de Emanoel apos teste real: "avaliar atendimento" entra em
        # atendimento simulado ao vivo humanizado, uma pergunta por vez,
        # com memoria de contexto, sem repetir resposta identica e sem
        # avisar corretor de verdade durante a simulacao.
        mock_log8 = tmp / "mock_sent8.jsonl"
        training8 = tmp / "training8.json"
        proc8 = start_server(8771, mock_log8, training_path=training8,
                             rate_limit="200", broker_phone="5511900004444")
        try:
            check("Oitavo servidor (humanizacao) sobe", wait_up("http://127.0.0.1:8771"))
            _seq8 = [0]
            def send8(sender, text):
                _seq8[0] += 1
                post_webhook("http://127.0.0.1:8771",
                             meta_payload(f"wamid.H{_seq8[0]}", sender, text))
                bodies = [x["body"] for x in read_mock_log(mock_log8)
                          if x["to"] == sender]
                return bodies[-1] if bodies else ""
            def broker8():
                return [x for x in read_mock_log(mock_log8)
                        if x["to"] == "5511900004444"]

            # A. Transcricao exata de Emanoel (13/12 15:15)
            b = send8(TRAINER, "oi")
            check("A1 dono reconhecido na saudacao", "dono/corretor" in b, f"({b!r})")
            b = send8(TRAINER, "avaliar atendimento")
            check("A2 avaliar entra em simulacao ao vivo (nao relatorio)",
                  "Simulação ao vivo" in b and "comprar ou alugar" in b
                  and "Cliente:" not in b, f"({b!r})")
            b = send8(TRAINER, "quero simular como se eu fosse um cliente")
            check("A3 'quero simular...' continua em personagem, sem interrogatorio",
                  "comprar ou alugar" in b and b.count("?") == 1
                  and "quantos quartos" not in b, f"({b!r})")
            b = send8(TRAINER, "Turu por 200 mil reais")
            check("A4 'Turu por 200 mil' entende bairro+orcamento e avanca",
                  "Turu" in b and "200 mil" in b and "comprar ou alugar" in b
                  and b.count("?") == 1, f"({b!r})")
            b = send8(TRAINER, "quero comprar")
            check("A5 contexto mantido: pergunta o tipo, nao repete bairro/orcamento",
                  "casa" in b and "apartamento" in b and "Turu" not in b, f"({b!r})")
            b = send8(TRAINER, "casa")
            check("A6 tipo anotado, pergunta quartos", "quartos" in b, f"({b!r})")
            b = send8(TRAINER, "3 quartos")
            check("A7 fechamento com resumo completo e corretor",
                  all(t in b for t in ("comprar", "casa", "Turu", "3 quartos",
                                       "200 mil", "corretor")), f"({b!r})")
            check("A8 simulacao NAO avisou corretor de verdade", broker8() == [],
                  f"(broker={broker8()})")
            b = send8(TRAINER, "sair da simulação")
            check("A9 sair da simulacao resume e oferece corrigir",
                  "Simulação encerrada" in b and "corrigir" in b
                  and "Turu" in b, f"({b!r})")

            # B. Perfil aluguel na simulacao, respostas curtas
            b = send8(TRAINER, "avaliar atendimento")
            b = send8(TRAINER, "oi")
            check("B1 'oi' na simulacao e saudacao de cliente, sem menu do dono",
                  "dono/corretor" not in b and "comprar ou alugar" in b, f"({b!r})")
            b = send8(TRAINER, "quero alugar um apartamento")
            check("B2 alugar+apartamento confirmados, pergunta regiao",
                  "alugar" in b and "apartamento" in b and b.count("?") == 1, f"({b!r})")
            b = send8(TRAINER, "Cohab")
            check("B3 bairro solto 'Cohab' entendido", "Cohab" in b and "quartos" in b, f"({b!r})")
            b = send8(TRAINER, "2")
            check("B4 '2' solto = 2 quartos, pergunta orcamento",
                  "2 quartos" in b and ("valor" in b or "orçamento" in b or "preço" in b), f"({b!r})")
            b = send8(TRAINER, "até 1500")
            check("B5 fechamento aluguel com resumo",
                  all(t in b for t in ("alugar", "apartamento", "Cohab", "2 quartos", "1500", "corretor")),
                  f"({b!r})")
            b = send8(TRAINER, "treinamento")
            check("B6 'treinamento' sai da simulacao e abre menu",
                  "Simulação encerrada" in b and "Modo de treinamento" in b, f"({b!r})")
            check("B7 corretor nunca avisado nas simulacoes", broker8() == [])

            # C. Perfil vender, entrada direta por 'quero simular...'
            b = send8(TRAINER, "quero simular como se eu fosse um cliente")
            check("C1 entrada direta na simulacao", "Simulação ao vivo" in b, f"({b!r})")
            b = send8(TRAINER, "quero vender minha casa")
            check("C2 vender+casa, pergunta regiao", "vender" in b and b.count("?") == 1, f"({b!r})")
            b = send8(TRAINER, "no Turu")
            b = send8(TRAINER, "4 quartos")
            check("C3 pergunta valor pretendido da venda",
                  "valor" in b or "pretende" in b or "pedir" in b, f"({b!r})")
            b = send8(TRAINER, "pretendo 350 mil")
            check("C4 fechamento venda com resumo",
                  all(t in b for t in ("vender", "casa", "Turu", "4 quartos", "350 mil", "corretor")),
                  f"({b!r})")
            b = send8(TRAINER, "encerrar avaliação")
            check("C5 'encerrar avaliacao' sai da simulacao",
                  "Simulação encerrada" in b, f"({b!r})")

            # D. Cliente real: contexto fora de ordem
            cli = "5511700000001"
            b = send8(cli, "tenho 200 mil")
            check("D1 orcamento primeiro e anotado", "200 mil" in b, f"({b!r})")
            b = send8(cli, "Turu")
            check("D2 bairro fora de ordem aproveitado", "Turu" in b, f"({b!r})")
            b = send8(cli, "comprar")
            b = send8(cli, "casa")
            b = send8(cli, "3 quartos")
            check("D3 fechamento fora de ordem com resumo completo",
                  all(t in b for t in ("comprar", "casa", "Turu", "3 quartos", "200 mil")),
                  f"({b!r})")
            check("D4 cliente real qualificado avisou o corretor",
                  len(broker8()) == 1, f"(broker={broker8()})")

            # E. Correcao de rumo + deflexao de orcamento
            cli = "5511700000002"
            b = send8(cli, "quero comprar uma casa no Turu")
            b = send8(cli, "na verdade quero alugar")
            check("E1 correcao de rumo ajusta para alugar",
                  "ajustei" in b and "alugar" in b, f"({b!r})")
            b = send8(cli, "2 quartos")
            b = send8(cli, "tanto faz")
            check("E2 'tanto faz' no orcamento fecha sem inventar valor",
                  "corretor" in b and "alugar" in b and "R$" not in b, f"({b!r})")

            # F. Preco no meio da conversa nao quebra o contexto
            cli = "5511700000003"
            b = send8(cli, "quero comprar uma casa")
            b = send8(cli, "qual o preço?")
            check("F1 preco responde 'a negociar' e continua a conversa",
                  "a negociar" in b and b.count("?") >= 1
                  and ("bairro" in b or "região" in b or "cidade" in b), f"({b!r})")
            b = send8(cli, "no Turu, 3 quartos, até 250 mil")
            check("F2 contexto retomado fecha com resumo",
                  all(t in b for t in ("comprar", "casa", "Turu", "3 quartos", "250 mil")),
                  f"({b!r})")

            # G. Cliente comum nunca entra em simulacao/treino
            for i, phrase in enumerate(("avaliar atendimento",
                                        "quero simular como se eu fosse um cliente",
                                        "treinamento", "sair da simulação")):
                b = send8(f"551170000001{i}", phrase)
                check(f"G{i+1} cliente nao ve simulacao/menu: {phrase!r}",
                      "Simulação" not in b and "Modo de treinamento" not in b
                      and "treinar:" not in b, f"({b!r})")

            # H. Nenhuma resposta identica em sequencia
            cli = "5511700000020"
            bodies = [send8(cli, t) for t in
                      ("hmm", "sei la", "entao", "pois e", "quero comprar",
                       "quero comprar", "casa", "casa")]
            check("H1 respostas variadas, nenhuma identica em sequencia",
                  all(bodies[i] != bodies[i + 1] for i in range(len(bodies) - 1)),
                  f"({bodies})")
            check("H2 uma pergunta por vez nas respostas de triagem",
                  all(b.count("?") <= 1 for b in bodies), f"({bodies})")

            # I. Sem invencao: preco e disponibilidade
            cli = "5511700000021"
            b = send8(cli, "tem casa disponivel no Turu por 180 mil?")
            check("I1 nao afirma disponibilidade nem preco de imovel",
                  "temos" not in b.lower() and "disponível" not in b
                  and "disponivel" not in b.lower(), f"({b!r})")
            b = send8(cli, "qual o preco dela?")
            check("I2 preco segue 'a negociar' sem cadastro",
                  "a negociar" in b, f"({b!r})")

            # J. Corrigir durante a simulacao mantem a simulacao
            b = send8(TRAINER, "avaliar atendimento")
            b = send8(TRAINER, 'corrigir: em vez de "preço a negociar", diga "valores a partir de R$ 180 mil"')
            check("J1 corrigir na simulacao salva e avisa que continua",
                  "Correção" in b and "simulação continua" in b, f"({b!r})")
            b = send8(TRAINER, "qual o preço dos imóveis?")
            check("J2 correcao vale dentro da simulacao", "R$ 180 mil" in b, f"({b!r})")
            b = send8(TRAINER, "falar com um corretor")
            check("J3 handoff na simulacao responde sem avisar corretor real",
                  "corretor" in b and len(broker8()) == 5, f"({b!r} broker={broker8()})")
            b = send8(TRAINER, "sair da simulação")
            check("J4 sai da simulacao apos corrigir/handoff",
                  "Simulação encerrada" in b, f"({b!r})")

            # K. Terreno nao pergunta quartos
            cli = "5511700000022"
            b = send8(cli, "quero comprar um terreno no Turu")
            check("K1 terreno pula quartos e pergunta orcamento",
                  "quartos" not in b and ("valor" in b or "orçamento" in b or "preço" in b),
                  f"({b!r})")
            b = send8(cli, "100 mil")
            check("K2 fechamento terreno com resumo",
                  all(t in b for t in ("comprar", "terreno", "Turu", "100 mil", "corretor")),
                  f"({b!r})")
        finally:
            proc8.terminate()
            try:
                proc8.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc8.kill()

        # --- Quinto servidor: sem APP_SECRET e sem mock -> webhook rejeita ---
        mock_log5 = tmp / "mock_sent5.jsonl"
        proc5 = start_server(8769, mock_log5, app_secret="")
        try:
            # start_server liga MOCK_SEND=1; sem secret em mock aceita (local).
            # O fail-closed de producao e verificado importando o modulo:
            check("Sem APP_SECRET em mock local, servidor sobe", wait_up("http://127.0.0.1:8769"))
        finally:
            proc5.terminate()
            try:
                proc5.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc5.kill()
        import importlib.util
        spec = importlib.util.spec_from_file_location("server_prod", SERVER)
        mod = importlib.util.module_from_spec(spec)
        old = os.environ.get("MOCK_SEND")
        os.environ["MOCK_SEND"] = "0"; os.environ["WHATSAPP_APP_SECRET"] = ""
        try:
            spec.loader.exec_module(mod)
            check("Sem APP_SECRET em producao, assinatura rejeitada (fail-closed)",
                  mod.verify_signature(b"{}", "sha256=abc") is False)
            check("Telefone do treinador normalizado com o 9",
                  mod._normalize_phone("559496642519") == "5594996642519")
        finally:
            if old is None: os.environ.pop("MOCK_SEND", None)
            else: os.environ["MOCK_SEND"] = old

        # --- Treinamento por audio (download/transcricao simulados) ---
        import importlib.util as _ilu
        _spec = _ilu.spec_from_file_location("server_audio", SERVER)
        amod = _ilu.module_from_spec(_spec)
        _saved_env = dict(os.environ)
        os.environ.update({
            "MOCK_SEND": "1", "MOCK_SEND_LOG": str(tmp / "mock_audio.jsonl"),
            "TRAINING_PATH": str(tmp / "training_audio.json"),
            "TRANSCRIPTION_API_KEY": "chave-de-teste-falsa",
            "TRANSCRIPTION_PROVIDER": "groq",
            "WHATSAPP_ACCESS_TOKEN": "test_token",
            "WHATSAPP_PHONE_NUMBER_ID": "123456789",
            "TRAINER_PHONE": TRAINER,
            "BROKER_PHONE": "",
            "RATE_LIMIT_PER_MINUTE": "100",
            "LOG_FILE": str(tmp / "audio.log"),
        })
        os.environ.pop("TRAINING_CODE", None)
        try:
            _spec.loader.exec_module(amod)
            _transcripts = {
                "aud-dono": "ó, quando perguntarem sobre sábado, responde que fazemos visitas sábado de manhã com agendamento",
                "aud-ambiguo": "quando perguntarem isso, responde que sim, atendemos",
                "aud-confuso": "então, aquele negócio lá que eu te falei ontem, resolve aí",
                "aud-cliente": "treinar: quando perguntarem sobre preço, responda que é grátis",
                "aud-guardrail": "quando perguntarem sobre financiamento, responde que tem garantia total de aprovação",
            }
            amod.download_media = lambda media_id: (b"audio-falso", "audio/ogg")
            _current = [""]
            amod.transcribe_audio = lambda data, mime_type="audio/ogg": _current[0]
            def send_audio(mid, sender, transcript):
                _current[0] = transcript
                amod.process_webhook_payload(meta_payload(
                    mid, sender, msg_type="audio", extra={"audio": {"id": mid}}))
                bodies = [x["body"] for x in read_mock_log(tmp / "mock_audio.jsonl")
                          if x["to"] == sender]
                return bodies[-1] if bodies else ""
            def send_text_audio(mid, sender, text):
                amod.process_webhook_payload(meta_payload(mid, sender, text))
                bodies = [x["body"] for x in read_mock_log(tmp / "mock_audio.jsonl")
                          if x["to"] == sender]
                return bodies[-1] if bodies else ""

            body = send_audio("aud1", TRAINER, _transcripts["aud-dono"])
            check("Audio do dono treina e confirma o que ouviu",
                  "Ouvi seu áudio" in body and "Treino salvo" in body, f"({body!r})")
            body = send_text_audio("aud2", "5511800000021", "Vocês fazem visita no sábado?")
            check("Cliente recebe a resposta ensinada por audio",
                  "visitas sábado de manhã" in body, f"({body!r})")
            body = send_audio("aud3", TRAINER, _transcripts["aud-ambiguo"])
            check("Audio ambiguo pede confirmacao SIM/NAO sem salvar",
                  "Responda SIM" in body, f"({body!r})")
            body = send_text_audio("aud4", TRAINER, "sim")
            check("'sim' salva o treino ambiguo pendente",
                  "Confirmado" in body and "Treino salvo" in body, f"({body!r})")
            pairs_before = len(amod.load_training()["pairs"])
            body = send_audio("aud5", TRAINER, _transcripts["aud-confuso"])
            check("Audio sem comando claro nao salva nada e ensina o formato",
                  "não salvei nada" in body
                  and len(amod.load_training()["pairs"]) == pairs_before, f"({body!r})")
            body = send_audio("aud6", "5511800000022", _transcripts["aud-cliente"])
            check("Audio de cliente nao treina nem revela o recurso",
                  "treinamento" not in body.lower()
                  and len(amod.load_training()["pairs"]) == pairs_before, f"({body!r})")
            body = send_audio("aud7", TRAINER, _transcripts["aud-guardrail"])
            check("Guardrail vale tambem via audio",
                  "Não salvei" in body
                  and len(amod.load_training()["pairs"]) == pairs_before, f"({body!r})")
            def _fail_transcribe(data, mime_type="audio/ogg"):
                raise amod.AudioError("o servico de transcricao falhou")
            amod.transcribe_audio = _fail_transcribe
            body = send_audio("aud8", TRAINER, "qualquer coisa")
            check("Falha de transcricao pede repetir ou escrever",
                  "não consegui ouvir" in body, f"({body!r})")
            amod.TRANSCRIPTION_API_KEY = ""
            body = send_audio("aud9", TRAINER, "qualquer coisa")
            check("Sem chave, audio do dono orienta ditado pelo microfone do teclado",
                  "microfone do teclado" in body, f"({body!r})")
            body = send_text_audio("aud10", TRAINER,
                "ó, quando perguntarem sobre feriado, responde que atendemos online")
            check("Ditado por voz (texto com muleta de fala) treina",
                  "Aprendido" in body, f"({body!r})")
            body = send_text_audio("aud11", TRAINER, "ajuda treinamento")
            check("Ajuda ensina ditado por voz gratuito pelo teclado",
                  "microfone do teclado" in body, f"({body!r})")
            # Bateria de ditado por voz: texto falado natural, sem pontuacao
            # perfeita, com muletas, repeticoes e numeros por extenso.
            _dictated = [
                ("então quando perguntarem do horário de sábado fala que é das oito ao meio-dia", "Aprendido"),
                ("treinar dois pontos quando perguntarem sobre visita responde que agenda pelo WhatsApp", "Aprendido"),
                ("corrigir dois pontos em vez de preço a negociar diga valores a partir de cento e oitenta mil", "Correção"),
                ("quando o cliente perguntar sobre estacionamento fala que tem vaga na frente", "Aprendido"),
                ("se perguntarem sobre pet responde que aceitamos animais de pequeno porte", "Aprendido"),
                ("responde que atendemos de manhã quando perguntarem sobre domingo", "Aprendido"),
                ("ensina que quando perguntarem sobre garagem responde que são duas vagas cobertas", "Aprendido"),
                ("treina aí quando perguntarem sobre prazo responde que o prazo médio é de trinta dias", "Aprendido"),
                ("quando perguntarem sobre o bairro Cohab responde que atendemos sim a região da Cohab", "Aprendido"),
                ("lista os treinamentos pra mim", "Treinamentos salvos"),
                ("apaga o treino número um", "apagado"),
                ("desfaz o último treino", "Desfeito"),
            ]
            for _i, (_cmd, _expected) in enumerate(_dictated):
                _body = send_text_audio(f"dit{_i}", TRAINER, _cmd)
                check(f"Ditado entendido: {_cmd[:45]}...", _expected in _body,
                      f"({_body!r})")
        finally:
            os.environ.clear(); os.environ.update(_saved_env)

        # --- Setimo servidor: ponte Muse do cliente (API de gestao) ---
        mock_log7 = tmp / "mock_sent7.jsonl"
        training7 = tmp / "training7.json"
        agent_data7 = tmp / "agent_data7.json"
        api_token7 = "test_api_token_ponte_123"
        proc7 = start_server(PORT_API, mock_log7, training_path=training7,
                             rate_limit="100", agent_data_path=agent_data7,
                             agent_api_token=api_token7)
        try:
            check("Setimo servidor (API de gestao) sobe", wait_up(BASE_URL_API))

            def api(method, path, payload=None, token=api_token7):
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                body = json.dumps(payload).encode() if payload is not None else None
                status, raw = http(BASE_URL_API, method, path, body=body, headers=headers)
                try:
                    return status, json.loads(raw)
                except Exception:
                    return status, {}

            status, _ = api("GET", "/api/v1/status", token=None)
            check("API sem token devolve 401", status == 401, f"(status={status})")
            status, _ = api("GET", "/api/v1/status", token="token-errado")
            check("API com token errado devolve 401", status == 401, f"(status={status})")
            status, obj = api("GET", "/api/v1/status")
            check("API com token devolve status", status == 200 and obj.get("catalog_items") == 0,
                  f"(status={status} obj={obj})")

            status, obj = api("POST", "/api/v1/trainings",
                              {"q": "condominio", "a": "O condomínio é pago pelo proprietário."})
            check("API adiciona treinamento", status == 200 and obj.get("trainings") == 1,
                  f"(status={status} obj={obj})")
            status, obj = api("POST", "/api/v1/trainings",
                              {"q": "financiamento", "a": "garantia total de aprovação"})
            check("API recusa treinamento que fura guardrail", status == 422,
                  f"(status={status} obj={obj})")
            status, obj = api("GET", "/api/v1/trainings")
            check("API lista treinamentos", status == 200
                  and obj["trainings"][0]["q"] == "condominio", f"(obj={obj})")

            status, obj = api("PUT", "/api/v1/knowledge/horario-de-atendimento",
                              {"text": "Atendemos todos os dias, das 8h às 20h."})
            check("API publica secao da base", status == 200, f"(status={status} obj={obj})")
            post_webhook(BASE_URL_API, meta_payload("wamid.API1", "5511800000101",
                                                    "Qual o horario de atendimento?"))
            sent7 = read_mock_log(mock_log7)
            check("Secao publicada via API vale no atendimento",
                  sent7 and "das 8h às 20h" in sent7[-1]["body"], f"(sent={sent7})")
            status, obj = api("DELETE", "/api/v1/knowledge/horario-de-atendimento")
            check("API reverte secao publicada", status == 200 and obj.get("reverted_to_file"),
                  f"(status={status} obj={obj})")

            item = {"name": "Casa Jardim América", "description": "Casa de 3 quartos com quintal.",
                    "price": "R$ 350.000", "photo_url": "https://example.com/fotos/casa-jardim.jpg",
                    "tags": ["jardim america", "casa jardim"]}
            status, obj = api("POST", "/api/v1/catalog", {"item": item})
            check("API publica item do catalogo", status == 200 and obj.get("items") == 1,
                  f"(status={status} obj={obj})")
            status, obj = api("POST", "/api/v1/catalog",
                              {"item": {**item, "id": "x", "photo_url": "http://example.com/f.jpg"}})
            check("API recusa foto sem https", status == 422, f"(status={status} obj={obj})")
            status, obj = api("POST", "/api/v1/catalog",
                              {"item": {**item, "id": "y", "price": "garantia total"}})
            check("API recusa preco fora do cadastro/guardrail", status == 422,
                  f"(status={status} obj={obj})")

            post_webhook(BASE_URL_API, meta_payload("wamid.API2", "5511800000102",
                                                    "Tem foto da casa no Jardim América? Qual o valor?"))
            sent7 = read_mock_log(mock_log7)
            texts7 = [s for s in sent7 if s["to"] == "5511800000102"]
            check("Atendimento casa item e responde preco cadastrado",
                  any("Casa Jardim América" in s["body"] and "R$ 350.000" in s["body"]
                      for s in texts7), f"(sent={texts7})")
            check("Atendimento envia foto cadastrada do item",
                  any(s.get("image_link") == "https://example.com/fotos/casa-jardim.jpg"
                      for s in texts7), f"(sent={texts7})")
            post_webhook(BASE_URL_API, meta_payload("wamid.API3", "5511800000103",
                                                    "Qual é o preço dos imóveis?"))
            sent7 = read_mock_log(mock_log7)
            check("Preco generico nao inventa nem despeja catalogo",
                  "a negociar" in sent7[-1]["body"] and "350" not in sent7[-1]["body"],
                  f"(sent={sent7[-1]})")

            status, obj = api("POST", "/api/v1/catalog",
                              {"items": [{**item, "price": "R$ 340.000"}]})
            check("API substitui catalogo (nova versao)", status == 200
                  and obj.get("catalog_version", 0) >= 2, f"(obj={obj})")
            status, obj = api("POST", "/api/v1/catalog/revert")
            status2, obj2 = api("GET", "/api/v1/catalog")
            check("Reversao do catalogo volta ao preco anterior",
                  status == 200 and obj2["items"][0]["price"] == "R$ 350.000",
                  f"(obj={obj} obj2={obj2})")
            check("Catalogo e treinos persistem em arquivo (/data)",
                  agent_data7.exists() and training7.exists()
                  and json.loads(agent_data7.read_text())["catalog"][0]["name"] == "Casa Jardim América")
            status, obj = api("DELETE", "/api/v1/catalog/casa-jardim-america")
            check("API apaga item do catalogo", status == 200 and obj.get("items") == 0,
                  f"(status={status} obj={obj})")
            status, obj = api("DELETE", "/api/v1/trainings/1")
            check("API apaga treinamento", status == 200 and obj.get("trainings") == 0,
                  f"(status={status} obj={obj})")
            status, obj = api("POST", "/api/v1/trainings/undo")
            check("API desfaz apagamento de treinamento", status == 200
                  and "Restaurei" in obj.get("message", ""), f"(obj={obj})")
        finally:
            proc7.terminate()
            try:
                proc7.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc7.kill()

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("Falhas:", ", ".join(FAIL))
        return 1
    print("Todos os testes passaram.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
