import json
import platform
import psutil
import socket
import uuid
import sys
import os
import threading
import argparse
import hashlib
import re
import subprocess
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path
from datetime import datetime
import time

APP_VERSION = "1.0.0"
APP_NAME = "Coletor de Maquina"
TASK_BASE_NAME = "ColetorMaquina"

try:
    import socks
    PYSOCKS_AVAILABLE = True
except ImportError:
    PYSOCKS_AVAILABLE = False

try:
    import wmi
    WMI_AVAILABLE = True
except ImportError:
    WMI_AVAILABLE = False


def get_config_path():
    """Retorna o caminho do config.json no mesmo diretório do executável."""
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).parent / "config.json"
    return Path(__file__).parent / "config.json"


def load_config():
    config_path = get_config_path()
    if not config_path.exists():
        print(f"[ERRO] Arquivo de configuração não encontrado: {config_path}")
        sys.exit(1)
    with open(config_path, 'r', encoding='utf-8-sig') as f:
        return json.load(f)


def safe_get(obj, attr, default="-"):
    """Obtém atributo de forma segura."""
    try:
        val = getattr(obj, attr, default)
        return str(val) if val else default
    except:
        return default


def _parse_proxy_server(value):
    """Converte formatos de proxy em (host, porta).

    Aceita '10.61.3.1:8080', 'http://10.61.3.1:8080' e
    'http=10.61.3.1:8080;https=10.61.3.2:8080'.
    """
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
        return None  # socks/https nao suportados nativamente aqui
    host = parsed.hostname
    if not host:
        return None
    try:
        port = parsed.port or 8080
    except ValueError:
        return None
    return host, port


def get_system_proxy(target_host=None):
    """Detecta automaticamente o proxy HTTP do sistema.

    Considera as variaveis de ambiente (HTTP_PROXY/HTTPS_PROXY) e as
    configuracoes do Windows (Internet Options / GPO), respeitando a
    lista de excecoes. Como cada filial tem seu proprio proxy, nada fica
    fixo no config.json.
    """
    try:
        if target_host and urllib.request.proxy_bypass(target_host):
            print(f"[INFO] {target_host} esta na lista de excecoes do proxy; conexao direta")
            return None

        proxies = urllib.request.getproxies()
        for scheme in ("https", "http"):
            parsed = _parse_proxy_server(proxies.get(scheme))
            if parsed:
                print(f"[INFO] Proxy do sistema detectado: {parsed[0]}:{parsed[1]}")
                return parsed

        # Aviso quando a rede usa PAC (auto-config), que nao e suportado
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            )
            try:
                auto_url, _ = winreg.QueryValueEx(key, "AutoConfigURL")
            finally:
                winreg.CloseKey(key)
            if auto_url:
                print("[AVISO] A rede usa proxy automatico (PAC). "
                      "Configure 'rabbitmq.proxy' manualmente se o envio falhar.")
        except Exception:
            pass
    except Exception as e:
        print(f"[AVISO] Falha ao detectar proxy do sistema: {type(e).__name__}: {e}")
    return None


def get_state_dir():
    """Diretorio gravavel para arquivos do agente (id, log, ultimo envio)."""
    candidates = []
    if os.environ.get("PROGRAMDATA"):
        candidates.append(Path(os.environ["PROGRAMDATA"]) / "coletor_maquina")
    if os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(os.environ["LOCALAPPDATA"]) / "coletor_maquina")
    candidates.append(Path(tempfile.gettempdir()) / "coletor_maquina")

    for directory in candidates:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            probe = directory / ".gravacao_teste"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return directory
        except Exception:
            continue
    return Path(tempfile.gettempdir()) / "coletor_maquina"


def _read_text(path):
    try:
        return path.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _write_text(path, text):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return True
    except Exception as e:
        print(f"[AVISO] Nao foi possivel gravar {path}: {e}")
        return False


_INVALID_MACHINE_IDS = {
    "03000200-0400-0500-0006-000700080009",
    "FFFFFFFF-FFFF-FFFF-FFFF-FFFFFFFFFFFF",
    "DEFAULTSTRING",
    "NOTSPECIFIED",
    "TOBEFILLEDBYO.E.M.",
    "SYSTEMSERIALNUMBER",
    "BASEBOARDSERIALNUMBER",
    "CHASSISSERIALNUMBER",
    "CHASSISASSETTAG",
    "NONE",
    "N/A",
    "NA",
    "UNKNOWN",
    "INVALID",
    "0123456789",
    "123456789",
    "1234567890",
}

