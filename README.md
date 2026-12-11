# Coletor de Informações da Máquina - Agente RabbitMQ

Agente em Python compilado para `.exe` que coleta informações da máquina e envia
para uma fila RabbitMQ **1x por dia**. Cada máquina recebe automaticamente um
identificador único (`agent_id`), e o proxy é detectado do sistema (cada filial
usa o seu, sem configuração fixa).

## Estrutura
```
coletor_maquina/
├── main.py                        # Agente (coleta + envio + agendamento)
├── instalador.py                  # Instalador/desinstalador
├── config.json                    # Configuração (RabbitMQ, proxy, agente)
├── requirements.txt               # Dependências Python
├── build.bat                      # Build do agente + instalador
├── dist/
│   ├── coletor_maquina.exe        # Agente
│   ├── Instalador_Coletor_Maquina.exe
│   └── config.json
└── servico_ativos/                # Microserviço RabbitMQ → MongoDB Atlas
    ├── consumer.py
    ├── config.json
    ├── config.example.json
    ├── requirements.txt
    ├── run.bat
    ├── build.bat
    └── README.md
```

## Informações Coletadas
- **OS**: sistema, versão, arquitetura, hostname
- **CPU**: núcleos físicos/lógicos, frequência, nome
- **RAM**: total, slots, frequência, tipo
- **Disco**: modelos e capacidade
- **Rede**: IP, MAC, hostname
- **Hardware (WMI)**: BIOS, placa-mãe, marca/modelo, número de série, GPU, monitor
- **Identificação**: `agent_id`, `machine_uuid`, `agent_version`
- **Timestamp**: data/hora da coleta

## Identificação única do agente
O `agent_id` é gerado/obtido automaticamente na primeira execução, conforme a
estratégia `agente.id_estrategia`:

| Estratégia | Como o `agent_id` é definido | Estabilidade |
|---|---|---|
| `auto` (padrão) | UUID SMBIOS → MachineGuid → UUID gerado/persistido | Mantém o mesmo ID após formatar o Windows; muda se trocar a placa-mãe |
| `windows` | MachineGuid do Windows → UUID gerado | Único por instalação; muda ao reinstalar o Windows |
| `gerado` | UUID v4 gerado e salvo em `agent_id.txt` | Único por instalação do agente; perde-se se a pasta de dados for apagada |
| `composto` | ID do `auto` + MAC no final (ex.: `UUID-6CFDB9B5339B`) | Único mesmo quando o fabricante repete o UUID no lote (whitebox/VM clonada) |

Valores inválidos do SMBIOS são descartados automaticamente: vazio, `Default
string`, `To be filled by O.E.M.`, `System Serial Number`, `N/A`, `NONE`, tudo
zeros/tudo `F`, `03000200-0400-0500-0006-000700080009` e qualquer texto que não
seja um UUID válido. Nesses casos o agente usa o próximo critério da estratégia.

Além do `agent_id`, cada mensagem leva:
- `agent_id_origem`: `smbios`, `windows` ou `gerado`;
- `agent_id_estrategia`: estratégia efetivamente usada;
- `fleet_hint`: hash de `machine_uuid + mac + hostname`, útil para o backend
  detectar/agrupar máquinas quando dois equipamentos compartilham o mesmo UUID.


## Envio 1x por dia
O agente mantém o registro do último envio em
`%PROGRAMDATA%\coletor_maquina\ultimo_envio.txt` e só envia novamente após o
intervalo configurado (`agente.intervalo_horas`, padrão 24h).

O instalador cria automaticamente:

- **Tarefa diária** no Agendador de Tarefas (horário de `agente.hora_envio`);
- **Atalho na pasta Inicializar** do usuário (executa no logon).

Assim, se o computador estiver desligado no horário agendado, o envio ocorre no
próximo logon — e nunca mais de uma vez dentro do intervalo.

## Como instalar
Execute `dist\Instalador_Coletor_Maquina.exe` e siga as instruções (não precisa
de administrador).

Instalação silenciosa (para GPO/script de implantação):
```cmd
Instalador_Coletor_Maquina.exe --silent --testar
```

Opções do instalador:
| Opção | Descrição |
|---|---|
| `--silent` | instala sem perguntas |
| `--testar` | envia os dados ao final da instalação |
| `--sobrescrever-config` | substitui o `config.json` existente (padrão: mantém) |
| `--diretorio PASTA` | pasta de instalação personalizada |
| `--atalho-desktop` | cria atalho na Área de Trabalho |
| `--sem-tarefa` / `--sem-atalho` / `--sem-registro` | não cria o item indicado |

Por padrão o agente é instalado em `%PROGRAMDATA%\coletor_maquina`.

O instalador registra a desinstalação em **Aplicativos e recursos**, cujo comando é:
```cmd
"%PROGRAMDATA%\coletor_maquina\coletor_maquina.exe" --desinstalar
```

