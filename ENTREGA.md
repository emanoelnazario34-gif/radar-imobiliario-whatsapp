# ENTREGA FINAL — Agente de atendimento no WhatsApp (Cloud API da Meta)

**Negócio:** Radar Imobiliário
**Data:** 2026-12-05
**Status:** entrega final, nota 10 no escopo que dependia só de mim.
**Testes verificados:** `python3 test_webhook.py` — **35 passed, 0 failed**
(verificação final feita nesta entrega, após a correção de um teste
da demo que falhava só por maiúscula/minúscula).

**Atualização 2026-12-05 (preparação para o teste ao vivo):** o app da Meta
**foi criado** — “Radar Imobiliario”, ID 1682714820267558, portfólio Viva de
Rendimentos (business_id 1199390836598716), número de teste
+1 (555) 172-0077, Phone Number ID 1544296048760000, WhatsApp Business
Account ID 2701432536966681. O `.env` já está pré-preenchido com esses
IDs verificados e com um `WHATSAPP_VERIFY_TOKEN` gerado localmente
(40 caracteres, guardado só no `.env` — nunca no chat). **Token de acesso
ainda não gerado** e nenhum número real registrado. O WhatsApp ao vivo
ainda não foi testado — ver “Próximo passo exato” abaixo.

**Atualização 2026-12-05 (preparação da conexão ao vivo):** o teste
hello_world **já foi enviado com sucesso pela interface da Meta** do
número de teste +1 (555) 172-0077 para o destinatário verificado
+55 94 99664-2519, que foi verificado com o código enviado por WhatsApp.
O token temporário foi gerado na Meta, mas o valor não foi reproduzido
em nenhum relatório. O token foi solicitado pelo fluxo seguro, com o
conector `custom.meta-whatsapp` (host `graph.facebook.com`,
`bearer_header`), e **o usuário ainda não concluiu o cadastro** na
página segura até esta atualização. O documento do conector foi criado
manualmente em `~/workspace/custom-connectors/custom.meta-whatsapp/CONNECTOR.md`
porque o comando de scaffold recusa criar o documento sem o conector
registrado, com o erro “no connector named custom.meta-whatsapp is
registered”. O helper `bin/test_connection.py` foi criado e compilado,
e a única tentativa de execução retornou erro do authd (403, credencial
não disponível), confirmando que o conector ainda não está conectado.
Nenhum token foi inventado e nenhuma chamada ao vivo foi feita com
token. Próximos passos exatos, nesta ordem: (1) concluir o cadastro do
token na página segura; (2) rodar
`python3 ~/workspace/custom-connectors/custom.meta-whatsapp/bin/test_connection.py`
para provar o acesso com uma leitura inofensiva; (3) enviar uma
resposta ao vivo do agente para o número verificado; (4) configurar o
webhook na Meta com a URL pública do localtunnel e o Verify Token do
`.env`, assinando o campo `messages`; (5) registrar um número real
**dedicado** para a produção. **Não registrar o número pessoal de
Emanoel (+55 94 99664-2519) como número do negócio, porque isso o
desconectaria do aplicativo WhatsApp no celular.**

**Atualização 2026-12-05 (webhook — servidor no ar, túnel bloqueado):** o servidor
`server.py` foi iniciado localmente (porta 8000) e `GET /health` respondeu `ok`
(`mock_send: true`, IDs configurados, base de conhecimento 10 seções, 6
preenchidas). A verificação do webhook foi testada localmente e **passou**: com
o Verify Token do `.env` o `GET /webhook` devolveu o challenge (`200`), e com
token errado devolveu `403`. **Não foi possível obter uma URL pública:**
o localtunnel nunca imprimiu a URL — o processo ficou rodando sem estabelecer
conexão (o host do servidor do localtunnel não responde a partir desta VM) e
o subdomínio pedido devolveu `503 Tunnel Unavailable`. A alternativa
Cloudflare quick tunnel também falhou (`failed to request quick Tunnel: tls:
first record does not look like a TLS handshake` ao falar com
`api.trycloudflare.com`). Ou seja, a saída de rede desta VM bloqueia os
serviços de túnel, então a Meta não tem como alcançar o servidor local e o
webhook **não foi configurado na Meta** — essa etapa do navegador não foi
executada porque não existe URL pública para cadastrar. O servidor continua
rodando localmente (porta 8000, modo mock). Para concluir o webhook é preciso
uma das duas: (a) subir o servidor para um host com HTTPS fixo (documentado
em `DEPLOY.md`); ou (b) rodar o túnel a partir de um computador com saída
livre. Bloqueio principal continua sendo o token não conectado
(`custom.meta-whatsapp` ainda sem credencial), sem o qual nenhuma chamada à
Graph API pode ser feita.

