"""Instalador do Coletor de Maquina (agente RabbitMQ).

Instala o agente em uma pasta gravavel, agenda o envio diario, cria
atalhos e registra a desinstalacao em "Aplicativos e recursos".

Nao requer privilegios de administrador.
"""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

APP_NAME = "Coletor de Maquina"
APP_VERSION = "1.0.0"
INSTALL_FOLDER = "coletor_maquina"
AGENT_EXE = "coletor_maquina.exe"
CONFIG_NAME = "config.json"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\ColetorMaquina"


def payload_dir():
    """Pasta onde estao os arquivos embutidos no instalador."""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent


def find_agent_payload():
    base = payload_dir()
    for candidate in (base / "dist" / AGENT_EXE, base / AGENT_EXE):
        if candidate.exists():
            return candidate
    raise FileNotFoundError(
        f"Executavel do agente nao encontrado ({AGENT_EXE}). "
        "Compile o agente antes de gerar o instalador."
    )


def is_writable(directory):
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".gravacao_teste"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except Exception:
        return False


def choose_install_dir(custom=None):
    if custom:
        directory = Path(custom).expanduser()
        if not is_writable(directory):
            raise RuntimeError(f"Sem permissao de escrita em {directory}")
        return directory

    candidates = []
    if os.environ.get("PROGRAMDATA"):
        candidates.append(Path(os.environ["PROGRAMDATA"]) / INSTALL_FOLDER)
    if os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(os.environ["LOCALAPPDATA"]) / INSTALL_FOLDER)

    for directory in candidates:
        if is_writable(directory):
            return directory
    raise RuntimeError("Nenhum diretorio gravavel encontrado para instalar o agente")


def find_config_payload():
    """Prefere um config.json ao lado do instalador (facilita ajustes)."""
    if getattr(sys, "frozen", False):
        externo = Path(sys.executable).resolve().parent / CONFIG_NAME
        if externo.exists():
            return externo
    else:
        externo = Path(__file__).resolve().parent / CONFIG_NAME
        if externo.exists():
            return externo
    return payload_dir() / CONFIG_NAME


def copy_payload(install_dir, overwrite_config=False):
    agent_src = find_agent_payload()
    agent_dst = install_dir / AGENT_EXE
    try:
        shutil.copy2(agent_src, agent_dst)
    except PermissionError:
        raise RuntimeError(
            "Nao foi possivel copiar o executavel. Feche o coletor_maquina.exe "
            "(ou reinicie o computador) e tente novamente."
        )

    config_src = find_config_payload()
    config_dst = install_dir / CONFIG_NAME
    if overwrite_config or not config_dst.exists():
        if config_src.exists():
            shutil.copy2(config_src, config_dst)
            return True
    return False


def run_agent(agent, *args):
    return subprocess.run(
        [str(agent), *args],
        capture_output=True,
        text=True,
    )


def install_tasks(agent):
    print("[1/4] Agendando envio diario e inicializacao...")
    result = run_agent(agent, "--instalar-tarefa")
    saida = (result.stdout or "") + (result.stderr or "")
    for line in saida.splitlines():
        if line.strip():
            print("      " + line.strip())
    if result.returncode != 0:
        raise RuntimeError("Falha ao agendar as tarefas do Windows.")
    return True


def ps_quote(text):
    return "'" + str(text).replace("'", "''") + "'"


def create_shortcut(lnk_path, target, arguments="", working_dir=""):
    lnk_path = Path(lnk_path)
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut({ps_quote(lnk_path)}); "
        f"$s.TargetPath = {ps_quote(target)}; "
        f"$s.Arguments = {ps_quote(arguments)}; "
        f"$s.WorkingDirectory = {ps_quote(working_dir or str(Path(target).parent))}; "
        f"$s.Description = {ps_quote(APP_NAME)}; "
        "$s.Save()"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive",
         "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def install_shortcuts(agent, desktop=False):
    print("[2/4] Criando atalhos...")
    programa = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    criados = []
    if create_shortcut(programa / f"{APP_NAME}.lnk", agent, "", str(agent.parent)):
        criados.append("Menu Iniciar")
    if desktop:
        area = Path(os.environ.get("USERPROFILE", "")) / "Desktop"
        if create_shortcut(area / f"{APP_NAME}.lnk", agent, "", str(agent.parent)):
            criados.append("Area de Trabalho")
    print("      Atalhos: " + (", ".join(criados) if criados else "nenhum"))


