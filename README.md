# Agente de atendimento no WhatsApp — Cloud API da Meta

Código inicial (starter) do agente de atendimento a clientes do Emanoel,
montado do zero com a **WhatsApp Cloud API oficial da Meta** (Graph API v23.0).
Somente biblioteca padrão do Python — sem Flask, sem dependências externas.

## Arquitetura

```
Cliente no WhatsApp
      │  escreve
      ▼
Meta — WhatsApp Cloud API
      │  POST /webhook (mensagem recebida)
      ▼
Este servidor (server.py)
      │  1. valida a assinatura X-Hub-Signature-256
      │  2. identifica handoff ("humano", "atendente", "falar com um corretor")
      │  3. responde a partir de knowledge.md e faz a triagem imobiliária
      │     (comprar/alugar, tipo, cidade/bairro, quartos, orçamento)
      │     e direciona para um corretor do Radar Imobiliário
      │  POST https://graph.facebook.com/v23.0/{PHONE_NUMBER_ID}/messages
      ▼
Meta — WhatsApp Cloud API
      │  entrega a resposta
      ▼
Cliente no WhatsApp
```

**Estado atual:** o agente responde a partir de `knowledge.md`
(saudação, horário, endereço, preços, agendamento, FAQ), faz a triagem
imobiliária do **Radar Imobiliário** (sempre aberto, 24h; preço a
negociar) e passa para um corretor quando o cliente pede ou quando já
deu detalhes suficientes. Se uma seção de `knowledge.md` ainda
tiver `[PREENCHER]`, ele **não inventa** o dado: diz que a informação
ainda não foi cadastrada e oferece falar com um corretor. Mídia e áudio
recebem um pedido para escrever por texto; reações (emoji) são ignoradas.
Há deduplicação por ID da mensagem e rate limit por remetente
(20/min, ajustável). Logs vão para console e `whatsapp-agent.log`.