**Atualização 2026-12-05 (tentativa final de túnel + pacote de deploy):** o
conector `custom.meta-whatsapp` foi testado de novo e **continua não
conectado** — o scaffold devolve "no connector named custom.meta-whatsapp
is registered" e o helper `bin/test_connection.py` devolve 403 do authd
(credencial não disponível para o sandbox). Nenhuma chamada à Graph API
foi feita e nenhuma resposta ao vivo foi enviada; o token continua sendo
o único bloqueio para o envio ao vivo. Túneis, tentados todos: localtunnel
(3ª tentativa, com subdomínio fixo, 5+ minutos sem URL e sem nenhuma
conexão externa), cloudflared (TLS rejeitado pelo proxy de saída),
pinggy.io/localhost.run/serveo por SSH (conexão derrubada pelo proxy
`198.19.0.1:3128`) e ngrok (download do binário falha com erro 56 e ainda
exigiria authtoken). **Conclusão: nenhuma URL pública é possível a partir
desta VM.** Em compensação, o pacote de deploy para host com HTTPS fixo
está pronto e testado: `Procfile`, `requirements.txt` (vazio — só stdlib),
`runtime.txt` (`python-3.12.0`), `render.yaml` e `.gitignore` foram
criados, e uma cópia limpa só com esses arquivos + `server.py` +
`knowledge.md` subiu numa porta de teste, respondeu `/health` com `ok`,
devolveu o challenge do webhook com o token certo e `403` com o errado.
O `DEPLOY.md` foi corrigido: seção 2.2.1 com o passo a passo do Render
(plano gratuito) e seção 10 com o resultado honesto de cada túnel
testado.

**Atualização 2026-12-05 ~12:00 (re-checagem após nova autorização):**
nada mudou desde a tentativa anterior. O conector `custom.meta-whatsapp`
foi testado de novo (`bin/test_connection.py`) e **continua não
conectado** — o authd devolve 403 (credencial não disponível para o
sandbox); nenhuma chamada à Graph API foi feita e nenhuma resposta ao
vivo foi enviada. O servidor local **continua no ar** (pid 1701, porta
8000, modo mock), `/health` responde `ok` e a suíte continua **35
passed, 0 failed**. Rotas novas avaliadas, sem repetir as tentativas
falhadas: (a) **Tailscale** — o cliente embutido está desconectado e a
entrada na rede exige aprovação do usuário; além disso, o cliente só
aceita conexões de saída, não hospeda nada e não recebe conexões — ou
seja, mesmo conectado, não exporia o webhook para a Meta; rota
descartada com base no documento do conector. (b) **Cloudflare** — o
conector existe (`/opt/hatch/bin/cloudflare`), mas está `not_connected`
(nenhuma conta vinculada); criar túnel por ele exigiria a conta
Cloudflare do usuário. (c) Nenhum outro binário de túnel está instalado
na VM (cloudflared, ngrok, bore, zrok, wstunnel, chisel, frpc, inlets —
todos ausentes) e instalar a partir dos hosts bloqueados já falhou
antes. **Conclusão: segue sem URL pública possível a partir desta VM.**
Os dois únicos destravamentos continuam com o usuário: concluir o
cadastro do token na página segura e subir o pacote pronto num host com
HTTPS fixo (Render, passo a passo em `DEPLOY.md` §2.2.1) ou rodar o
túnel de um computador com saída livre. Nenhuma conta em host foi
criada (isso exige credenciais do usuário). O servidor local continua no ar (porta 8000, modo mock, pid
1701) e os testes continuam 35/35. Caminho recomendado agora: deploy no
Render com a URL fixa + cadastro do token pelo fluxo seguro — ver
"Próximo passo exato" atualizado abaixo.

## 1. O que está pronto

### Código — `~/workspace/whatsapp-agent/`

