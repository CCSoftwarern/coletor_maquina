"""Microservico de ativos.

Consome as mensagens da fila RabbitMQ enviadas pelo coletor e faz upsert
no MongoDB Atlas: cria o ativo na primeira vez e atualiza o mesmo registro
nas proximas coletas.

A chave principal e o `agent_id`. Para ativos antigos que ainda nao tem
esse campo, o servico tenta reconhecer o equipamento por `machine_uuid`,
`mac`, `hostname` e, por ultimo, pelo `nome` do ativo.

Uso:
    python consumer.py [--config config.json]
"""

import argparse
import json
import logging
import os
import re
import signal
import socket
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pika
from pymongo import MongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError

try:
    import socks
    PYSOCKS_AVAILABLE = True
except ImportError:
    PYSOCKS_AVAILABLE = False

APP_NAME = "Servico de Ativos"
APP_VERSION = "1.0.0"

logger = logging.getLogger("ativos")


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------
def default_config_path():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / "config.json"
    return Path(__file__).resolve().parent / "config.json"


def load_config(path):
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(f"Arquivo de configuracao nao encontrado: {config_path}")
    with open(config_path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def _env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "sim")


def default_config():
    """Configuracao padrao usada quando nao ha config.json (ex.: Render)."""
    return {
        "mongodb": {
            "uri": "",
            "database": "ccsoftware",
            "collection": "ativos",
            "timeout_ms": 15000,
            "connect_timeout_ms": 15000,
            "socket_timeout_ms": 30000,
            "criar_indices": True,
        },
        "rabbitmq": {
            "host": "localhost",
            "port": 5672,
            "virtual_host": "/",
            "username": "",
            "password": "",
            "queue": "coletor_maquina",
            "prefetch": 1,
            "timeout": 15,
            "heartbeat": 60,
            "connection_attempts": 3,
            "retry_delay": 2,
            "use_system_proxy": False,
            "proxy": {"enabled": False, "host": "", "port": 8080,
                      "username": "", "password": ""},
            "proxy_timeout": 8,
        },
        "processamento": {
            "specs_field": "specs",
            "specs_formato": "preservar",
            "usar_id_sequencial": True,
            "max_tentativas": 5,
            "espera_retry_segundos": 2,
            "fila_erros": "coletor_maquina_erros",
            "declarar_fila_erros": True,
            "default_fields": {
                "nome": "AUTO",
                "tipo": "Computador",
                "filial": "MATRIZ",
                "status": "Ativo",
                "responsavel": "",
                "descricao": "",
                "cliente_id": 0,
                "cliente_nome": "",
            },
        },
        "health": {"host": "127.0.0.1", "port": 0},
        "log": {"nivel": "INFO", "arquivo": "", "tamanho_max_bytes": 5242880, "backups": 3},
    }