_ID_ESTRATEGIAS = ("auto", "windows", "gerado", "composto")

_UUID_PATTERN = re.compile(
    r"^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$"
)


def _normalize_machine_id(value):
    """Valida/normaliza um identificador de hardware no formato UUID."""
    if not value:
        return None
    normalized = str(value).strip().strip("{}").replace(" ", "").upper()
    compact = normalized.replace("-", "")
    if not compact or compact == "0" * 32 or compact == "F" * 32:
        return None
    if normalized in _INVALID_MACHINE_IDS:
        return None
    if len(compact) == 32 and "-" not in normalized:
        normalized = (
            f"{compact[:8]}-{compact[8:12]}-{compact[12:16]}-"
            f"{compact[16:20]}-{compact[20:]}"
        )
    if not _UUID_PATTERN.match(normalized):
        return None
    return normalized


def _read_windows_machine_guid():
    """Le o MachineGuid do Windows (unico por instalacao do sistema)."""
    try:
        import winreg
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY, 0):
            try:
                key = winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE,
                    r"SOFTWARE\Microsoft\Cryptography",
                    0,
                    winreg.KEY_READ | view,
                )
            except OSError:
                continue
            try:
                value, _ = winreg.QueryValueEx(key, "MachineGuid")
            finally:
                winreg.CloseKey(key)
            if value:
                return str(value)
    except Exception:
        pass
    return None


def _mac_compact(machine_info):
    mac = str(machine_info.get("mac", "") or "").strip()
    if not mac or mac == "-":
        return ""
    return re.sub(r"[^0-9A-F]", "", mac.upper())


def _generated_agent_id():
    """UUID gerado uma unica vez e persistido no disco."""
    id_path = get_state_dir() / "agent_id.txt"
    existing = _read_text(id_path)
    if existing:
        return existing
    generated = str(uuid.uuid4())
    _write_text(id_path, generated + "\n")
    return generated


def _normalize_id_estrategia(value):
    estrategia = str(value or "auto").strip().lower()
    if estrategia not in _ID_ESTRATEGIAS:
        print(f"[AVISO] id_estrategia '{estrategia}' desconhecida; usando 'auto'")
        return "auto"
    return estrategia


def _resolve_base_id(machine_info, estrategia):
    machine_uuid = _normalize_machine_id(machine_info.get("machine_uuid"))
    machine_guid = _normalize_machine_id(_read_windows_machine_guid())

    if estrategia == "windows":
        if machine_guid:
            return machine_guid, "windows"
        return _generated_agent_id(), "gerado"

    if estrategia == "gerado":
        return _generated_agent_id(), "gerado"

    # auto / composto: prioriza o UUID do hardware
    if machine_uuid:
        return machine_uuid, "smbios"
    if machine_guid:
        return machine_guid, "windows"
    return _generated_agent_id(), "gerado"


def get_agent_id(machine_info, estrategia="auto"):
    """Retorna (id, origem) unico e estavel para identificar a maquina.

    Estrategias (agente.id_estrategia):
      - auto      : SMBIOS -> MachineGuid -> UUID gerado (padrao)
      - windows   : sempre MachineGuid (unico por instalacao do Windows)
      - gerado    : sempre UUID gerado e persistido localmente
      - composto  : estrategia auto + MAC no final do ID (evita duplicidade
                    quando o fabricante grava o mesmo UUID no lote)
    """
    estrategia = _normalize_id_estrategia(estrategia)
    base_id, origem = _resolve_base_id(machine_info, estrategia)

    if estrategia == "composto":
        mac = _mac_compact(machine_info)
        if mac:
            return f"{base_id}-{mac}", origem
        print("[AVISO] MAC indisponivel; identificador enviado sem composicao")

    return base_id, origem