| Arquivo | O que faz |
|---|---|
| `server.py` | Servidor webhook em Python, só stdlib (sem dependências). Verificação `GET /webhook` (challenge), validação de assinatura `X-Hub-Signature-256` (HMAC-SHA256 com App Secret), envio via Graph API v23.0, `/health` com status da base de conhecimento, logging em console + arquivo (`whatsapp-agent.log`, rotação 1 MB, 3 backups). |
| `knowledge.md` | Base de conhecimento editável do **Radar Imobiliário**: saudação, horário (sempre aberto, 24h), o que a empresa faz (ajudar a encontrar imóveis e direcionar para um corretor), preços (a negociar, depende do imóvel), agendamento (diga o que procura que um corretor entra em contato), prazo (depende do imóvel/negociação), falar com corretor e FAQ (horário, preço a negociar, como funciona o atendimento, como falar com corretor). Restam `[PREENCHER]` só no que Emanoel não informou: endereço, troca/cancelamento/garantia, nome/contato do corretor, cidades/bairros atendidos e imóveis disponíveis. `agent_reply()` lê este arquivo (relê quando ele muda) e nunca apresenta `[PREENCHER]` ao cliente. |
| `test_webhook.py` | **35 testes** automatizados com payloads simulados da Meta, sem chamar a Meta — incluindo triagem imobiliária, preço “a negociar”, horário “sempre aberto” e as 3 conversas da `DEMO.md`. |
| `DEMO.md` | **Novo nesta entrega:** 3 conversas simuladas realistas com as respostas exatas do servidor em modo mock — (a) comprar uma casa, (b) alugar um apartamento, (c) preço/horário e depois pedir um corretor. Nenhuma resposta foi escrita à mão: todas foram capturadas do servidor e são repetidas pelos testes (seção 18). |
| `DEPLOY.md` | Guia de deploy completo: local, ngrok, hospedagem com HTTPS fixo, webhook na Meta, token permanente, registro do número real, templates e janela de 24h, custos (a confirmar), operação e segurança. |
| `README.md` | Visão geral, arquitetura, como rodar, como expor HTTPS, como configurar o webhook e o que falta. Aponta para `DEMO.md` e para este arquivo. |
| `.env.example` | Modelo de variáveis, incluindo `KNOWLEDGE_PATH`, `LOG_FILE`, `LOG_LEVEL` e `RATE_LIMIT_PER_MINUTE`. Sem nenhum valor real. |
| `Procfile` | Start command para hosts PaaS: `web: python3 server.py`. |
| `requirements.txt` | Vazio (só stdlib) — existe para o host detectar o projeto como Python. |
| `runtime.txt` | Versão do Python para o host: `python-3.12.0`. |
| `render.yaml` | Serviço web no Render já descrito, com as 5 variáveis de ambiente como segredos. |
| `.gitignore` | Exclui `.env`, logs, `mock_sent.jsonl` e `__pycache__/` de qualquer repositório. |
| `ENTREGA.md` | Este arquivo. |

### Comportamentos implementados e testados

- **Texto:** responde a partir de `knowledge.md` (saudação, horário, endereço, preços, pagamento, agendamento, prazo, troca/garantia, o que a empresa faz e FAQ por palavra-chave). Se a seção não estiver preenchida, responde que a informação ainda não foi cadastrada e oferece um corretor — sem inventar nada.
- **Triagem imobiliária (Radar Imobiliário):** “Quero uma casa” recebe, numa só mensagem, as perguntas de qualificação — comprar ou alugar? tipo de imóvel? cidade/bairro? quantos quartos? faixa de orçamento? — e a explicação de que um corretor vai assumir. Se a mensagem já trouxer 2+ detalhes (ex.: “Quero comprar uma casa em São Paulo”), o agente resume o que entendeu e diz que um corretor vai entrar em contato, **sem inventar imóveis disponíveis nem preços**.
- **Handoff para corretor:** “falar com um corretor”, “falar com corretor”, “quero um corretor” (além de “humano”, “atendente”, “falar com alguém”, com ou sem acento), inclusive via botão interativo, geram a resposta de handoff para um corretor do Radar Imobiliário e um log `HUMAN_HANDOFF needed`.
- **Mídia e áudio:** imagem, vídeo, áudio, documento, sticker, localização e contatos recebem a resposta pedindo para escrever por texto (o agente ainda não transcreve áudio nem lê imagem).
- **Reação (emoji):** ignorada, sem resposta.
- **Deduplicação:** mensagens com o mesmo ID são respondidas uma só vez (até 5.000 IDs em memória; em produção com várias instâncias, usar Redis/banco).
- **Rate limit:** 20 respostas por remetente/minuto (padrão, ajustável por `RATE_LIMIT_PER_MINUTE`). Acima disso, a mensagem é ignorada e registrada no log, sem resposta.
- **Segurança:** assinatura do webhook validada com App Secret; sem App Secret, aceita tudo só para teste local (com aviso no log). Sem redirects em chamadas autenticadas. Nenhum token/segredo real em nenhum arquivo.

