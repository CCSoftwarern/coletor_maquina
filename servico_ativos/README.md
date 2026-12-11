# Serviço de Ativos (RabbitMQ → MongoDB Atlas)

Microserviço que consome as mensagens enviadas pelo `coletor_maquina` e faz
**upsert** na coleção `ativos` do MongoDB Atlas.

- Se o ativo ainda não existe, **cria**;
- Se já existe, **atualiza o mesmo registro**;
- Não grava uma mensagem por coleta: mantém um único registro por ativo e
  incrementa o contador `coletas`.

## Por que não duplica mais

A chave principal é o `agent_id` enviado pelo coletor. Para ativos antigos que
ainda não têm esse campo, o serviço tenta reconhecer o equipamento nesta ordem:

1. `agent_id`;
2. `machine_uuid` dentro de `specs`;
3. `mac` dentro de `specs`;
4. `hostname` dentro de `specs`;
5. `nome` do ativo.

Quando encontra um registro antigo, ele **preenche o `agent_id`** e passa a
usar essa chave nas próximas mensagens. Campos editados manualmente no
dashboard (`nome`, `tipo`, `filial`, `status`, `responsavel`, `descricao`,
`cliente_id`, `cliente_nome`) são preservados na atualização.

Se dois equipamentos diferentes tiverem o mesmo `nome`/hostname, o serviço
compara `machine_uuid` e `mac` para não juntar os dois. Se o `agent_id` for
realmente duplicado (whitebox/VM clonada), o registro é o mesmo: use
`"id_estrategia": "composto"` no coletor para evitar essa colisão.

## Estrutura

```
servico_ativos/
├── consumer.py            # Microserviço
├── config.json            # Configuração real (credenciais; não versionar)
├── config.example.json    # Modelo de configuração
├── requirements.txt       # pika, pymongo, pysocks
├── run.bat                # Executa localmente
├── build.bat              # Gera dist\servico_ativos.exe
└── README.md
```

## Como executar

```cmd
cd servico_ativos
pip install -r requirements.txt
python consumer.py --config config.json
```

Teste apenas a conexão com o Atlas:

```cmd
python consumer.py --config config.json --testar-mongo
```

Saída esperada:

```text
[OK] MongoDB conectado: ccsoftware.ativos (56 documentos)
```

Health check (se `health.port` estiver configurado):

```text
http://127.0.0.1:8081/health
```

## O que é gravado

O serviço mantém o formato já usado pela coleção `ativos`:

```json
{
  "_id": "ObjectId(...)",
  "created_at": 1797000981965,
  "nome": "F2430-CAIXA",
  "tipo": "Computador",
  "filial": "2430",
  "status": "Ativo",
  "responsavel": "Caixa",
  "descricao": "",
  "cliente_id": 1,
  "cliente_nome": "J R VIAGENS E TURISMO LTDA - 2430",
  "specs": "{...dados completos da máquina...}",
  "id": 21,
  "agent_id": "03D502E0-045E-05F2-1006-D90700080009",
  "agent_version": "1.0.0",
  "agent_id_origem": "smbios",
  "agent_id_estrategia": "auto",
  "fleet_hint": "27bd2b55bf88d89e",
  "ultima_coleta": "2026-12-11T13:29:45.589668",
  "updated_at": "2026-12-11T16:44:23.927Z",
  "coletas": 2
}
```

- `created_at`: epoch em milissegundos, igual aos registros existentes;
- `updated_at`: ISO UTC (ex.: `2026-12-11T16:44:23.927Z`);
- `id`: sequencial da coleção, usando a coleção `counters` (`_id: "ativos"`);
- `coletas`: quantidade de mensagens processadas para aquele ativo;
- `specs`: mantém o tipo do registro existente (`string` JSON ou objeto).
  Registros novos usam string por padrão.

## Configuração

`config.json`:

```json
{
  "mongodb": {
    "uri": "mongodb+srv://USUARIO:SENHA@cluster0.xxxxx.mongodb.net/?appName=Cluster0",
    "database": "ccsoftware",
    "collection": "ativos",
    "timeout_ms": 15000,
    "criar_indices": true
  },
  "rabbitmq": {
    "host": "163.176.90.156",
    "port": 5672,
    "virtual_host": "/",
    "username": "USUARIO",
    "password": "SENHA",
    "queue": "coletor_maquina",
    "prefetch": 1,
    "use_system_proxy": true,
    "proxy": { "enabled": false, "host": "", "port": 8080 },
    "proxy_timeout": 8
  },
  "processamento": {
    "specs_formato": "preservar",
    "usar_id_sequencial": true,
    "max_tentativas": 5,
    "fila_erros": "coletor_maquina_erros",
    "default_fields": {
      "nome": "AUTO",
      "tipo": "Computador",
      "filial": "MATRIZ",
      "status": "Ativo",
      "responsavel": "",
      "descricao": "",
      "cliente_id": 0,
      "cliente_nome": ""
    }
  },
  "health": { "host": "127.0.0.1", "port": 8081 },
  "log": { "nivel": "INFO", "arquivo": "consumer.log" }
}
```

- `specs_formato`:
  - `preservar` (recomendado): mantém string/objeto do registro existente;
  - `string`: grava sempre a string JSON;
  - `objeto`: grava sempre um objeto.
- `default_fields`: usados **somente ao criar** um ativo. Em atualizações, os
  campos manuais do dashboard são preservados.
- `use_system_proxy`: detecta o proxy do Windows (ou `HTTP_PROXY`/`HTTPS_PROXY`).
  Se o proxy falhar, tenta conexão direta.