def apply_env_overrides(config):
    """Aplica variaveis de ambiente sobre a configuracao (Render/cloud)."""
    config = json.loads(json.dumps(config))
    mongo = config.setdefault("mongodb", {})
    rabbit = config.setdefault("rabbitmq", {})
    proc = config.setdefault("processamento", {})
    health = config.setdefault("health", {})
    log = config.setdefault("log", {})
    proxy = rabbit.setdefault("proxy", {})

    if "MONGODB_URI" in os.environ:
        mongo["uri"] = os.environ["MONGODB_URI"]
    if "MONGODB_DATABASE" in os.environ:
        mongo["database"] = os.environ["MONGODB_DATABASE"]
    if "MONGODB_COLLECTION" in os.environ:
        mongo["collection"] = os.environ["MONGODB_COLLECTION"]
    mongo["timeout_ms"] = _env_int("MONGODB_TIMEOUT_MS", mongo.get("timeout_ms", 15000))

    if "RABBITMQ_HOST" in os.environ:
        rabbit["host"] = os.environ["RABBITMQ_HOST"]
    rabbit["port"] = _env_int("RABBITMQ_PORT", rabbit.get("port", 5672))
    if "RABBITMQ_VHOST" in os.environ:
        rabbit["virtual_host"] = os.environ["RABBITMQ_VHOST"]
    if "RABBITMQ_USERNAME" in os.environ:
        rabbit["username"] = os.environ["RABBITMQ_USERNAME"]
    if "RABBITMQ_PASSWORD" in os.environ:
        rabbit["password"] = os.environ["RABBITMQ_PASSWORD"]
    if "RABBITMQ_QUEUE" in os.environ:
        rabbit["queue"] = os.environ["RABBITMQ_QUEUE"]
    if "RABBITMQ_USE_SYSTEM_PROXY" in os.environ:
        rabbit["use_system_proxy"] = _env_bool(
            "RABBITMQ_USE_SYSTEM_PROXY", rabbit.get("use_system_proxy", False)
        )
    if "RABBITMQ_PROXY_ENABLED" in os.environ:
        proxy["enabled"] = _env_bool(
            "RABBITMQ_PROXY_ENABLED", proxy.get("enabled", False)
        )
    if "RABBITMQ_PROXY_HOST" in os.environ:
        proxy["host"] = os.environ["RABBITMQ_PROXY_HOST"]
    proxy["port"] = _env_int("RABBITMQ_PROXY_PORT", proxy.get("port", 8080))

    if "FILA_ERROS" in os.environ:
        proc["fila_erros"] = os.environ["FILA_ERROS"]
    proc["max_tentativas"] = _env_int(
        "MAX_TENTATIVAS", proc.get("max_tentativas", 5)
    )

    # Worker: HEALTH_PORT=0 desativa o HTTP. Web service (inclusive free):
    # o Render injeta PORT; nesse caso o health sobe em 0.0.0.0:$PORT.
    if "HEALTH_PORT" in os.environ:
        health["port"] = _env_int("HEALTH_PORT", health.get("port", 0))
    elif "PORT" in os.environ:
        health["port"] = _env_int("PORT", health.get("port", 0))
    else:
        health["port"] = health.get("port", 0)
    if "HEALTH_HOST" in os.environ:
        health["host"] = os.environ["HEALTH_HOST"]
    elif "PORT" in os.environ and "HEALTH_PORT" not in os.environ:
        health["host"] = "0.0.0.0"

    if "LOG_LEVEL" in os.environ:
        log["nivel"] = os.environ["LOG_LEVEL"]
    if "LOG_FILE" in os.environ:
        log["arquivo"] = os.environ["LOG_FILE"]
    return config


def load_config_for_main(explicit_path=None):
    """Carrega config de arquivo, CONFIG_JSON ou variaveis de ambiente."""
    if explicit_path:
        return apply_env_overrides(load_config(explicit_path))

    env_json = os.environ.get("CONFIG_JSON")
    if env_json:
        return apply_env_overrides(json.loads(env_json))

    default_path = default_config_path()
    if default_path.exists():
        return apply_env_overrides(load_config(default_path))

    if any(key in os.environ for key in ("MONGODB_URI", "RABBITMQ_HOST", "RABBITMQ_USERNAME")):
        return apply_env_overrides(default_config())

    raise FileNotFoundError(
        f"Arquivo de configuracao nao encontrado: {default_path}. "
        "No Render, defina as variaveis MONGODB_URI, RABBITMQ_HOST, "
        "RABBITMQ_USERNAME e RABBITMQ_PASSWORD."
    )


def setup_logging(config):
    log_cfg = config.get("log", {}) or {}
    level = getattr(logging, str(log_cfg.get("nivel", "INFO")).upper(), logging.INFO)

    logger.setLevel(level)
    logger.handlers.clear()
    logger.propagate = False

    formato = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"
    )

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formato)
    logger.addHandler(console)

    arquivo = log_cfg.get("arquivo", "consumer.log")
    if arquivo:
        if not os.path.isabs(arquivo):
            base = (
                Path(sys.executable).parent
                if getattr(sys, "frozen", False)
                else Path(__file__).resolve().parent
            )
            arquivo = str(base / arquivo)
        try:
            Path(arquivo).parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                arquivo,
                maxBytes=int(log_cfg.get("tamanho_max_bytes", 5 * 1024 * 1024)),
                backupCount=int(log_cfg.get("backups", 3)),
                encoding="utf-8",
            )
            handler.setFormatter(formato)
            logger.addHandler(handler)
        except OSError as e:
            logger.warning("Nao foi possivel gravar log em %s: %s", arquivo, e)
    return logger


def iso_now():
    agora = datetime.now(timezone.utc)
    return agora.strftime("%Y-%m-%dT%H:%M:%S.") + f"{agora.microsecond // 1000:03d}Z"


def normalizar_texto(valor):
    if valor is None:
        return ""
    return str(valor).strip().upper()