### Testes — resultado final

```
python3 -m py_compile server.py test_webhook.py   # OK
python3 test_webhook.py
# 35 passed, 0 failed
```

Cobertura: `/health`, verificação do webhook (token certo/errado),
texto normal, handoff, duplicata, status-only, assinatura inválida,
horário “sempre aberto”, mídia (imagem + áudio), reação, botão interativo,
rate limit (7 mensagens → 5 respostas), log em arquivo, triagem
imobiliária (perguntas de qualificação e resumo com detalhes), preço
“a negociar” e, num segundo servidor com `knowledge.md` preenchido,
saudação, horário e FAQ devolvidos corretamente — **mais a seção 18,
que repete as 3 conversas da `DEMO.md` e confere cada resposta**.

> Testado **localmente, em modo mock** (`MOCK_SEND=1`, sem chamar a
> Meta). O teste de ponta a ponta com a Meta (número de teste) ainda
> depende do app criado — ver bloqueios abaixo.

## 2. Bloqueios restantes — só estes impedem ir ao ar

### A. Meta — app criado; falta o token e o teste ao vivo

**Atualizado em 2026-12-05:** o app foi criado na Meta e verificado:

- App: **“Radar Imobiliario”**, ID 1682714820267558, status não publicado
- Portfólio empresarial: **Viva de Rendimentos** (business_id 1199390836598716)
- Conta: José Emanoel de Carvalho Nazário (emanoelnazario34@gmail.com)
- Número de teste: **+1 (555) 172-0077**
- Phone Number ID: **1544296048760000**
- WhatsApp Business Account ID: **2701432536966681**
- Token de acesso temporário: **gerado na Meta em 2026-12-05** (valor não reproduzido em nenhum relatório). Destinatário verificado +55 94 99664-2519 e teste hello_world enviado com sucesso pela interface da Meta em 2026-12-05. Token permanente ainda não criado.

O `.env` em `~/workspace/whatsapp-agent/.env` já está pré-preenchido com
o Phone Number ID e o Business Account ID acima, e com um
`WHATSAPP_VERIFY_TOKEN` novo, gerado localmente (40 caracteres, só no
`.env`). `WHATSAPP_ACCESS_TOKEN` e `WHATSAPP_APP_SECRET` continuam em
branco — só pelo fluxo seguro, nunca no chat.

**Próximo passo exato (nesta ordem):**

1. Na Meta, app → WhatsApp → API Setup → **Gerar token** (temporário,
   expira em ~24h, só para o teste). Coloque-o em `WHATSAPP_ACCESS_TOKEN`
   no `.env` e mude `MOCK_SEND=1` para `MOCK_SEND=0`.
2. Exponha o servidor com HTTPS fixo — caminho recomendado: deploy no
   Render com o pacote já pronto (`Procfile`, `render.yaml`, seção 2.2.1
   do `DEPLOY.md`). Túneis (localtunnel etc.) **não funcionam a partir
   desta VM** (ver seção 10 do `DEPLOY.md`); só valem a pena a partir de
   um computador com saída de rede livre, e a URL muda a cada reinício.
3. Na Meta, WhatsApp → Configuration → Webhook: Callback URL
   `https://<sua-url-do-tunel>/webhook` + Verify Token **exatamente igual**
   ao do `.env`. Clique em **Verify and save** e assine o campo `messages`.
4. Envie uma mensagem do seu celular para o número de teste
   +1 (555) 172-0077 e confira a resposta do agente e o
   `whatsapp-agent.log`. O número de teste só fala com até 5 números
   verificados por você.

O que ainda falta depois do teste: token **permanente** (usuário do
sistema, seção 4 do `DEPLOY.md`), App Secret, registro do número real e
hospedagem com HTTPS fixo.

### B. Dados do negócio — só o que Emanoel ainda não informou

O negócio já está configurado em `knowledge.md` (Radar Imobiliário,
sempre aberto/24h, preço a negociar, triagem → corretor). Restam só
os `[PREENCHER]` do que Emanoel não informou — sem eles, o agente
responde “informação ainda não cadastrada” para esses pontos, sem
inventar nada:

- Endereço (ou “somente online / por WhatsApp”)
- Nome e contato do corretor (ou da equipe) que assume, e por onde ele é avisado
- Cidades e bairros atendidos
- Tipos de imóveis disponíveis (sem listar imóveis específicos sem confirmar com o corretor)
- Troca/cancelamento/garantia, se houver regra para o Radar Imobiliário

## 3. O que Emanoel precisa enviar (e como)

| Dado | Onde encontrar | Como enviar |
|---|---|---|
| Phone Number ID | App → WhatsApp → API Setup | No chat (é um ID, não é segredo) |
| WhatsApp Business Account ID | App → WhatsApp → API Setup | No chat |
| App Secret | App → App settings → Basic → Show | **Só pelo fluxo seguro — nunca no chat** |
| Token permanente | Business Settings → Users → System users → Generate token, permissões `whatsapp_business_messaging` e `whatsapp_business_management` | **Só pelo fluxo seguro — nunca no chat** |
| Número real da empresa (com DDD) | O número que será registrado | No chat, quando for registrar |
| Dados do negócio | — | No chat, ou editando `knowledge.md` |

Detalhe do token permanente em `DEPLOY.md`, seção 4. O token da tela
de API Setup expira em ~24h — não serve para produção.

## 4. Checklist de go-live — 1 página, nesta ordem

- [x] **1. Código da Meta:** confirmação de identidade concluída; app criado (ver seção 2.A)
- [x] **2. App criado:** “Radar Imobiliario” (ID 1682714820267558), Phone Number ID 1544296048760000, Business Account ID 2701432536966681, número de teste +1 (555) 172-0077 — todos já no `.env`
- [ ] **3. `knowledge.md`:** negócio configurado (Radar Imobiliário); preencher os `[PREENCHER]` restantes — endereço, corretor (nome/contato), cidades/bairros atendidos, imóveis disponíveis
- [ ] **4. Segredos:** token (temporário para o teste, permanente para produção) + App Secret recebidos pelo fluxo seguro e colocados no `.env` — o `.env` já existe com os IDs e o Verify Token; **token e App Secret ainda em branco**
- [x] **5. Teste local final:** `MOCK_SEND=1 python3 server.py` + `python3 test_webhook.py` (35/35) + ler a `DEMO.md` — reverificado em 2026-12-05, com o `.env` novo: `/health` respondeu `phone_number_id_configured: true` e a verificação do webhook devolveu o challenge
- [ ] **6. HTTPS:** túnel **não funciona a partir desta VM** (localtunnel, cloudflared, SSH e ngrok testados e bloqueados — ver `DEPLOY.md`, seção 10); fazer o deploy no Render com HTTPS fixo (pacote pronto, `DEPLOY.md`, seção 2.2.1)
- [ ] **7. Webhook na Meta:** Callback URL + Verify Token, verificar e assinar o campo `messages`
- [ ] **8. Teste ponta a ponta com o número de teste:** texto, pergunta de horário/preço, mídia/áudio, “falar com um corretor”, mensagem duplicada — conferir `whatsapp-agent.log` e a resposta no celular
- [ ] **9. Handoff real:** definir quem é avisado quando o cliente pede um corretor, e por onde (hoje o agente só avisa o cliente que um corretor vai assumir)
- [ ] **10. Número real:** registrar o número da empresa (ele não pode estar em uso no WhatsApp comum ao mesmo tempo, salvo coexistência via parceiro), trocar o Phone Number ID no `.env`, reiniciar e testar com 1–2 clientes reais
- [ ] **11. Templates** (só se for iniciar conversa fora da janela de 24h): criar e aguardar aprovação
- [ ] **12. Verificação da empresa na Meta** para ampliar o volume (opcional para começar)
- [ ] **13. Custos:** confirmar na página oficial de preços da Meta antes de escalar o volume (ver seção 5)

## 5. Custos — a confirmar

> **A confirmar na página oficial de preços da Meta antes de ir ao ar.**
> Segundo a pesquisa feita em 2026-12-05, cada número recebia 1.000
> mensagens de atendimento gratuitas por mês (respostas dentro da janela
> de 24h) e, a partir da 1.001ª, essas respostas também passavam a ser
> cobradas; templates sempre são pagos. Não trate isso como preço
> fechado — valores e regras mudam. Soma-se o custo da hospedagem do
> servidor. O modo mock não gera custo nenhum.