def _build_fleet_hint(machine_info):
    """Hash estavel para o backend distinguir maquinas com UUID duplicado."""
    raw = "|".join(
        str(machine_info.get(field, "") or "").strip().upper()
        for field in ("machine_uuid", "mac", "hostname")
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def collect_machine_info():
    """Coleta informações completas da máquina via WMI e psutil."""
    info = {}
    
    # Inicializa WMI
    wmi_conn = None
    if WMI_AVAILABLE:
        try:
            wmi_conn = wmi.WMI()
        except:
            wmi_conn = None

    # ---------- Sistema Operacional ----------
    try:
        so_parts = [platform.system()]
        if platform.release():
            so_parts.append(platform.release())
        if platform.version():
            so_parts.append(f"Build {platform.version()}")
        info["so"] = " ".join(so_parts)
    except:
        info["so"] = "Windows"

    # ---------- Hostname ----------
    hostname = socket.gethostname()
    info["hostname"] = hostname

    # ---------- IP ----------
    try:
        info["ip"] = socket.gethostbyname(hostname)
    except:
        info["ip"] = "unknown"

    # ---------- MAC ----------
    try:
        mac = uuid.getnode()
        info["mac"] = ':'.join(('%012X' % mac)[i:i+2] for i in range(0, 12, 2))
    except:
        info["mac"] = "unknown"

    # ---------- Arquitetura ----------
    info["arquitetura"] = platform.machine()

    # ---------- Processador ----------
    info["processador"] = platform.processor()

    # ---------- WMI - Informações detalhadas ----------
    if wmi_conn:
        try:
            # BIOS
            bios_list = wmi_conn.Win32_BIOS()
            if bios_list:
                info["bios"] = safe_get(bios_list[0], "SMBIOSBIOSVersion")
            
            # Placa-mãe
            mb_list = wmi_conn.Win32_BaseBoard()
            if mb_list:
                info["placa_mae"] = safe_get(mb_list[0], "Product")
                info["fabricante_mb"] = safe_get(mb_list[0], "Manufacturer")
            
            # Sistema (marca, modelo, número de série)
            sys_list = wmi_conn.Win32_ComputerSystem()
            if sys_list:
                info["marca"] = safe_get(sys_list[0], "Manufacturer")
                info["modelo"] = safe_get(sys_list[0], "Model")
                info["num_serie"] = safe_get(sys_list[0], "SystemSKUNumber", safe_get(sys_list[0], "UUID"))

            # UUID do hardware (SMBIOS) - usado como identificador do agente
            try:
                product_list = wmi_conn.Win32_ComputerSystemProduct()
                if product_list:
                    info["machine_uuid"] = safe_get(product_list[0], "UUID")
            except Exception:
                pass
            
            # CPU detalhada
            cpu_list = wmi_conn.Win32_Processor()
            if cpu_list:
                cpu = cpu_list[0]
                info["processador"] = safe_get(cpu, "Name")
                info["nucleos"] = str(safe_get(cpu, "NumberOfCores"))
                info["threads"] = str(safe_get(cpu, "ThreadCount"))
                info["frequencia_max"] = f"{safe_get(cpu, 'MaxClockSpeed')} MHz"
            
            # GPU
            gpu_list = wmi_conn.Win32_VideoController()
            if gpu_list:
                gpu = gpu_list[0]
                info["gpu"] = safe_get(gpu, "Name")
                info["gpu_driver"] = safe_get(gpu, "DriverVersion")
                # VRAM em MB
                try:
                    vram = int(gpu.AdapterRAM or 0)
                    info["gpu_vram"] = f"{vram // (1024*1024)} MB"
                except:
                    info["gpu_vram"] = "-"
            
            # Memória RAM física (slots)
            ram_slots = 0
            ram_total_gb = 0
            ram_speed = "-"
            ram_type = "-"
            for mem in wmi_conn.Win32_PhysicalMemory():
                ram_slots += 1
                try:
                    ram_total_gb += int(mem.Capacity or 0) // (1024**3)
                except:
                    pass
                if ram_speed == "-":
                    ram_speed = f"{safe_get(mem, 'Speed')} MHz"
                if ram_type == "-":
                    ram_type = safe_get(mem, "MemoryType")
                    # MemoryType: 24=DDR3, 26=DDR4, 28=DDR5
                    if ram_type == "26":
                        ram_type = "DDR4"
                    elif ram_type == "24":
                        ram_type = "DDR3"
                    elif ram_type == "28":
                        ram_type = "DDR5"
            
            info["ram_slots"] = str(ram_slots)
            info["ram"] = f"{ram_total_gb} GB" if ram_total_gb > 0 else f"{round(psutil.virtual_memory().total / (1024**3))} GB"
            info["ram_freq"] = ram_speed
            info["ram_velocidade"] = ram_speed
            
            # Armazenamento
            disks = []
            for disk in wmi_conn.Win32_DiskDrive():
                size_gb = int(disk.Size or 0) // (1024**3)
                model = safe_get(disk, "Model")
                media = safe_get(disk, "MediaType")
                disks.append(f"{model} ({size_gb} GB {media})")
            info["armazenamento"] = "; ".join(disks) if disks else "-"
            
            # Monitor
            monitors = []
            for mon in wmi_conn.Win32_DesktopMonitor():
                name = safe_get(mon, "Name")
                if name and name != "Desktop Monitor":
                    monitors.append(name)
            info["monitor"] = "; ".join(monitors) if monitors else "-"
            
            info["potencia"] = "-"
            info["estabilizador"] = "-"
            
            # Data de instalação do SO
            os_list = wmi_conn.Win32_OperatingSystem()
            if os_list:
                install_date = safe_get(os_list[0], "InstallDate")
                if install_date and install_date != "-":
                    # Formato WMI: 20240115103000.000000-180
                    try:
                        info["data_so"] = install_date[:4] + "-" + install_date[4:6] + "-" + install_date[6:8]
                    except:
                        info["data_so"] = datetime.now().strftime("%Y-%m-%d")
                else:
                    info["data_so"] = datetime.now().strftime("%Y-%m-%d")
            else:
                info["data_so"] = datetime.now().strftime("%Y-%m-%d")
                
        except Exception as e:
            print(f"[AVISO] Erro ao coletar via WMI: {e}")

    # Fallbacks para campos que podem ter falhado
    if "ram" not in info:
        info["ram"] = f"{round(psutil.virtual_memory().total / (1024**3))} GB"
    if "nucleos" not in info:
        info["nucleos"] = str(psutil.cpu_count(logical=False))
    if "threads" not in info:
        info["threads"] = str(psutil.cpu_count(logical=True))
    if "frequencia_max" not in info:
        freq = psutil.cpu_freq()
        info["frequencia_max"] = f"{freq.max:.0f} MHz" if freq else "-"
    if "ram_slots" not in info:
        info["ram_slots"] = "-"
    if "ram_freq" not in info:
        info["ram_freq"] = "-"
    if "ram_velocidade" not in info:
        info["ram_velocidade"] = "-"
    if "gpu" not in info:
        info["gpu"] = "-"
    if "gpu_driver" not in info:
        info["gpu_driver"] = "-"
    if "gpu_vram" not in info:
        info["gpu_vram"] = "-"
    if "armazenamento" not in info:
        # Fallback usando psutil
        try:
            system_drive = os.environ.get('SystemDrive', 'C:') + '\\'
            disk = psutil.disk_usage(system_drive)
            info["armazenamento"] = f"Disco C: ({round(disk.total / (1024**3))} GB)"
        except:
            info["armazenamento"] = "-"
    if "monitor" not in info:
        info["monitor"] = "-"
    if "potencia" not in info:
        info["potencia"] = "-"
    if "estabilizador" not in info:
        info["estabilizador"] = "-"
    if "data_so" not in info:
        info["data_so"] = datetime.now().strftime("%Y-%m-%d")
    if "marca" not in info:
        info["marca"] = "-"
    if "modelo" not in info:
        info["modelo"] = "-"
    if "num_serie" not in info:
        info["num_serie"] = "-"
    if "machine_uuid" not in info:
        info["machine_uuid"] = "-"
    if "placa_mae" not in info:
        info["placa_mae"] = "-"
    if "fabricante_mb" not in info:
        info["fabricante_mb"] = "-"
    if "bios" not in info:
        info["bios"] = "-"

    # Timestamp da coleta
    info["collected_at"] = datetime.now().isoformat()

    return info


def _build_doc(machine_info, config):
    """Monta o documento completo (formato usado no message_format 'document')."""
    specs_field = config.get("specs_field", "specs")
    default_fields = dict(config.get("default_fields", {}))

    if default_fields.get("nome", "") == "AUTO":
        default_fields["nome"] = machine_info.get("hostname", "UNKNOWN")

    doc = {}
    doc["created_at"] = int(time.time() * 1000)
    doc.update(default_fields)
    doc[specs_field] = machine_info

    return doc


def _build_rabbit_payload(machine_info, config):
    """Monta o corpo da mensagem enviada para a fila.

    message_format:
      - "flat"     -> apenas os dados coletados da maquina (padrao)
      - "document" -> documento completo (created_at, campos padrao e specs)
    """
    fmt = config.get("rabbitmq", {}).get("message_format", "flat").lower()
    if fmt == "document":
        doc = _build_doc(machine_info, config)
        for key in ("agent_id", "agent_id_origem", "agent_id_estrategia",
                    "agent_version", "fleet_hint"):
            if key in machine_info:
                doc[key] = machine_info[key]
        return doc
    return dict(machine_info)


def _open_queue_channel(conn, queue, durable, timeout):
    """Abre um canal e garante que a fila exista.

    Tenta primeiro a declaracao passiva (fila ja existente); se a fila
    nao existir, cria com as opcoes configuradas. Se a declaracao falhar
    por parametros diferentes, usa a fila existente mesmo assim.
    """
    try:
        ch = conn.channel(timeout=timeout)
        ch.queue_declare(queue=queue, passive=True, timeout=timeout)
        return ch
    except Exception:
        pass

    try:
        ch = conn.channel(timeout=timeout)
        ch.queue_declare(queue=queue, durable=durable, timeout=timeout)
        return ch
    except Exception:
        ch = conn.channel(timeout=timeout)
        ch.queue_declare(queue=queue, passive=True, timeout=timeout)
        return ch


class _ProxyTunnel:
    """Relay TCP local que encaminha conexoes via proxy HTTP (CONNECT).

    O pika nao suporta proxy nativamente. Entao abrimos um listener em
    127.0.0.1 (porta aleatoria) e, a cada conexao recebida, abrimos um
    tunel CONNECT pelo proxy ate o servidor RabbitMQ, repassando os bytes
    nos dois sentidos.
    """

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

    def start(self):
        self._probe()
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(8)
        self._server.settimeout(1)
        self.local_port = self._server.getsockname()[1]
        threading.Thread(target=self._accept_loop, daemon=True).start()
        return self.local_port

    def _probe(self):
        """Valida o tunel CONNECT antes de subir o listener local."""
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
            print(f"[AVISO] Tunnel do proxy falhou: {type(e).__name__}: {e}")
            for s in (client, upstream):
                if s is not None:
                    try:
                        s.close()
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
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    s.close()
                except OSError:
                    pass


def _parse_proxy_settings(rb):
    """Le o proxy das configuracoes do RabbitMQ.

    Prioridade: bloco 'rabbitmq.proxy' com enabled=True; senao detecta o
    proxy do sistema automaticamente (cada filial tem o seu), quando
    'rabbitmq.use_system_proxy' for True (padrao).
    """
    proxy_cfg = rb.get("proxy") or {}
    if proxy_cfg.get("enabled") and proxy_cfg.get("host"):
        return {
            "host": proxy_cfg.get("host", ""),
            "port": proxy_cfg.get("port", 8080),
            "username": proxy_cfg.get("username", ""),
            "password": proxy_cfg.get("password", ""),
        }
    if rb.get("use_system_proxy", True):
        sys_proxy = get_system_proxy(rb.get("host"))
        if sys_proxy:
            return {"host": sys_proxy[0], "port": sys_proxy[1], "username": "", "password": ""}
    return None


def _rabbit_publish(pika, rb, connection_host, connection_port, body):
    """Abre conexao AMQP e publica a mensagem, aguardando o confirm (ack)."""
    timeout = float(rb.get("timeout", 10))
    queue = rb.get("queue", "coletor_maquina")

    params = pika.ConnectionParameters(
        host=connection_host,
        port=int(connection_port),
        virtual_host=rb.get("virtual_host", "/"),
        credentials=pika.PlainCredentials(
            rb.get("username", "guest"), rb.get("password", "guest")
        ),
        connection_attempts=int(rb.get("connection_attempts", 2)),
        retry_delay=float(rb.get("retry_delay", 1)),
        socket_timeout=timeout,
        blocked_connection_timeout=timeout,
        heartbeat=int(rb.get("heartbeat", 30)),
    )

    conn = pika.Connection(params, timeout=timeout)
    try:
        ch = _open_queue_channel(conn, queue, bool(rb.get("durable", True)), timeout)

        # Publisher confirms: confirma que o broker recebeu a mensagem
        confirmed = threading.Event()
        nacked = threading.Event()

        def _on_confirm(frame):
            if isinstance(frame.method, pika.spec.Basic.Ack):
                confirmed.set()
            else:
                nacked.set()

        ch.confirm_delivery(_on_confirm, timeout=timeout)

        ch.basic_publish(
            exchange=rb.get("exchange", ""),
            routing_key=rb.get("routing_key", "") or queue,
            body=body,
            properties=pika.BasicProperties(
                content_type="application/json",
                content_encoding="utf-8",
                delivery_mode=2,  # persistente
                app_id="coletor_maquina",
                message_id=str(uuid.uuid4()),
                timestamp=int(time.time()),
            ),
            mandatory=True,
        )

        if nacked.is_set():
            raise RuntimeError("broker recusou (nack) a mensagem")

        if not confirmed.wait(timeout):
            raise TimeoutError("mensagem sem confirmacao (ack) do broker a tempo")

        return len(body)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def send_to_rabbitmq(config, machine_info):
    """Publica os dados da maquina em uma fila RabbitMQ via AMQP.

    Suporta conexao direta e via proxy HTTP (CONNECT), configurado em
    'rabbitmq.proxy' ou usando o proxy do sistema.

    Retorna True em caso de sucesso, False em caso de falha e None se o
    envio estiver desabilitado no config.json.
    """
    rb = config.get("rabbitmq", {}) or {}
    if not rb.get("enabled", False):
        print("[INFO] RabbitMQ desabilitado na configuracao (rabbitmq.enabled=false)")
        return None

    try:
        import pika
    except ImportError:
        print("[ERRO] Biblioteca pika nao instalada. Execute: pip install pika")
        return False

    if not hasattr(pika, "Connection"):
        print("[ERRO] Versao do pika muito antiga. Atualize: pip install -U 'pika>=1.5.1'")
        return False

    host = rb.get("host", "localhost")
    port = int(rb.get("port", 5672))
    queue = rb.get("queue", "coletor_maquina")

    payload = _build_rabbit_payload(machine_info, config)
    body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")

    proxy = _parse_proxy_settings(rb)
    if proxy and not proxy.get("host"):
        proxy = None

    tunnel = None
    try:
        # 1) Com proxy configurado, tenta primeiro por ele (redes internas)
        if proxy:
            if not PYSOCKS_AVAILABLE:
                print("[AVISO] pysocks nao instalado; nao e possivel usar o proxy com RabbitMQ")
            else:
                print(f"[INFO] Conectando ao RabbitMQ via proxy "
                      f"{proxy['host']}:{proxy['port']} -> {host}:{port} (fila '{queue}')")
                tunnel = _ProxyTunnel(
                    proxy["host"], proxy["port"], host, port,
                    username=proxy.get("username"),
                    password=proxy.get("password"),
                    connect_timeout=float(rb.get("proxy_timeout", 8)),
                )
                try:
                    local_port = tunnel.start()
                    size = _rabbit_publish(pika, rb, "127.0.0.1", local_port, body)
                    print(f"[SUCESSO] Dados publicados na fila '{queue}' "
                          f"via proxy ({size} bytes)")
                    return True
                except Exception as e:
                    print(f"[AVISO] Envio via proxy falhou: {type(e).__name__}: {e}")
                finally:
                    tunnel.close()
                    tunnel = None

        # 2) Conexao direta
        print(f"[INFO] Conectando ao RabbitMQ: {host}:{port} (fila '{queue}')")
        size = _rabbit_publish(pika, rb, host, port, body)
        print(f"[SUCESSO] Dados publicados na fila '{queue}' ({size} bytes)")
        return True
    except Exception as e:
        print(f"[ERRO] Falha ao enviar para o RabbitMQ: {type(e).__name__}: {e}")
        return False
    finally:
        if tunnel is not None:
            tunnel.close()


class _Tee:
    """Redireciona a saida para o console e para o arquivo de log."""

    def __init__(self, *streams):
        self._streams = [s for s in streams if s is not None]

    def write(self, data):
        for stream in self._streams:
            try:
                stream.write(data)
                stream.flush()
            except Exception:
                pass

    def flush(self):
        for stream in self._streams:
            try:
                stream.flush()
            except Exception:
                pass

    def isatty(self):
        return False


def setup_logging():
    """Grava a saida do agente em arquivo (util quando roda sem console)."""
    try:
        log_path = get_state_dir() / "agente.log"
        if log_path.exists() and log_path.stat().st_size > 2 * 1024 * 1024:
            old = log_path.with_name("agente.old.log")
            try:
                if old.exists():
                    old.unlink()
            except OSError:
                pass
            try:
                log_path.replace(old)
            except OSError:
                pass
        log_file = open(log_path, "a", encoding="utf-8")
        log_file.write(f"\n===== {datetime.now().isoformat(timespec='seconds')} "
                       f"(v{APP_VERSION}) =====\n")
        sys.stdout = _Tee(sys.stdout, log_file)
        sys.stderr = _Tee(sys.stderr, log_file)
    except Exception as e:
        print(f"[AVISO] Nao foi possivel habilitar log em arquivo: {e}")


def _prepare_machine_info(config):
    """Coleta os dados e inclui a identificacao unica do agente."""
    info = collect_machine_info()
    agente = config.get("agente", {}) or {}
    estrategia = _normalize_id_estrategia(agente.get("id_estrategia", "auto"))
    agent_id, origem = get_agent_id(info, estrategia)

    info["agent_id"] = agent_id
    info["agent_id_origem"] = origem
    info["agent_id_estrategia"] = estrategia
    info["agent_version"] = APP_VERSION
    info["agent_hostname"] = info.get("hostname", "-")
    info["fleet_hint"] = _build_fleet_hint(info)
    return info


def _last_send_path():
    return get_state_dir() / "ultimo_envio.txt"


def _read_last_send():
    raw = _read_text(_last_send_path())
    try:
        return datetime.fromisoformat(raw)
    except Exception:
        return None


def _mark_last_send():
    _write_text(_last_send_path(), datetime.now().isoformat(timespec="seconds"))


def _task_names(config):
    agente = config.get("agente", {}) or {}
    base = agente.get("nome_tarefa") or TASK_BASE_NAME
    return (f"{base}_Diario",)


def _agent_launch():
    """Retorna (executavel, argumentos) para iniciar o agente."""
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).resolve()), "--agente"
    return sys.executable, f'"{Path(__file__).resolve()}" --agente'