def register_uninstall(install_dir, agent):
    print("[3/4] Registrando desinstalacao em Aplicativos e recursos...")
    import winreg

    size_kb = 0
    for item in install_dir.rglob("*"):
        try:
            if item.is_file():
                size_kb += max(1, item.stat().st_size // 1024)
        except OSError:
            pass

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, f"{APP_NAME} (Agente)")
        winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, APP_VERSION)
        winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, "CC Software")
        winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, str(install_dir))
        winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ, str(agent))
        winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ,
                          f'"{agent}" --desinstalar')
        winreg.SetValueEx(key, "QuietUninstallString", 0, winreg.REG_SZ,
                          f'"{agent}" --desinstalar')
        winreg.SetValueEx(key, "EstimatedSize", 0, winreg.REG_DWORD, size_kb)
        winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)


def test_send(agent):
    print("[4/4] Enviando dados de teste...")
    result = run_agent(agent)
    saida = (result.stdout or "") + (result.stderr or "")
    linhas = [l.strip() for l in saida.splitlines() if l.strip()]
    for line in linhas[-6:]:
        print("      " + line)
    if result.returncode != 0:
        print("[AVISO] O teste de envio falhou. Verifique o log em "
              f"{Path(os.environ.get('PROGRAMDATA', '')) / INSTALL_FOLDER / 'agente.log'}")
        return False
    return True


def install(args):
    print("=" * 58)
    print(f"  Instalador - {APP_NAME} v{APP_VERSION}")
    print("=" * 58)

    agent_src = find_agent_payload()
    install_dir = choose_install_dir(args.diretorio)
    print(f"Pasta de instalacao: {install_dir}")

    if not args.silent:
        resposta = input("Pressione ENTER para instalar (ou digite N para cancelar): ").strip().lower()
        if resposta == "n":
            print("Instalacao cancelada.")
            return 1

    if not args.sem_tarefa:
        # valida o agente antes de copiar (evita instalar arquivo corrompido)
        versao = run_agent(agent_src, "--versao")
        if versao.returncode != 0:
            raise RuntimeError("O executavel do agente nao respondeu corretamente.")

    print("[0/4] Copiando arquivos...")
    config_novo = copy_payload(install_dir, overwrite_config=args.sobrescrever_config)
    print(f"      Agente: {install_dir / AGENT_EXE}")
    print(f"      Config: {install_dir / CONFIG_NAME}"
          + (" (atualizado)" if config_novo else " (mantido)"))

    agent = install_dir / AGENT_EXE

    if not args.sem_tarefa:
        install_tasks(agent)
    else:
        print("[1/4] Agendamento ignorado (--sem-tarefa)")

    if not args.sem_atalho:
        install_shortcuts(agent, desktop=args.atalho_desktop)
    else:
        print("[2/4] Atalhos ignorados (--sem-atalho)")

    if not args.sem_registro:
        register_uninstall(install_dir, agent)
    else:
        print("[3/4] Registro ignorado (--sem-registro)")

    if args.testar:
        test_send(agent)
    elif not args.silent:
        resposta = input("Deseja enviar os dados agora para testar? (S/n): ").strip().lower()
        if resposta != "n":
            test_send(agent)

    print()
    print("=" * 58)
    print("  Instalacao concluida com sucesso!")
    print(f"  O agente enviara os dados 1x por dia.")
    print(f"  Log: {install_dir / 'agente.log'}")
    print(f"  Para desinstalar: {agent} --desinstalar")
    print("=" * 58)
    if not args.silent:
        input("Pressione ENTER para sair...")
    return 0


def main():
    parser = argparse.ArgumentParser(
        prog="instalador",
        description="Instalador do Coletor de Maquina (agente RabbitMQ).",
    )
    parser.add_argument("--silent", action="store_true", help="instala sem perguntas")
    parser.add_argument("--testar", action="store_true", help="envia dados de teste ao final")
    parser.add_argument("--sobrescrever-config", action="store_true",
                        help="substitui o config.json existente (padrao: manter)")
    parser.add_argument("--diretorio", default=None, help="pasta de instalacao personalizada")
    parser.add_argument("--atalho-desktop", action="store_true", help="cria atalho na area de trabalho")
    parser.add_argument("--sem-tarefa", action="store_true", help="nao agenda as tarefas do Windows")
    parser.add_argument("--sem-atalho", action="store_true", help="nao cria atalhos")
    parser.add_argument("--sem-registro", action="store_true",
                        help="nao registra a desinstalacao em Aplicativos e recursos")
    parser.add_argument("--versao", action="store_true", help="mostra a versao")
    args = parser.parse_args()

    if args.versao:
        print(f"Instalador {APP_NAME} v{APP_VERSION}")
        return 0

    try:
        return install(args)
    except Exception as e:
        print()
        print(f"[ERRO] {e}")
        if not args.silent:
            input("Pressione ENTER para sair...")
        return 1


if __name__ == "__main__":
    sys.exit(main())