def normalizar_mac(valor):
    return re.sub(r"[^0-9A-F]", "", normalizar_texto(valor))


def specs_para_dict(valor):
    """Aceita specs como objeto (dict) ou string JSON."""
    if isinstance(valor, dict):
        return valor
    if isinstance(valor, str) and valor.strip():
        try:
            convertido = json.loads(valor)
        except (TypeError, ValueError):
            return {}
        return convertido if isinstance(convertido, dict) else {}
    return {}


# ---------------------------------------------------------------------------
# Proxy HTTP (opcional) para a conexao AMQP
# ---------------------------------------------------------------------------
def _parse_proxy_server(value):
    import urllib.parse

    if not value:
        return None
    value = str(value).strip()
    if not value:
        return None
    if "=" in value:
        for part in value.split(";"):
            if part.lower().startswith("http="):
                value = part.split("=", 1)[1]
                break
    if "://" not in value:
        value = "http://" + value
    try:
        parsed = urllib.parse.urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", ""):
        return None
    if not parsed.hostname:
        return None
    try:
        return parsed.hostname, parsed.port or 8080
    except ValueError:
        return None


def get_system_proxy(target_host=None):
    """Proxy HTTP do sistema (Windows/Internet Options ou variaveis de ambiente)."""
    import urllib.request

    try:
        if target_host and urllib.request.proxy_bypass(target_host):
            logger.info("%s esta na lista de excecoes do proxy; conexao direta", target_host)
            return None
        proxies = urllib.request.getproxies()
        for scheme in ("https", "http"):
            parsed = _parse_proxy_server(proxies.get(scheme))
            if parsed:
                return parsed
    except Exception as e:
        logger.warning("Falha ao detectar proxy do sistema: %s", e)
    return None


def resolve_proxy(rb):
    proxy_cfg = rb.get("proxy") or {}
    if proxy_cfg.get("enabled") and proxy_cfg.get("host"):
        return {
            "host": proxy_cfg.get("host"),
            "port": int(proxy_cfg.get("port", 8080)),
            "username": proxy_cfg.get("username", ""),
            "password": proxy_cfg.get("password", ""),
        }
    if rb.get("use_system_proxy", False):
        proxy = get_system_proxy(rb.get("host"))
        if proxy:
            return {"host": proxy[0], "port": proxy[1], "username": "", "password": ""}
    return None