def _ps_quote(text):
    return "'" + str(text).replace("'", "''") + "'"


def create_shortcut(lnk_path, target, arguments="", working_dir=""):
    """Cria um atalho .lnk via WScript.Shell (nao exige admin)."""
    lnk_path = Path(lnk_path)
    try:
        lnk_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut({_ps_quote(lnk_path)}); "
        f"$s.TargetPath = {_ps_quote(target)}; "
        f"$s.Arguments = {_ps_quote(arguments)}; "
        f"$s.WorkingDirectory = {_ps_quote(working_dir or str(Path(target).parent))}; "
        f"$s.Description = {_ps_quote(APP_NAME)}; "
        "$s.Save()"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive",
         "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        detalhe = (result.stderr or result.stdout or "").strip()
        print(f"[AVISO] Falha ao criar atalho {lnk_path}: {detalhe}")
        return False
    return True


def install_scheduled_tasks(config, hora=None):
    """Agenda o envio diario e a verificacao a cada logon.

    - Tarefa diaria no Agendador de Tarefas (funciona sem admin);
    - Atalho na pasta Inicializar do usuario (roda no logon, sem admin).
    O controle de intervalo garante no maximo 1 envio por dia.
    """
    agente = config.get("agente", {}) or {}
    hora = hora or agente.get("hora_envio", "09:00")
    (diaria,) = _task_names(config)
    target, arguments = _agent_launch()

    print(f"[INFO] Criando tarefa diaria '{diaria}' as {hora}...")
    resultado = subprocess.run(
        ["schtasks", "/Create", "/TN", diaria, "/TR", f'"{target}" {arguments}',
         "/SC", "DAILY", "/ST", hora, "/F"],
        capture_output=True, text=True,
    )
    if resultado.returncode != 0:
        detalhe = (resultado.stderr or resultado.stdout or "").strip()
        print(f"[ERRO] Falha ao criar a tarefa diaria: {detalhe}")
        return False

    lnk = _shortcut_paths()["startup"]
    print(f"[INFO] Criando atalho de inicializacao: {lnk}")
    if not create_shortcut(lnk, target, arguments, str(Path(target).parent)):
        return False

    print(f"[SUCESSO] Agente agendado: diariamente as {hora} e na inicializacao do Windows")
    return True