Ver as conversas simuladas em [`DEMO.md`](sandbox://workspace/whatsapp-agent/DEMO.md)
e a entrega final em [`ENTREGA.md`](sandbox://workspace/whatsapp-agent/ENTREGA.md).

## Arquivos

| Arquivo | O que é |
|---|---|
| `server.py` | Servidor webhook + envio pela Cloud API + handoff para corretor + triagem imobiliária + leitura de `knowledge.md` |
| `knowledge.md` | Base de conhecimento editável do Radar Imobiliário — **preencha os `[PREENCHER]` restantes antes de ir ao ar** |
| `test_webhook.py` | Teste com payloads simulados da Meta (sem chamar a Meta de verdade) — 54 testes |
| `DEMO.md` | 3 conversas simuladas realistas, com as respostas exatas do servidor em modo mock |
| `DEPLOY.md` | Guia de deploy: local, ngrok, hospedagem, webhook, token permanente, número real, templates, custos |
| `ENTREGA.md` | Entrega final: o que está pronto, o que falta e o checklist de go-live em 1 página |
| `.env.example` | Modelo das variáveis — copie para `.env` e preencha |
| `README.md` | Este arquivo |

## Base de conhecimento (`knowledge.md`)

É o arquivo que o agente lê para responder. Edite-o e substitua cada
`[PREENCHER]` pelo dado real do seu negócio: saudação, horário, endereço,
o que a empresa faz, preços/pagamento, agendamento, prazo, troca/
cancelamento/garantia, falar com humano e perguntas frequentes (`Q:`/`A:`).

O servidor relê o arquivo quando ele muda no disco — não precisa
reiniciar para testar uma mudança de texto. `/health` informa quantas
seções estão preenchidas (`knowledge_sections_filled`).

> **Regra de segurança:** se uma seção ainda tiver `[PREENCHER]`, o
> agente nunca mostra isso ao cliente. Ele responde que a informação
> ainda não foi cadastrada e oferece falar com um humano.

## Modo treino — ensinar o agente pelo WhatsApp ou pelo navegador

O dono (Emanoel) pode treinar o agente direto do WhatsApp ou pela página
web `/treino`. O treino fica em `training.json` (`{"pairs": [...],
"notes": [...]}`) e vale mais que `knowledge.md`: um par treinado
responde antes das regras da base de conhecimento.

**Pelo WhatsApp** — só funciona para mensagens do número do treinador
(`TRAINER_PHONE`, padrão 559496642519). Qualquer outro remetente que
escrever "treinar" recebe a resposta normal de cliente, sem saber que
os comandos existem:

- `treinar` — mostra a ajuda com os comandos
- `treinar: pergunta | resposta` — salva o par (separa na primeira `|`)
- `treinar listar` — lista os treinos salvos, numerados
- `treinar apagar N` — apaga o treino número N
- `treinar simular: mensagem` — responde com `[SIMULACAO] ` + a resposta
  que o agente daria a um cliente
- `aprender: texto` — salva uma dica, usada como último recurso quando
  nenhuma outra regra casa com a pergunta do cliente

**Pela web** — funciona hoje, mesmo com a entrega de webhooks da Meta
ainda bloqueada: `https://<dominio>/treino?token=<TRAINER_TOKEN>`.
A página só abre com o `TRAINER_TOKEN` certo (sem ele, 403) e tem
formulário para adicionar pares, lista com botão de apagar e caixa de
simulação. Cadastre o `TRAINER_TOKEN` nas variáveis de ambiente da
Railway antes de usar.

> **Atenção:** os comandos de treino pelo WhatsApp só começam a
> funcionar quando o número de produção estiver registrado e a Meta
> estiver entregando webhooks reais. A página `/treino` já funciona
> assim que o `TRAINER_TOKEN` estiver configurado.

## Como rodar localmente

```bash
cd ~/workspace/whatsapp-agent

# 1. Configurar (só para testar, sem valores reais)
cp .env.example .env
# Edite o .env: coloque um WHATSAPP_VERIFY_TOKEN inventado por você,
# por exemplo: WHATSAPP_VERIFY_TOKEN=meu-token-secreto-123

# 2. Rodar em modo mock (não envia nada para a Meta)
MOCK_SEND=1 python3 server.py
# Servidor em http://localhost:8000 — teste: curl http://localhost:8000/health

# 3. Rodar os testes automatizados
python3 test_webhook.py
```

Para rodar de verdade (enviando pelo número da empresa), preencha o `.env`
com os valores reais e rode sem `MOCK_SEND`:

```bash
python3 server.py
```

> **Nunca** coloque token ou segredo real em arquivo versionado, no chat
> ou em log. O `.env` fica só nesta máquina.

## Como expor HTTPS (a Meta exige URL pública HTTPS)

O webhook precisa ser alcançável pela internet. Para testar:

1. Instale o ngrok (https://ngrok.com/download) e rode:
   ```bash
   ngrok http 8000
   ```
2. Copie a URL HTTPS que o ngrok mostrar, ex.: `https://abc123.ngrok-free.app`
3. A URL do webhook será `https://abc123.ngrok-free.app/webhook`

Para produção, o ideal é hospedar o servidor num serviço com HTTPS fixo
(ex.: VPS, Render, Railway, Fly.io) — o ngrok gratuito muda a URL a cada
reinício e não serve como endereço definitivo.

## Como configurar o webhook na Meta

Pré-requisito: portfólio empresarial na Meta, app em
developers.facebook.com com o caso de uso “Connect with customers through
WhatsApp” e um número (de teste, para começar).

1. No app da Meta, vá em **WhatsApp → Configuration → Webhook → Edit**.
2. **Callback URL:** a URL pública do servidor + `/webhook`
   (ex.: `https://abc123.ngrok-free.app/webhook`).
3. **Verify token:** exatamente o mesmo valor de `WHATSAPP_VERIFY_TOKEN`
   no `.env`.
4. Clique em **Verify and save**. Se falhar, confira se o servidor está
   no ar e se o token bate — o servidor responde ao `GET /webhook` com o
   `hub.challenge` só quando o token confere.
5. Em **Webhook fields**, clique em **Manage** e assine o campo
   **`messages`** (é ele que entrega as mensagens recebidas).
6. Teste: envie uma mensagem do seu celular para o número de teste da
   Meta. O servidor deve registrar o remetente e o texto no log e
   responder (em modo mock, a resposta fica em `mock_sent.jsonl`).

## O que ainda falta para ir ao ar (precisa do Emanoel)

- [ ] **Portfólio empresarial na Meta** (business.facebook.com) — criar
      ou confirmar o existente.
- [ ] **App na Meta for Developers** com o caso de uso de WhatsApp.
- [ ] **Número de teste da Meta** (vem com o app) para o primeiro teste,
      e depois **registrar o número real da empresa** (ele não pode estar
      em uso no WhatsApp comum ao mesmo tempo — ou usar a coexistência,
      via parceiro da Meta).
- [ ] **Token permanente (usuário do sistema)** — o token da tela de
      API Setup expira em ~24h. Criar em Business Settings → Users →
      System users, com as permissões `whatsapp_business_messaging` e
      `whatsapp_business_management`.
- [ ] **Phone Number ID, Business Account ID e App Secret** — copiar do
      painel da Meta para o `.env` (pelo fluxo seguro, nunca no chat).
- [ ] **Base de conhecimento do negócio** — `knowledge.md` já está
      configurado para o Radar Imobiliário (sempre aberto, preço a
      negociar, triagem → corretor). Faltam só os `[PREENCHER]`
      restantes: endereço, nome/contato do corretor, cidades/bairros
      atendidos e imóveis disponíveis. Sem isso, ele só diz que a
      informação ainda não foi cadastrada.
- [ ] **Regra de handoff real** — hoje ele só avisa que um corretor vai
      assumir; falta definir quem é avisado e por onde (ex.: notificação,
      painel, grupo interno).
- [ ] **Hospedagem com HTTPS fixo** para o webhook em produção.
- [ ] **Templates aprovados** para mensagens iniciadas pela empresa
      (fora da janela de 24h após a última mensagem do cliente, só dá
      para enviar com template aprovado).
- [ ] **Verificação da empresa na Meta** — não é obrigatória para começar,
      mas pesa no limite de volume.

## Regras da Meta que afetam o desenho

- **Janela de 24 horas:** depois que o cliente escreve, dá para responder
  com texto livre nesse período. Fora dela, só com template aprovado.
- **Opt-in:** a empresa só pode contatar quem forneceu o número e aceitou
  receber mensagens dela.
- **Número de teste:** só conversa com até 5 números verificados por você.

## Próximos passos sugeridos

1. Emanoel digita o código de confirmação de identidade da Meta (ou
   pede um novo) e conclui a criação do app / número de teste.
2. Preencher os `[PREENCHER]` restantes em `knowledge.md` (endereço,
   corretor, cidades/bairros atendidos).
3. Definir o fluxo de handoff para o corretor (quem é avisado e por onde).
4. Subir o servidor num host com HTTPS fixo e registrar o número real.

Ver a demo em [`DEMO.md`](sandbox://workspace/whatsapp-agent/DEMO.md) e a
entrega final em [`ENTREGA.md`](sandbox://workspace/whatsapp-agent/ENTREGA.md).