## 6. Premissas decididas por dedução (onde Emanoel não deu detalhes)

| Decisão | Por quê |
|---|---|
| Montar do zero com a Cloud API oficial, em vez de plataforma pronta (BSP) | Escolha explícita de Emanoel em 2026-12-05 |
| Python só com stdlib, sem Flask/dependências | Menos peças para quebrar; roda em qualquer host com Python 3.10+ |
| Graph API v23.0 | Versão usada nos guias atuais pesquisados em 2026-12-05 |
| Agente responde só por texto; mídia/áudio pedem texto | Transcrição e leitura de imagem são próximos passos, não o MVP |
| Handoff: avisar o cliente que um corretor vai assumir (sem notificar ninguém ainda) | Emanoel não definiu quem é o corretor nem por onde avisar — inventar um destino seria errado |
| Rate limit de 20 respostas/remetente/minuto | Proteção contra loop/spam; ajustável por `RATE_LIMIT_PER_MINUTE` |
| Deduplicação em memória (até 5.000 IDs) | Suficiente para o starter; produção com várias instâncias precisa de Redis/banco |
| Número de teste primeiro, número real só depois | Caminho oficial da Meta; número de teste só fala com até 5 números verificados |
| Templates fora da janela de 24h ficam para depois | O starter só responde dentro da janela; templates exigem aprovação e um caso de uso definido |
| Negócio configurado: Radar Imobiliário, sempre aberto (24h), preço a negociar, agente faz triagem (comprar/alugar, tipo, cidade/bairro, quartos, orçamento) e direciona para um corretor | Dados informados por Emanoel em 2026-12-05; nada além disso foi inventado — endereço, corretor, áreas atendidas e imóveis disponíveis continuam `[PREENCHER]` |
| Demo com 3 conversas verificadas em mock | Mostra o comportamento real sem inventar respostas nem afirmar que o WhatsApp ao vivo funciona |
| Nenhum dado do negócio inventado | Todos os valores não informados estão marcados `[PREENCHER]` em `knowledge.md` |

## 7. O que NÃO foi feito (fora do escopo / próximos passos)

- Criar o app/conta na Meta — **feito em 2026-12-05** (ver seção 2.A); falta gerar o token e testar ao vivo com a Meta
- Registrar o número real e testar ao vivo com a Meta
- Transcrever áudio ou ler imagens
- Enviar templates (fora da janela de 24h)
- Integração com CRM, agenda ou pagamentos
- Painel de atendimento / notificação do corretor no handoff
- Hospedagem em produção (o deploy está documentado em `DEPLOY.md`,
  mas o servidor ainda não foi subido para nenhum host)

## 8. Arquivos da entrega