def remove_scheduled_tasks(config):
    """Remove a tarefa diaria e o atalho de inicializacao."""
    for nome in _task_names(config):
        print(f"[INFO] Removendo tarefa '{nome}'...")
        subprocess.run(
            ["schtasks", "/Delete", "/TN", nome, "/F"],
            capture_output=True, text=True,
        )

    lnk = _shortcut_paths()["startup"]
    try:
        if lnk.exists():
            lnk.unlink()
            print(f"[INFO] Atalho de inicializacao removido: {lnk}")
    except OSError as e:
        print(f"[AVISO] Nao foi possivel remover {lnk}: {e}")
    return True


def _shortcut_paths():
    appdata = os.environ.get("APPDATA", "")
    programs = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    startup = programs / "Startup"
    desktop = Path(os.environ.get("USERPROFILE", "")) / "Desktop"
    return {
        "start": programs / f"{APP_NAME}.lnk",
        "startup": startup / f"{APP_NAME}.lnk",
        "desktop": desktop / f"{APP_NAME}.lnk",
    }


def _uninstall_registry_key():
    return r"Software\Microsoft\Windows\CurrentVersion\Uninstall\ColetorMaquina"


def uninstall_agent(config):
    """Remove tarefas, atalhos, registro e os arquivos do agente."""
    print("[INFO] Desinstalando o agente...")
    remove_scheduled_tasks(config)

    for label, path in _shortcut_paths().items():
        try:
            if path.exists():
                path.unlink()
                print(f"[INFO] Atalho removido ({label}): {path}")
        except OSError as e:
            print(f"[AVISO] Nao foi possivel remover o atalho {path}: {e}")

    try:
        import winreg
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, _uninstall_registry_key())
        print("[INFO] Registro de desinstalacao removido")
    except FileNotFoundError:
        pass
    except OSError as e:
        print(f"[AVISO] Nao foi possivel remover o registro: {e}")

    if getattr(sys, "frozen", False):
        install_dir = Path(sys.executable).resolve().parent
    else:
        install_dir = Path(__file__).resolve().parent

    print(f"[INFO] Removendo arquivos de {install_dir} ...")
    if install_dir.name.lower() == "coletor_maquina":
        subprocess.Popen(
            f'cmd /c ping -n 3 127.0.0.1 >nul & rmdir /s /q "{install_dir}"',
            shell=True,
        )
        print("[SUCESSO] Desinstalacao concluida. Os arquivos serao removidos em instantes.")
    else:
        print("[AVISO] Diretorio nao reconhecido como instalacao; remova manualmente se necessario.")
    return True