## Configuração (`config.json`)
```json
{
  "specs_field": "specs",
  "default_fields": {
    "nome": "AUTO",
    "tipo": "Computador",
    "filial": "MATRIZ",
    "status": "Ativo",
    "responsavel": "",
    "descricao": "",
    "cliente_id": 0,
    "cliente_nome": ""
  },
  "rabbitmq": {
    "enabled": true,
    "host": "163.176.90.156",
    "port": 5672,
    "virtual_host": "/",
    "username": "USUARIO",
    "password": "SENHA",
    "queue": "coletor_maquina",
    "exchange": "",
    "routing_key": "coletor_maquina",
    "durable": true,
    "timeout": 10,
    "heartbeat": 30,
    "connection_attempts": 2,
    "retry_delay": 1,
    "message_format": "flat",
    "use_system_proxy": true,
    "proxy": {
      "enabled": false,
      "host": "",
      "port": 8080,
      "username": "",
      "password": ""
    },
    "proxy_timeout": 8
  },
  "agente": {
    "nome_tarefa": "ColetorMaquina",
    "hora_envio": "09:00",
    "intervalo_horas": 24,
    "id_estrategia": "auto"
  }
}
```

- `port`: use **5672** (AMQP). A porta **15672** é apenas a interface/API HTTP de
  gerenciamento e não recebe mensagens.
- `exchange` vazio (`""`) usa o exchange default e publica direto na fila de
  `routing_key`.
- `message_format`:
  - `"flat"` (padrão): dados coletados no nível raiz do JSON;
  - `"document"`: documento com `created_at`, campos de `default_fields` e os
    dados dentro de `specs`.
- `use_system_proxy`: detecta automaticamente o proxy HTTP do Windows
  (Internet Options/GPO) ou das variáveis `HTTP_PROXY`/`HTTPS_PROXY` — cada
  filial usa o proxy da sua rede. Se o proxy falhar, tenta conexão direta.
- `proxy`: força um proxy específico quando `enabled: true` (sobrescreve a
  detecção automática).
- `proxy_timeout`: tempo máximo (segundos) para abrir o túnel pelo proxy.
- `agente.hora_envio`: horário da tarefa diária (HH:MM).
- `agente.intervalo_horas`: intervalo mínimo entre envios (padrão 24h).
- `agente.id_estrategia`: `auto` (padrão), `windows`, `gerado` ou `composto`
  (veja a seção “Identificação única do agente”).

## Mensagem publicada
Exemplo (`message_format: "flat"`):
```json
{
  "so": "Windows 10 Build 10.0.19045",
  "hostname": "F2430-CAIXA",
  "ip": "192.168.1.78",
  "mac": "00:15:5D:6D:FB:A9",
  "processador": "Intel(R) Pentium(R) CPU G4560 @ 3.50GHz",
  "ram": "8 GB",
  "armazenamento": "Hitachi HDS5C1050CLA382 (465 GB Fixed hard disk media)",
  "machine_uuid": "03D502E0-045E-05F2-1006-D90700080009",
  "agent_id": "03D502E0-045E-05F2-1006-D90700080009",
  "agent_id_origem": "smbios",
  "agent_id_estrategia": "auto",
  "agent_version": "1.0.0",
  "fleet_hint": "27bd2b55bf88d89e",
  "collected_at": "2026-12-11T12:21:43.214224"
}
```

## Operação manual (suporte)
```cmd
coletor_maquina.exe                  :: coleta e envia agora
coletor_maquina.exe --agente         :: envia se já passou o intervalo (1x/dia)
coletor_maquina.exe --agente --forcar :: força o envio
coletor_maquina.exe --instalar-tarefa :: recria tarefa diária + inicialização
coletor_maquina.exe --remover-tarefa  :: remove o agendamento
coletor_maquina.exe --desinstalar     :: desinstala (tarefas, atalhos, registro, arquivos)
coletor_maquina.exe --versao          :: mostra a versão
```

O log fica em `%PROGRAMDATA%\coletor_maquina\agente.log` (rotacionado em 2 MB).

## Microserviço de ativos (RabbitMQ → MongoDB Atlas)
O `servico_ativos/` consome a fila `coletor_maquina` e mantém **um registro por
ativo** na coleção `ativos` do MongoDB Atlas:

- cria o ativo na primeira mensagem;
- atualiza o mesmo registro nas próximas (chave `agent_id`);
- reconhece ativos antigos sem `agent_id` por `machine_uuid`, `mac`, `hostname`
  e `nome`, preenchendo o identificador na primeira atualização;
- preserva os campos editados manualmente no dashboard (`filial`,
  `responsavel`, `cliente`, etc.);
- incrementa `coletas` e atualiza `updated_at` / `ultima_coleta`;
- envia falhas para a fila `coletor_maquina_erros`.

```cmd
cd servico_ativos
pip install -r requirements.txt
python consumer.py --config config.json
```

Detalhes de configuração, schema gravado, health check e execução como serviço
estão em `servico_ativos\README.md`.

## Build
```cmd
cd coletor_maquina
build.bat
```
Gera `dist\coletor_maquina.exe` e `dist\Instalador_Coletor_Maquina.exe`.

## Requisitos
- Python 3.8+ e PyInstaller
- Windows
- Acesso à porta 5672 do RabbitMQ (direto ou via proxy HTTP)

## Dependências
- `psutil` — informações do sistema
- `wmi` — informações detalhadas de hardware
- `pika` — cliente AMQP
- `pysocks` — túnel HTTP `CONNECT` para envio via proxy

## Observação
O `config.json` contém credenciais e está no `.gitignore`.