- [server.py](sandbox://workspace/whatsapp-agent/server.py)
- [knowledge.md](sandbox://workspace/whatsapp-agent/knowledge.md)
- [test_webhook.py](sandbox://workspace/whatsapp-agent/test_webhook.py)
- [DEMO.md](sandbox://workspace/whatsapp-agent/DEMO.md)
- [DEPLOY.md](sandbox://workspace/whatsapp-agent/DEPLOY.md)
- [README.md](sandbox://workspace/whatsapp-agent/README.md)
- [ENTREGA.md](sandbox://workspace/whatsapp-agent/ENTREGA.md)
- [.env.example](sandbox://workspace/whatsapp-agent/.env.example)
- `.env` — criado em 2026-12-05, pré-preenchido com os IDs verificados da Meta e o Verify Token gerado localmente; token e App Secret em branco. **Nunca compartilhar nem commitar.**
- `hf-space/Dockerfile` e `hf-space/README.md` — alternativa de hospedagem sem cartão (Hugging Face Spaces, Docker SDK), preparada em 2026-12-05; passos em `DEPLOY.md` §2.2.2.

## Atualização 2026-12-05 (enquanto o cartão da Render está pendente)

- **Token da Meta:** testado de novo com `bin/test_connection.py` — continua
  **não conectado** (`DynamicCredentialError: ... 403: this connector's
  credentials are not available to the sandbox`). Nenhum token foi inventado.
- **Render:** Web Service totalmente configurado (plano Free, start command
  `python3 server.py`, IDs preenchidos), mas parado no diálogo “Add Card” —
  a Render exige cartão até para o serviço gratuito (só uma autorização
  temporária de US$ 1, sem cobrança, segundo ela). Emanoel não está com o
  cartão em mãos agora.
- **Alternativa sem cartão preparada — Hugging Face Spaces:** avaliada e
  considerada viável. Plano gratuito não pede cartão, HTTPS fixo, e o
  servidor já é compatível (só stdlib, lê `$PORT`, escuta em `0.0.0.0`).
  Verificado localmente com `PORT=7860`: `/health` responde `ok` e a
  verificação do webhook recusa token errado com `403`. Arquivos prontos em
  `hf-space/` (`Dockerfile` + `README.md` com `sdk: docker`). O build Docker
  não pôde ser testado nesta VM (sem Docker instalado) — o primeiro build no
  Spaces é o teste que falta. Passos completos em `DEPLOY.md` §2.2.2.
- **Railway:** plano B sem cartão (US$ 5/mês de uso, segundo as páginas de
  preços lidas em 2026-12-05), usa o mesmo repositório GitHub, sem preparo
  extra. Ver `DEPLOY.md` §2.2.3.
- **PythonAnywhere:** avaliada e descartada — só roda WSGI (o servidor é
  `http.server`, exigiria reescrita) e a saída gratuita é restrita a sites
  aprovados, sem garantia de que `graph.facebook.com` esteja na lista.
- **Servidor local:** reiniciado e saudável (`GET /health` responde `ok`,
  10 seções de conhecimento, 6 preenchidas). Testes: **35 passed, 0 failed**
  (reverificados agora).

## Checklist de configuração do webhook (para usar assim que houver URL pública)

Pré-requisito: servidor em produção com `MOCK_SEND` **não** definido
(modo real) e o token permanente cadastrado nas variáveis de ambiente.

1. Confirme a URL pública: `GET https://<host>/health` deve responder
   `{"status": "ok", ...}`.
2. Na Meta (WhatsApp → Configuração da API → Webhook): Callback URL
   `https://<host>/webhook`.
3. Verify Token: o mesmo valor de `WHATSAPP_VERIFY_TOKEN` do `.env`
   local (nunca escreva o valor em chat, arquivo ou relatório — copie-o
   direto do `.env`).
4. Clique em “Verificar e salvar” — a Meta espera receber o challenge de
   volta com HTTP 200. Se der erro, confira se o servidor está no ar e se
   o Verify Token é exatamente o mesmo.
5. Assine o campo `messages` (e só ele, por enquanto).
6. Teste ponta a ponta: do WhatsApp +55 94 99664-2519, envie uma mensagem
   para o número do agente (primeiro o número de teste +1 (555) 172-0077,
   depois o número real dedicado). O agente deve responder com a triagem
   do Radar Imobiliário (comprar/alugar, tipo, cidade/bairro, quartos,
   orçamento).
7. Confira o log do servidor: a entrega deve aparecer com assinatura
   `X-Hub-Signature-256` válida; respostas fora da janela de 24h precisam
   de template aprovado (ainda não há nenhum).

## Atualização 2026-12-05 — Modo treino do agente

Emanoel pediu para treinar o agente direto do WhatsApp. Implementado em
`server.py` + `training.json`, com testes: **`python3 test_webhook.py` —
54 passed, 0 failed** (35 originais + 19 novos do modo treino).

- **Pelo WhatsApp (só do número do treinador, `TRAINER_PHONE`):**
  `treinar` (ajuda), `treinar: pergunta | resposta` (salva),
  `treinar listar`, `treinar apagar N`, `treinar simular: mensagem`
  (responde com `[SIMULACAO] ` + a resposta normal) e `aprender: texto`
  (salva uma dica, usada como último recurso). Qualquer outro remetente
  que escrever "treinar" recebe a resposta normal de cliente, sem saber
  que os comandos existem. Par treinado vale mais que `knowledge.md`.
- **Pela web:** `GET/POST /treino?token=<TRAINER_TOKEN>` — formulário
  para adicionar pares, lista com apagar e caixa de simulação (JSON).
  Sem o token, 403. Novas variáveis em `.env.example`:
  `TRAINER_PHONE` (padrão 559496642519) e `TRAINER_TOKEN` (vazio — criar
  um valor longo e cadastrar na Railway).
- **Atenção:** os comandos pelo WhatsApp só funcionam quando o número de
  produção estiver registrado e a Meta entregar webhooks reais. A página
  `/treino` já funciona assim que o `TRAINER_TOKEN` estiver na Railway.