def _should_send(config):
    """Controla o envio 1x por dia (intervalo configurado)."""
    agente = config.get("agente", {}) or {}
    intervalo_horas = float(agente.get("intervalo_horas", 24))
    last = _read_last_send()
    if last is None:
        return True
    elapsed = (datetime.now() - last).total_seconds() / 3600.0
    if elapsed >= intervalo_horas:
        return True
    print(f"[INFO] Ultimo envio: {last.isoformat(timespec='seconds')} "
          f"({elapsed:.1f}h atras). Intervalo configurado: {intervalo_horas:.0f}h.")
    return False


def send_once(config, force=False):
    """Executa a coleta e o envio (respeitando o intervalo do agente)."""
    if not force and not _should_send(config):
        print("[INFO] Envio diario ja realizado; nada a fazer.")
        return True

    print("[INFO] Coletando informações da máquina...")
    machine_info = _prepare_machine_info(config)

    print(f"[INFO] Identificação do agente: {machine_info['agent_id']} "
          f"(origem: {machine_info['agent_id_origem']}, "
          f"estratégia: {machine_info['agent_id_estrategia']})")
    print(json.dumps(machine_info, indent=2, ensure_ascii=False))

    result = send_to_rabbitmq(config, machine_info)
    if result is None:
        return True  # envio desabilitado na configuracao
    if result:
        _mark_last_send()
    return bool(result)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="coletor_maquina",
        description="Agente de coleta de dados da maquina e envio para o RabbitMQ.",
    )
    parser.add_argument("--agente", action="store_true",
                        help="envia somente se passou o intervalo configurado (1x/dia)")
    parser.add_argument("--forcar", action="store_true",
                        help="com --agente, envia mesmo dentro do intervalo")
    parser.add_argument("--instalar-tarefa", action="store_true",
                        help="cria as tarefas do Windows (diaria + logon)")
    parser.add_argument("--remover-tarefa", action="store_true",
                        help="remove as tarefas do Windows")
    parser.add_argument("--desinstalar", action="store_true",
                        help="remove tarefas, atalhos, registro e arquivos")
    parser.add_argument("--hora", default=None,
                        help="horario do envio diario no formato HH:MM (padrao: 09:00)")
    parser.add_argument("--versao", action="store_true", help="mostra a versao")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)

    if args.versao:
        print(f"{APP_NAME} v{APP_VERSION}")
        return 0

    setup_logging()

    print("=" * 50)
    print(f"{APP_NAME} v{APP_VERSION}")
    print("=" * 50)

    try:
        config = load_config()
    except SystemExit as e:
        return int(e.code or 1)

    print(f"[INFO] Configuração carregada: {get_config_path()}")

    if args.instalar_tarefa:
        return 0 if install_scheduled_tasks(config, args.hora) else 1
    if args.remover_tarefa:
        return 0 if remove_scheduled_tasks(config) else 1
    if args.desinstalar:
        return 0 if uninstall_agent(config) else 1

    if args.agente:
        ok = send_once(config, force=args.forcar)
    else:
        ok = send_once(config, force=True)

    if ok:
        print("\n[SUCESSO] Coleta e envio concluídos com sucesso!")
        return 0

    print("\n[FALHA] Erro ao enviar dados para o RabbitMQ.")
    return 1


if __name__ == "__main__":
    sys.exit(main())