- `fila_erros`: recebe mensagens inválidas ou que falharam após
  `max_tentativas`. O serviço declara essa fila automaticamente.

## Garantias de processamento

- Consumo com `basic_ack` manual: a mensagem só é confirmada depois que o
  MongoDB responde.
- Em falha de gravação, a mensagem é republicada com `x-tentativas`; após o
  limite, vai para `coletor_maquina_erros`.
- JSON inválido ou mensagem sem `agent_id` vai para a fila de erros e é
  confirmado, evitando loop infinito.
- Duas entregas simultâneas do mesmo ativo são protegidas pelo índice único
  `uniq_agent_id`.

## Build do executável

```cmd
cd servico_ativos
build.bat
```

Gera `servico_ativos\dist\servico_ativos.exe`. O `config.json` deve ficar ao
lado do executável.

## Execução no servidor

Opções comuns:

1. **Task Scheduler**: criar tarefa “Ao fazer logon” executando
   `servico_ativos.exe --config config.json`.
2. **NSSM/WinSW**: instalar como serviço do Windows (necessário administrador).
3. **Console**: manter `run.bat` aberto; o próprio serviço reconecta sozinho em
   caso de queda de rede/Mongo/Rabbit.

## Deploy no Render (Background Worker)

O microserviço não recebe HTTP: ele consome RabbitMQ. No Render, o tipo correto
é **Background Worker** (não Web Service). Há um Blueprint pronto em
`render.yaml` na raiz do repositório.

1. Faça commit/push do código (sem o `config.json` real — ele já está no
   `.gitignore`), incluindo `consumer.py` atualizado e `render.yaml`.
2. No Render: **New → Blueprint**, conecte o repositório e confirme o
   `render.yaml`. Ele cria um worker Python com:
   - Root Directory: `servico_ativos`
   - Build: `pip install -r requirements.txt`
   - Start: `python consumer.py`
   - Plano: menor plano de worker (`0.5c-512mb`) e **1 instância**.
3. Quando o Render pedir, informe os segredos:
   - `MONGODB_URI` — URI do Atlas (`ccsoftware.ativos`);
   - `RABBITMQ_USERNAME` e `RABBITMQ_PASSWORD`.
   
   As demais variáveis já vêm no Blueprint (`RABBITMQ_HOST=163.176.90.156`,
   porta `5672`, fila `coletor_maquina`, `HEALTH_PORT=0`, `LOG_FILE=` vazio para
   logar só no stdout do Render, `PYTHONUNBUFFERED=1`).
4. No **MongoDB Atlas → Network Access**, permita `0.0.0.0/0` (os IPs de saída do
   Render são dinâmicos). Sem isso o worker fica em timeout.
5. Se o RabbitMQ tiver firewall/whitelist, libere a porta `5672` para os IPs de
   saída do Render. Pare o consumer local antes do deploy para não rodar dois
   consumidores ao mesmo tempo.
6. Deploy e acompanhe **Logs**. O esperado é:

   ```text
   MongoDB conectado: ccsoftware.ativos
   RabbitMQ conectado: 163.176.90.156:5672 fila 'coletor_maquina'
   Consumindo fila 'coletor_maquina' (prefetch=1)
   Ativo F2430-CAIXA atualizado (...)
   ```

Sem Blueprint (manual): **New → Background Worker → Python**, Root Directory
`servico_ativos`, mesmos comandos de build/start e as mesmas variáveis de
ambiente acima.

> Background Workers no Render são pagos (não há plano free para worker) e a
> conexão AMQP atual é em texto puro (5672). Para produção sensível, prefira
> VPN/túnel ou um RabbitMQ com TLS (5671) acessível ao Render.

### E no plano free?

**Background Worker free não existe**: no Render, o plano Free vale apenas para
Web Service, Postgres, Key Value e Static Site. A alternativa gratuita é rodar
o mesmo código como **Web Service free** (há um Blueprint pronto em
`render.free.yaml` na raiz):

- Tipo: Web Service, plano **Free**, `healthCheckPath: /health`;
- Build/start e variáveis iguais às do worker — **não** defina
  `HEALTH_PORT=0`: o código detecta o `PORT` do Render e sobe o health em
  `0.0.0.0:$PORT` automaticamente;
- Limitações do free: o serviço **dorme após 15 min sem tráfego HTTP** e leva
  ~1 min para acordar na próxima requisição; limite de 750h free/mês;
  filesystem efêmero (sem problema: logs vão para stdout).
- Enquanto dorme, as mensagens **não se perdem**: ficam na fila durável do
  RabbitMQ e são processadas assim que o serviço acorda.
- Para processar com baixa latência sem custo: aponte um monitor externo
  gratuito (ex.: UptimeRobot/cron-job.org) para `https://<servico>.onrender.com/health`
  a cada 5–10 min. Isso acorda o serviço e mantém o consumo quase contínuo
  (consome ~720h/mês, dentro das 750h free se for o único serviço free).

> O free é “best effort” (pode reiniciar/suspender). Para produção, o worker
> pago (`0.5c-512mb`, US$ 7/mês) é o recomendado.

## Limpeza de duplicados antigos

O serviço não apaga registros existentes. Se a coleção já tiver duplicados de
execuções antigas, escolha o registro correto (normalmente o de menor `id` ou o
que tem `responsavel`/`cliente` preenchidos), deixe o serviço atualizá-lo e
remova os demais manualmente. O serviço passa a atualizar sempre esse registro
pelo `agent_id`.