class _ProxyTunnel:
    """Relay TCP local que encaminha a conexao AMQP via proxy HTTP (CONNECT)."""

    def __init__(self, proxy_host, proxy_port, target_host, target_port,
                 username=None, password=None, connect_timeout=10):
        self.proxy_host = proxy_host
        self.proxy_port = int(proxy_port)
        self.target_host = target_host
        self.target_port = int(target_port)
        self.username = username
        self.password = password
        self.connect_timeout = connect_timeout
        self._stop = threading.Event()
        self._server = None
        self.local_port = None

    def start(self):
        self._probe()
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(8)
        self._server.settimeout(1)
        self.local_port = self._server.getsockname()[1]
        threading.Thread(target=self._accept_loop, daemon=True).start()
        logger.info(
            "Tunel de proxy aberto em 127.0.0.1:%s -> %s:%s via %s:%s",
            self.local_port, self.target_host, self.target_port,
            self.proxy_host, self.proxy_port,
        )
        return self.local_port

    def _probe(self):
        probe = socks.socksocket()
        try:
            probe.set_proxy(
                socks.HTTP, self.proxy_host, self.proxy_port,
                username=self.username or None,
                password=self.password or None,
            )
            probe.settimeout(self.connect_timeout)
            probe.connect((self.target_host, self.target_port))
        finally:
            try:
                probe.close()
            except OSError:
                pass

    def close(self):
        self._stop.set()
        try:
            if self._server is not None:
                self._server.close()
        except OSError:
            pass

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                client, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client):
        upstream = None
        try:
            upstream = socks.socksocket()
            upstream.set_proxy(
                socks.HTTP, self.proxy_host, self.proxy_port,
                username=self.username or None,
                password=self.password or None,
            )
            upstream.settimeout(self.connect_timeout)
            upstream.connect((self.target_host, self.target_port))
            upstream.settimeout(None)
            client.settimeout(None)
            threading.Thread(target=self._pipe, args=(client, upstream), daemon=True).start()
            self._pipe(upstream, client)
        except Exception as e:
            logger.warning("Tunel do proxy falhou: %s: %s", type(e).__name__, e)
            for sock in (client, upstream):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

    @staticmethod
    def _pipe(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for sock in (src, dst):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Servico
# ---------------------------------------------------------------------------
class AtivosService:
    def __init__(self, config):
        self.config = config
        self.rb = config.get("rabbitmq", {}) or {}
        self.mongo_cfg = config.get("mongodb", {}) or {}
        self.proc = config.get("processamento", {}) or {}

        self.queue = self.rb.get("queue", "coletor_maquina")
        self.fila_erros = self.proc.get("fila_erros", f"{self.queue}_erros")
        self.timeout = float(self.rb.get("timeout", 15))
        self.max_tentativas = int(self.proc.get("max_tentativas", 5))
        self.espera_retry = float(self.proc.get("espera_retry_segundos", 2))

        self.specs_field = self.proc.get("specs_field", "specs")
        self.specs_formato = str(self.proc.get("specs_formato", "preservar")).lower()
        self.usar_id = bool(self.proc.get("usar_id_sequencial", True))
        self.default_fields = dict(self.proc.get("default_fields", {}) or {})

        self.stop = threading.Event()
        self.connection = None
        self.tunnel = None
        self.mongo_client = None
        self.db = None
        self.collection = None
        self.mongo_conectado = False
        self.rabbit_conectado = False
        self.health_server = None
        self._counter_ready = False
        self._lock = threading.Lock()

        self.stats = {
            "recebidas": 0,
            "inseridas": 0,
            "atualizadas": 0,
            "erros": 0,
            "descartadas": 0,
            "ultimo_processamento": None,
            "iniciado_em": iso_now(),
        }

    # ------------------------- MongoDB -------------------------
    def connect_mongo(self):
        uri = self.mongo_cfg.get("uri")
        if not uri:
            raise ValueError("mongodb.uri nao configurada")

        database = self.mongo_cfg.get("database", "ccsoftware")
        collection = self.mongo_cfg.get("collection", "ativos")

        self.mongo_client = MongoClient(
            uri,
            serverSelectionTimeoutMS=int(self.mongo_cfg.get("timeout_ms", 30000)),
            connectTimeoutMS=int(self.mongo_cfg.get("connect_timeout_ms", 15000)),
            socketTimeoutMS=int(self.mongo_cfg.get("socket_timeout_ms", 30000)),
            appname=APP_NAME,
        )
        self.mongo_client.admin.command("ping")
        self.db = self.mongo_client[database]
        self.collection = self.db[collection]

        if self.mongo_cfg.get("criar_indices", True):
            self._ensure_indexes()

        self._ensure_counter()
        self.mongo_conectado = True
        logger.info("MongoDB conectado: %s.%s", database, collection)

    def _ensure_indexes(self):
        indices = [
            ([("agent_id", 1)], {"unique": True, "sparse": True, "name": "uniq_agent_id"}),
            ([("nome", 1)], {"name": "idx_nome"}),
            ([("fleet_hint", 1)], {"name": "idx_fleet_hint"}),
            ([("specs.machine_uuid", 1)], {"name": "idx_specs_machine_uuid"}),
            ([("specs.mac", 1)], {"name": "idx_specs_mac"}),
            ([("specs.hostname", 1)], {"name": "idx_specs_hostname"}),
        ]
        for campos, opcoes in indices:
            try:
                self.collection.create_index(campos, **opcoes)
            except Exception as e:
                logger.warning("Nao foi possivel criar indice %s: %s", opcoes.get("name"), e)

    def _ensure_counter(self):
        if self._counter_ready:
            return
        max_id = 0
        ultimo = self.collection.find_one(
            {"id": {"$type": "number"}},
            sort=[("id", -1)],
            projection={"id": 1},
        )
        if ultimo:
            try:
                max_id = int(ultimo.get("id") or 0)
            except (TypeError, ValueError):
                max_id = 0
        self.db["counters"].update_one(
            {"_id": self.collection.name},
            {"$max": {"seq": max_id}},
            upsert=True,
        )
        self._counter_ready = True

    def next_id(self):
        doc = self.db["counters"].find_one_and_update(
            {"_id": self.collection.name},
            {"$inc": {"seq": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return int(doc["seq"])

    # ------------------------- Reconhecimento do ativo -------------------------
    def _nome_do_ativo(self, msg):
        configurado = self.default_fields.get("nome", "AUTO")
        if normalizar_texto(configurado) not in ("", "AUTO"):
            return str(configurado).strip()

        for campo in ("patrimonio", "nome", "hostname", "agent_hostname"):
            valor = msg.get(campo)
            if valor is None:
                continue
            texto = str(valor).strip()
            if texto and texto.upper() not in ("-", "AUTO", "UNKNOWN", "NONE", "N/A"):
                return texto
        return "UNKNOWN"

    @staticmethod
    def _conflita(specs, msg):
        """Evita casar dois equipamentos diferentes apenas pelo mesmo nome."""
        for campo in ("machine_uuid", "mac"):
            antigo = specs.get(campo)
            novo = msg.get(campo)
            if campo == "mac":
                antigo = normalizar_mac(antigo)
                novo = normalizar_mac(novo)
            else:
                antigo = normalizar_texto(antigo)
                novo = normalizar_texto(novo)
            if antigo and novo and antigo != novo:
                return True
        return False

    def find_existing(self, msg):
        """Localiza o registro do ativo, inclusive os antigos sem agent_id."""
        agent_id = str(msg.get("agent_id") or "").strip()
        if agent_id:
            doc = self.collection.find_one({"agent_id": agent_id})
            if doc:
                return doc

        nome = self._nome_do_ativo(msg)
        hostname = normalizar_texto(msg.get("hostname") or msg.get("agent_hostname"))
        machine_uuid = normalizar_texto(msg.get("machine_uuid"))
        mac = normalizar_mac(msg.get("mac"))

        condicoes = []
        if machine_uuid:
            condicoes.append({"specs.machine_uuid": msg.get("machine_uuid")})
        if mac:
            condicoes.append({"specs.mac": msg.get("mac")})
        if hostname:
            condicoes.append({"specs.hostname": msg.get("hostname")})
        if nome:
            condicoes.append({"nome": nome})

        if not condicoes:
            return None

        candidatos = []
        for doc in self.collection.find({"$or": condicoes}):
            specs = specs_para_dict(doc.get(self.specs_field))
            if self._conflita(specs, msg):
                continue

            score = 0
            if normalizar_texto(doc.get("agent_id")) == normalizar_texto(agent_id):
                score += 100
            if machine_uuid and normalizar_texto(specs.get("machine_uuid")) == machine_uuid:
                score += 80
            if mac and normalizar_mac(specs.get("mac")) == mac:
                score += 60
            if hostname and normalizar_texto(specs.get("hostname")) == hostname:
                score += 40
            if nome and normalizar_texto(doc.get("nome")) == normalizar_texto(nome):
                score += 20

            if score:
                candidatos.append((score, int(doc.get("id") or 10**12), doc))

        if not candidatos:
            return None

        # Maior pontuacao; em empate, o registro mais antigo (menor id).
        candidatos.sort(key=lambda item: (-item[0], item[1]))
        return candidatos[0][2]

    # ------------------------- Gravacao -------------------------
    def _serializar_specs(self, msg, existente):
        if self.specs_formato == "objeto":
            return msg
        if self.specs_formato == "string":
            return json.dumps(msg, ensure_ascii=False, separators=(",", ":"))

        # preservar: mantem o formato que o registro ja usa; novos usam string
        if existente is not None:
            atual = existente.get(self.specs_field)
            if isinstance(atual, dict):
                return msg
            if isinstance(atual, str):
                return json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
        return json.dumps(msg, ensure_ascii=False, separators=(",", ":"))

    def _campos_dinamicos(self, msg, existente):
        doc = {
            "agent_id": str(msg["agent_id"]).strip(),
            self.specs_field: self._serializar_specs(msg, existente),
            "ultima_coleta": msg.get("collected_at"),
            "updated_at": iso_now(),
        }
        for campo in ("agent_version", "agent_id_origem", "agent_id_estrategia", "fleet_hint"):
            if msg.get(campo) not in (None, ""):
                doc[campo] = msg[campo]
        return doc

    def _campos_novo_ativo(self, msg, agora_ms):
        doc = {}
        for campo, valor in self.default_fields.items():
            if campo == "nome":
                continue
            doc[campo] = valor
        doc["nome"] = self._nome_do_ativo(msg)
        doc["created_at"] = agora_ms
        if self.usar_id:
            doc["id"] = self.next_id()
        return doc

    def upsert(self, msg):
        agora_ms = int(time.time() * 1000)
        existente = self.find_existing(msg)
        dinamicos = self._campos_dinamicos(msg, existente)

        if existente is not None:
            if self.usar_id and existente.get("id") in (None, ""):
                dinamicos["id"] = self.next_id()
            if existente.get("created_at") in (None, ""):
                dinamicos["created_at"] = agora_ms

            try:
                self.collection.update_one(
                    {"_id": existente["_id"]},
                    {"$set": dinamicos, "$inc": {"coletas": 1}},
                )
                salvo = self.collection.find_one({"_id": existente["_id"]})
                return salvo or dict(existente, **dinamicos), False
            except DuplicateKeyError:
                # Outra entrega criou o registro com agent_id nesse meio-tempo.
                atual = self.collection.find_one({"agent_id": dinamicos["agent_id"]})
                if atual is None:
                    raise
                self.collection.update_one(
                    {"_id": atual["_id"]},
                    {"$set": dinamicos, "$inc": {"coletas": 1}},
                )
                salvo = self.collection.find_one({"_id": atual["_id"]})
                return salvo or atual, False

        novo = self._campos_novo_ativo(msg, agora_ms)
        filtro = {"agent_id": dinamicos["agent_id"]}
        update = {
            "$set": dinamicos,
            "$setOnInsert": novo,
            "$inc": {"coletas": 1},
        }

        try:
            resultado = self.collection.update_one(filtro, update, upsert=True)
            inserido = resultado.upserted_id is not None
        except DuplicateKeyError:
            atual = self.collection.find_one(filtro)
            if atual is None:
                raise
            self.collection.update_one(
                {"_id": atual["_id"]},
                {"$set": dinamicos, "$inc": {"coletas": 1}},
            )
            salvo = self.collection.find_one({"_id": atual["_id"]})
            return salvo or atual, False

        if inserido:
            salvo = self.collection.find_one({"_id": resultado.upserted_id})
        else:
            salvo = self.collection.find_one(filtro)
        return salvo or dict(dinamicos, **novo), inserido

    # ------------------------- RabbitMQ -------------------------
    def _connect_rabbit(self, host, port):
        rb = self.rb
        params = pika.ConnectionParameters(
            host=host,
            port=int(port),
            virtual_host=rb.get("virtual_host", "/"),
            credentials=pika.PlainCredentials(
                rb.get("username", "guest"), rb.get("password", "guest")
            ),
            connection_attempts=int(rb.get("connection_attempts", 2)),
            retry_delay=float(rb.get("retry_delay", 1)),
            socket_timeout=self.timeout,
            blocked_connection_timeout=self.timeout,
            heartbeat=int(rb.get("heartbeat", 60)),
        )
        return pika.Connection(params, timeout=self.timeout)

    def _open_rabbit(self):
        rb = self.rb
        host = rb.get("host", "localhost")
        port = int(rb.get("port", 5672))
        logger.info(
            "Conectando ao RabbitMQ: %s:%s vhost=%r fila=%r usuario=%r",
            host, port, rb.get("virtual_host", "/"), self.queue,
            rb.get("username", ""),
        )
        proxy = resolve_proxy(rb)

        if proxy and PYSOCKS_AVAILABLE:
            tunnel = None
            try:
                tunnel = _ProxyTunnel(
                    proxy["host"], proxy["port"], host, port,
                    username=proxy.get("username"),
                    password=proxy.get("password"),
                    connect_timeout=float(rb.get("proxy_timeout", 8)),
                )
                local_port = tunnel.start()
                connection = self._connect_rabbit("127.0.0.1", local_port)
                logger.info(
                    "RabbitMQ conectado: %s:%s fila '%s' (via proxy %s:%s)",
                    host, port, self.queue, proxy["host"], proxy["port"],
                )
                return connection, tunnel
            except Exception as e:
                if tunnel is not None:
                    tunnel.close()
                logger.warning(
                    "Falha ao conectar pelo proxy %s:%s (%s: %s); tentando conexao direta",
                    proxy["host"], proxy["port"], type(e).__name__, e,
                )
        elif proxy:
            logger.warning("pysocks nao instalado; seguindo sem proxy")

        connection = self._connect_rabbit(host, port)
        logger.info("RabbitMQ conectado: %s:%s fila '%s'", host, port, self.queue)
        return connection, None

    def _publish(self, channel, payload_bytes, headers):
        channel.basic_publish(
            exchange="",
            routing_key=self.fila_erros,
            body=payload_bytes,
            properties=pika.BasicProperties(
                content_type="application/json",
                delivery_mode=2,
                app_id=APP_NAME,
                headers=headers,
            ),
            mandatory=False,
        )

    def _send_to_error_queue(self, channel, body, motivo, tentativa):
        logger.error("Enviando mensagem para fila de erros '%s': %s", self.fila_erros, motivo)
        headers = {
            "x-erro": str(motivo)[:500],
            "x-origem": self.queue,
            "x-tentativas": tentativa,
            "x-data": iso_now(),
        }
        self._publish(channel, body, headers)

    def handle_message(self, channel, method, properties, body):
        headers = dict(properties.headers or {})
        tentativa = int(headers.get("x-tentativas", 0))

        with self._lock:
            self.stats["recebidas"] += 1

        try:
            msg = json.loads(body.decode("utf-8"))
            if not isinstance(msg, dict):
                raise ValueError("a mensagem nao e um objeto JSON")
        except Exception as e:
            with self._lock:
                self.stats["erros"] += 1
                self.stats["descartadas"] += 1
            try:
                self._send_to_error_queue(channel, body, f"JSON invalido: {e}", tentativa + 1)
                channel.basic_ack(method.delivery_tag)
            except Exception as pub_err:
                logger.error("Falha ao publicar na fila de erros: %s", pub_err)
                channel.basic_nack(method.delivery_tag, requeue=True)
            return

        agent_id = msg.get("agent_id")
        if not agent_id or not isinstance(agent_id, str):
            with self._lock:
                self.stats["erros"] += 1
                self.stats["descartadas"] += 1
            try:
                self._send_to_error_queue(channel, body, "mensagem sem agent_id", tentativa + 1)
                channel.basic_ack(method.delivery_tag)
            except Exception as pub_err:
                logger.error("Falha ao publicar na fila de erros: %s", pub_err)
                channel.basic_nack(method.delivery_tag, requeue=True)
            return

        try:
            salvo, inserido = self.upsert(msg)
        except Exception as e:
            with self._lock:
                self.stats["erros"] += 1
            logger.error(
                "Falha ao gravar ativo %s (tentativa %s/%s): %s: %s",
                agent_id, tentativa + 1, self.max_tentativas, type(e).__name__, e,
            )
            try:
                if tentativa + 1 >= self.max_tentativas:
                    self._send_to_error_queue(
                        channel, body, f"{type(e).__name__}: {e}", tentativa + 1
                    )
                    channel.basic_ack(method.delivery_tag)
                else:
                    if self.espera_retry > 0:
                        time.sleep(self.espera_retry * (tentativa + 1))
                    headers["x-tentativas"] = tentativa + 1
                    self._publish(channel, body, headers)
                    channel.basic_ack(method.delivery_tag)
            except Exception as pub_err:
                logger.error("Falha ao republicar mensagem: %s", pub_err)
                channel.basic_nack(method.delivery_tag, requeue=True)
            return

        with self._lock:
            if inserido:
                self.stats["inseridas"] += 1
            else:
                self.stats["atualizadas"] += 1
            self.stats["ultimo_processamento"] = iso_now()

        logger.info(
            "Ativo %s %s (agent_id=%s, id=%s, coletas=%s)",
            (salvo or {}).get("nome") or msg.get("hostname") or "-",
            "criado" if inserido else "atualizado",
            agent_id,
            (salvo or {}).get("id"),
            (salvo or {}).get("coletas"),
        )
        channel.basic_ack(method.delivery_tag)

    def _consume_forever(self):
        self.connection, self.tunnel = self._open_rabbit()
        self.rabbit_conectado = True
        try:
            channel = self.connection.channel(timeout=self.timeout)
            channel.basic_qos(
                prefetch_count=int(self.rb.get("prefetch", 1)),
                timeout=self.timeout,
            )

            channel.queue_declare(queue=self.queue, durable=True, timeout=self.timeout)
            if self.fila_erros and self.proc.get("declarar_fila_erros", True):
                channel.queue_declare(queue=self.fila_erros, durable=True, timeout=self.timeout)

            channel.basic_consume(
                self.queue,
                self.handle_message,
                auto_ack=False,
                timeout=self.timeout,
            )
            logger.info(
                "Consumindo fila '%s' (prefetch=%s)",
                self.queue, self.rb.get("prefetch", 1),
            )

            while self.connection.is_open and not self.stop.is_set():
                time.sleep(0.5)

            try:
                self.connection.close(timeout=5)
            except Exception:
                pass
        finally:
            self.rabbit_conectado = False
            if self.tunnel is not None:
                self.tunnel.close()
                self.tunnel = None
            self.connection = None

    def run(self):
        backoff = 5
        while not self.stop.is_set():
            try:
                self.connect_mongo()
                self._consume_forever()
                backoff = 5
            except Exception as e:
                logger.error("Erro no consumo: %s: %r", type(e).__name__, e)
            finally:
                self.mongo_conectado = False
                if self.mongo_client is not None:
                    try:
                        self.mongo_client.close()
                    except Exception:
                        pass
                    self.mongo_client = None

            if self.stop.is_set():
                break
            logger.info("Reconectando em %ss...", backoff)
            self.stop.wait(backoff)
            backoff = min(backoff * 2, 60)
        logger.info("Servico encerrado")

    def request_stop(self, *_args):
        logger.info("Sinal de parada recebido; encerrando...")
        self.stop.set()

    # ------------------------- Health -------------------------
    def health_payload(self):
        with self._lock:
            stats = dict(self.stats)
        return {
            "status": "ok" if self.rabbit_conectado and self.mongo_conectado else "degradado",
            "servico": APP_NAME,
            "versao": APP_VERSION,
            "fila": self.queue,
            "rabbitmq_conectado": self.rabbit_conectado,
            "mongodb_conectado": self.mongo_conectado,
            "mongodb": f"{self.mongo_cfg.get('database')}/{self.mongo_cfg.get('collection')}",
            "estatisticas": stats,
            "timestamp": iso_now(),
        }

    def start_health(self):
        health_cfg = self.config.get("health", {}) or {}
        port = int(health_cfg.get("port", 0) or 0)
        if port <= 0:
            return
        host = health_cfg.get("host", "127.0.0.1")
        service = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.split("?")[0] not in ("/", "/health", "/stats"):
                    self.send_response(404)
                    self.end_headers()
                    return
                payload = json.dumps(service.health_payload(), ensure_ascii=False)
                body = payload.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        try:
            self.health_server = ThreadingHTTPServer((host, port), Handler)
            threading.Thread(target=self.health_server.serve_forever, daemon=True).start()
            logger.info("Health check em http://%s:%s/health", host, port)
        except OSError as e:
            logger.warning("Nao foi possivel iniciar health check na porta %s: %s", port, e)
            self.health_server = None

    def close(self):
        self.stop.set()
        if self.health_server is not None:
            try:
                self.health_server.shutdown()
                self.health_server.server_close()
            except Exception:
                pass


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="consumer",
        description="Consome a fila do coletor e faz upsert dos ativos no MongoDB Atlas.",
    )
    parser.add_argument("--config", default=None, help="caminho do config.json")
    parser.add_argument("--versao", action="store_true", help="mostra a versao")
    parser.add_argument(
        "--testar-mongo", action="store_true",
        help="testa somente a conexao com o MongoDB e sai",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.versao:
        print(f"{APP_NAME} v{APP_VERSION}")
        return 0

    try:
        config = load_config_for_main(args.config)
    except Exception as e:
        print(f"[ERRO] {e}")
        return 1

    setup_logging(config)
    logger.info("%s v%s iniciando", APP_NAME, APP_VERSION)

    service = AtivosService(config)

    if args.testar_mongo:
        try:
            service.connect_mongo()
            total = service.collection.count_documents({})
            print(
                f"[OK] MongoDB conectado: "
                f"{service.mongo_cfg.get('database')}.{service.mongo_cfg.get('collection')} "
                f"({total} documentos)"
            )
            return 0
        except Exception as e:
            print(f"[ERRO] MongoDB: {type(e).__name__}: {e}")
            return 1
        finally:
            if service.mongo_client is not None:
                service.mongo_client.close()

    signal.signal(signal.SIGINT, service.request_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, service.request_stop)

    service.start_health()
    try:
        service.run()
    except KeyboardInterrupt:
        service.request_stop()
    finally:
        service.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
