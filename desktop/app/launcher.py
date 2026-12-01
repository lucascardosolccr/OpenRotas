# -*- coding: utf-8 -*-
"""OpenRotas Desktop — LAUNCHER (bootstrapper do software de desktop).

Fluxo:
  1. prepara diretórios persistentes do usuário + secrets.toml local + variáveis de ambiente;
  2. sobe o servidor Streamlit embutido (o MESMO streamlit_app.py da web) em 127.0.0.1:PORTA,
     num PROCESSO SEPARADO (reexecutando este programa com a flag interna --__servidor__),
     headless. Processo separado = o Streamlit roda no main thread dele, então os handlers de
     sinal do bootstrap do Streamlit são instalados SEM o "ValueError: signal only works in
     main thread" que derrubava o servidor logo após abrir a porta;
  3. espera a porta aceitar conexão (e mostra a causa real, do log, se não subir);
  4. abre uma JANELA NATIVA (pywebview/WebView2) apontando para o app local — com diálogo de
     erro nativo e fallback para o navegador se o backend nativo não estiver disponível;
  5. ao fechar a janela, encerra o processo do servidor.

Arquitetura escolhida (Opção B do pedido): Streamlit local + launcher desktop. Reutiliza a
aplicação web inteira (ZERO perda de funcionalidade, §21/§44) e ganha as vantagens locais via
configuração (motor local, cache persistente, mais workers). Rodar localmente num IP residencial
já restaura a velocidade e a participação do Google — o maior ganho isolado.

Defensivo: cada etapa isola exceções e registra em log; nunca deixa um erro silencioso travar
o usuário sem explicação.
"""
from __future__ import annotations

import os
import sys
import time
import socket
import logging
import subprocess

# Flag/variável interna que marca o PROCESSO FILHO que roda APENAS o servidor Streamlit.
# Rodar o Streamlit num processo próprio (e no MAIN thread dele) é o que evita o
# "ValueError: signal only works in main thread" — o bootstrap do Streamlit instala
# handlers de sinal, que só podem ser instalados na thread principal. Antes o servidor
# subia numa thread secundária: a porta abria por um instante (o navegador abria) e logo
# o handler de sinal derrubava o servidor → "localhost que não funciona".
_SERVIDOR_FLAG = "--__servidor__"

# Garante que 'desktop/app' (módulos soltos: desktop_config/diagnostics) E 'desktop/' (pacote
# 'engines') estejam no path, tanto rodando como script solto quanto empacotado.
_AQUI = os.path.dirname(os.path.abspath(__file__))        # .../desktop/app
sys.path.insert(0, _AQUI)
sys.path.insert(0, os.path.dirname(_AQUI))                # .../desktop  (para 'import engines...')

import desktop_config as cfg  # noqa: E402


def _configurar_logs(paths) -> None:
    log_file = paths["logs"] / "openrotas-desktop.log"
    handlers = [logging.StreamHandler(sys.stdout)]
    try:
        # ROTAÇÃO: num desktop de longa vida o log cresceria sem limite. Mantém 3 arquivos de
        # até 2 MB (openrotas-desktop.log + .1 + .2), descartando o mais antigo.
        from logging.handlers import RotatingFileHandler
        handlers.append(RotatingFileHandler(log_file, maxBytes=2 * 1024 * 1024,
                                            backupCount=3, encoding="utf-8"))
    except Exception:
        try:
            handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
        except Exception:
            pass
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=handlers)
    _silenciar_logs_sensiveis()


def _silenciar_logs_sensiveis() -> None:
    """PRIVACIDADE/DADOS EXPOSTOS: alguns clientes HTTP (httpx/urllib3) logam em INFO a URL
    COMPLETA das requisições — incluindo o e-mail do usuário e tokens do Supabase em query
    strings — que ficariam gravados no openrotas-desktop.log. Sobe esses loggers para WARNING
    para que dados sensíveis não sejam persistidos no log. Não afeta a lógica do app, só o nível
    de log. Best-effort."""
    for nome in ("httpx", "httpcore", "urllib3", "urllib3.connectionpool", "hpack", "h2"):
        try:
            logging.getLogger(nome).setLevel(logging.WARNING)
        except Exception:
            pass


log = logging.getLogger("openrotas.desktop.launcher")


def _tel(evento: str, **campos) -> None:
    """Registra um evento no perfil de execução local (§42), se disponível. Import defensivo;
    nunca quebra o launcher."""
    try:
        _t = os.path.join(os.path.dirname(_AQUI), "telemetry")
        if _t not in sys.path:
            sys.path.insert(0, _t)
        import exec_profile
        exec_profile.registrar(dict(campos, evento=evento, tipo="launcher"))
    except Exception:
        pass


def _porta_aberta(host: str, porta: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, porta)) == 0


def _esperar_porta(host: str, porta: int, timeout_s: float = 90.0) -> bool:
    """Espera o Streamlit subir (a 1ª inicialização carrega as bases do Brasil e pode
    demorar). Devolve True quando a porta aceita conexão; False se estourar o tempo."""
    inicio = time.time()
    while time.time() - inicio < timeout_s:
        if _porta_aberta(host, porta):
            return True
        time.sleep(0.4)
    return False


def _mostrar_erro_nativo(titulo: str, mensagem: str) -> None:
    """Mostra um diálogo de erro NATIVO (Tkinter, que vem no Python). Garante que, se o
    software não conseguir abrir, o usuário veja o PORQUÊ e onde está o log — em vez de
    uma aba de navegador morta ou um .exe que "não faz nada". Degrada para print."""
    try:
        import tkinter as tk
        from tkinter import messagebox
        raiz = tk.Tk()
        raiz.withdraw()            # não mostra a janela-raiz vazia, só a caixa de diálogo
        raiz.attributes("-topmost", True)
        messagebox.showerror(titulo, mensagem)
        try:
            raiz.destroy()
        except Exception:
            pass
    except Exception:
        print("ERRO: %s\n%s" % (titulo, mensagem))


def _comando_servidor() -> list:
    """Comando para (re)executar ESTE programa em modo "só servidor". Empacotado
    (PyInstaller onedir), sys.executable é o próprio OpenRotas.exe; em DEV, é o python +
    o caminho deste script. Em ambos, acrescenta a flag interna do processo filho."""
    cmd = [sys.executable]
    if not getattr(sys, "frozen", False):
        cmd.append(os.path.abspath(__file__))
    cmd.append(_SERVIDOR_FLAG)
    return cmd


def _subir_servidor_em_processo(env: dict, paths) -> "subprocess.Popen | None":
    """Sobe o Streamlit num PROCESSO SEPARADO (main thread dele → sem erro de signal) e
    redireciona a saída dele para logs/streamlit-server.log, para diagnóstico real quando
    algo falha. Devolve o Popen, ou None se nem conseguir iniciar o processo."""
    log_path = paths["logs"] / "streamlit-server.log"
    try:
        saida = open(log_path, "a", buffering=1, encoding="utf-8", errors="replace")
        saida.write("\n==== %s — subindo servidor Streamlit ====\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
        saida.flush()
    except Exception:
        saida = None
    # No Windows, evita abrir um console preto para o processo filho.
    creation = 0
    if os.name == "nt":
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # Marca o filho também por ENV (além da flag de argv) — robusto se o bootloader mexer no argv.
    env = dict(env)
    env["OPENROTAS_STREAMLIT_CHILD"] = "1"
    try:
        proc = subprocess.Popen(
            _comando_servidor(),
            env=env,
            stdout=(saida or subprocess.DEVNULL),
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=creation,
            close_fds=(os.name != "nt"),
        )
        log.info("Servidor Streamlit iniciado como processo PID %s (log: %s)", proc.pid, log_path)
        return proc
    except Exception:
        log.exception("Não foi possível iniciar o processo do servidor Streamlit.")
        return None


def _encerrar_servidor(proc) -> None:
    """Encerra o processo do servidor Streamlit com cortesia (terminate → kill)."""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
    except Exception:
        pass


def _tail_arquivo(caminho, n_linhas: int = 25) -> str:
    """Últimas linhas de um arquivo de log (para mostrar a causa real de uma falha)."""
    try:
        from pathlib import Path as _P
        linhas = _P(caminho).read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(linhas[-n_linhas:])
    except Exception:
        return ""


def _iniciar_streamlit(env: dict) -> None:
    """Sobe o Streamlit no processo atual (no MAIN thread, quando chamado do processo
    filho), chamando a API dele programaticamente — padrão que funciona em DEV e empacotado."""
    # Aplica as variáveis de ambiente preparadas (headless/porta/cache) ANTES de importar a CLI.
    os.environ.update(env)
    app_path = str(cfg.app_root() / "streamlit_app.py")
    log.info("Subindo Streamlit: %s (porta %s)", app_path, cfg.PORTA_LOCAL)
    try:
        from streamlit.web import bootstrap as st_bootstrap
        from streamlit import config as st_config
        # bootstrap.run é a API interna estável usada por 'streamlit run'.
        flag_options = {
            "server.port": cfg.PORTA_LOCAL,
            "server.address": "127.0.0.1",
            "server.headless": True,
            "browser.gatherUsageStats": False,
            # [DESKTOP LOCAL] Desliga XSRF/CORS no servidor LOCAL (127.0.0.1, um único usuário,
            # sem origem cruzada). Com XSRF ligado, a janela embarcada (QtWebEngine) tem a conexão
            # WebSocket do Streamlit recusada em alguns casos — a página renderiza mas os BOTÕES
            # não respondem ("clico em Entrar e não acontece nada"). Em servidor local isto é
            # seguro e remove essa classe de travamento de interatividade.
            "server.enableXsrfProtection": False,
            "server.enableCORS": False,
            # CRÍTICO: no .exe congelado, o caminho do streamlit NÃO contém "site-packages", então
            # o Streamlit auto-detecta "modo de desenvolvimento" e FORÇA a porta 8501 + um "node dev
            # server" (localhost:3000) que não existe no pacote — o servidor nunca sobe na nossa
            # porta. Desligar o modo dev é o que faz o app servir o frontend embarcado na porta certa.
            "global.developmentMode": False,
        }
        # CRÍTICO: bootstrap.run() NÃO aplica flag_options ao config sozinho — quem faz isso é a
        # CLI ("streamlit run"), via load_config_options(), ANTES de run(). Sem esta chamada, a
        # porta/headless/developmentMode acima eram ignorados e o Streamlit subia em 8501, em modo
        # dev, abrindo um localhost quebrado. Replicamos exatamente o que o _main_run da CLI faz.
        st_config._main_script_path = os.path.abspath(app_path)
        st_bootstrap.load_config_options(flag_options=flag_options)
        st_bootstrap.run(app_path, is_hello=False, args=[], flag_options=flag_options)
    except Exception:
        log.exception("bootstrap.run falhou; tentando a CLI (stcli.main).")
        try:
            from streamlit.web import cli as stcli
            sys.argv = ["streamlit", "run", app_path,
                        "--server.port", str(cfg.PORTA_LOCAL),
                        "--server.address", "127.0.0.1",
                        "--server.headless", "true",
                        "--browser.gatherUsageStats", "false"]
            stcli.main()
        except Exception:
            log.exception("Falha fatal ao iniciar o Streamlit.")
            raise


def _abrir_janela(url: str):
    """Abre a JANELA NATIVA embrulhando o app local. Devolve (abriu, motivo).

    Ordem de preferência:
      1) QtWebEngine (PySide6) — Chromium EMBARCADO no próprio .exe: não depende de nada
         instalado no Windows (sem WebView2, sem navegador, sem localhost solto). É o caminho
         primário e o mais bonito (splash + tema premium).
      2) pywebview (WebView2) — alternativa leve, se o QtWebEngine não estiver no pacote.
      3) (False, motivo) → o chamador recorre ao navegador como último recurso.
    """
    # 1) Chromium embarcado (preferido).
    try:
        import janela as _janela   # desktop/app/janela.py (mesmo diretório, já no path)
        if _janela.disponivel():
            icone = str(cfg.app_root() / "desktop" / "installer" / "openrotas.ico")
            if not os.path.exists(icone):
                icone = str(cfg.app_root() / "openrotas.ico")
            # Perfil persistente do Chromium no diretório do usuário → a sessão de login cola.
            try:
                _perfil = str(cfg.user_data_dir() / "webview")
            except Exception:
                _perfil = None
            log.info("Abrindo janela nativa com Chromium embarcado (QtWebEngine).")
            if _janela.abrir(url, icone if os.path.exists(icone) else None, _perfil):
                return (True, "ok (QtWebEngine)")
            log.warning("QtWebEngine não conseguiu abrir; tentando pywebview.")
        else:
            log.info("QtWebEngine não disponível no pacote; tentando pywebview.")
    except Exception:
        log.warning("Falha ao usar o QtWebEngine; tentando pywebview.", exc_info=True)

    # 2) pywebview (WebView2) — alternativa.
    try:
        import webview  # pywebview
    except Exception as e:
        return (False, "sem backend de janela nativa (QtWebEngine/pywebview): %s" % e)

    # No Windows, força o backend EdgeChromium (WebView2) — é o único renderer moderno
    # (o MSHTML/IE antigo NÃO roda o Streamlit). Requer o 'WebView2 Runtime' no sistema
    # (o instalador garante) e o pythonnet embarcado (clr).
    gui = None
    if os.name == "nt":
        gui = "edgechromium"
    try:
        janela = webview.create_window(
            "OpenRotas — Motor Nacional de Inteligência Logística",
            url, width=1400, height=900, min_size=(1024, 700),
            text_select=True, confirm_close=True,
        )
        log.info("Abrindo janela nativa (backend=%s).", gui or "padrão")
        # Bloqueia até a janela fechar. http_server=False pois já temos nosso servidor.
        if gui:
            webview.start(gui=gui)
        else:
            webview.start()
        return (True, "ok")
    except Exception as e:
        # Backend específico falhou (ex.: WebView2 Runtime ausente) — tenta o padrão do
        # pywebview uma vez antes de desistir e cair no navegador.
        log.warning("Janela nativa com backend '%s' falhou (%s); tentando backend padrão.",
                    gui, e, exc_info=True)
        try:
            webview.create_window(
                "OpenRotas — Motor Nacional de Inteligência Logística",
                url, width=1400, height=900, min_size=(1024, 700),
                text_select=True, confirm_close=True,
            )
            webview.start()
            return (True, "ok (backend padrão)")
        except Exception as e2:
            log.exception("pywebview falhou ao abrir em qualquer backend.")
            return (False, "WebView2/backend indisponível: %s" % e2)


def _verificar_atualizacoes(aplicar: bool = False) -> int:
    """Central de Atualizações (§17/§19): checa a versão do APP e das BASES de dados e, se
    `aplicar`, baixa o que estiver pendente (bases verificadas por sha256; instalador do app
    para o usuário rodar). Tudo best-effort e offline-safe: nada aqui derruba o software."""
    print("OpenRotas — Central de Atualizações")
    print("=" * 48)
    # 1) Aplicativo
    try:
        import app_update
        up = app_update.verificar()
        print("Aplicativo: instalada %s" % up["atual"])
        if not up["disponivel"]:
            print("  (verificação indisponível agora — offline ou sem Release publicada)")
        elif up["ha_atualizacao"]:
            print("  → NOVA versão %s disponível." % up["remota"])
            if up["url_instalador"]:
                print("    instalador: %s" % up["url_instalador"])
                if aplicar:
                    r = app_update.baixar_instalador(up["url_instalador"])
                    print("    %s" % ("baixado em %s (rode-o para atualizar)" % r["caminho"]
                                      if r["ok"] else "falha ao baixar: %s" % r["detalhe"]))
        else:
            print("  → você está na versão mais recente.")
    except Exception:
        log.warning("Checagem de atualização do app falhou.", exc_info=True)

    # 2) Bases de dados (reparo/atualização sem reinstalar — §18/§19/§45)
    try:
        from resources import resource_manager as rm
        conf = cfg.carregar_config_usuario() or {}
        base_url = str(conf.get("dados_base_url", "") or "").strip()
        print("\nBases de dados:")
        if not base_url:
            print("  (sem 'dados_base_url' no desktop.json — configure a pasta de download da")
            print("   Release de dados para habilitar reparo/atualização sem reinstalar)")
        else:
            remoto = rm.carregar_manifesto_remoto(base_url)
            if not remoto:
                print("  (manifesto remoto indisponível em %s)" % base_url)
            else:
                pend = rm.verificar_atualizacoes(remoto)
                if not pend:
                    print("  → todas as bases estão atualizadas.")
                else:
                    print("  → %d base(s) a atualizar: %s" % (len(pend), ", ".join(p["chave"] for p in pend)))
                    if aplicar:
                        for res in rm.atualizar(remoto, base_url):
                            print("    %s %s (%s)" % ("✓" if res["ok"] else "✗", res["chave"], res["detalhe"]))
    except Exception:
        log.warning("Checagem de atualização das bases falhou.", exc_info=True)
    return 0


_AJUDA = """OpenRotas Desktop — uso:
  OpenRotas.exe                 abre o aplicativo (janela nativa)
  OpenRotas.exe --diagnostico   autodiagnóstico (bases, cache, motor, offline, atualização)
  OpenRotas.exe --auditoria     Auditoria de Cobertura Nacional (prova objetiva por UF/município)
  OpenRotas.exe --multimodal    inventário multimodal nacional (+ análise de rota: "lon,lat;lon,lat")
  OpenRotas.exe --rotas-nacionais   testa corredores inter-UF nas 5 regiões (cobertura distribuída)
  OpenRotas.exe --fontes [--md] catálogo de fontes/procedência (§33); --md salva o Markdown
  OpenRotas.exe --mapa-cobertura [--rota "A/UF;B/UF"]   Mapa de Cobertura (opcional: sobrepõe a rota)
  OpenRotas.exe --dossie-lote entrada.xlsx [saida.xlsx]   lote de dossiês → Excel (Resumo Executivo + detalhe)
  OpenRotas.exe --saude-nacional [--html]   painel único "Saúde dos Dados Nacionais" (§39)
  OpenRotas.exe --integridade   audita defeitos geométricos das camadas (inválidas/fora do Brasil)
  OpenRotas.exe --dossie "lon,lat;lon,lat" [--html] [--excel]   dossiê completo da rota (todos os dados)
  OpenRotas.exe --dossie --rota-nomes "São Paulo/SP;Rio de Janeiro/RJ" [--html] [--excel]   dossiê por cidade
  OpenRotas.exe --comparar "lon,lat;lon,lat || lon,lat;lon,lat" [--html] [--excel]   compara rotas candidatas (complexidade logística)
  OpenRotas.exe --painel-executivo   painel executivo (visão única: mapa + KPIs + saúde + modais)
  OpenRotas.exe --conectividade [rodovias|ferrovias|drenagem]   grafo topológico e componentes (§43)
  OpenRotas.exe --grafo-multimodal [--html]   conectividade entre modais (hubs + transposições + matriz)
  OpenRotas.exe --isocronas "Cidade/UF" [--faixas=100,300,600,1000] [--html]   alcance por faixas de distância
  OpenRotas.exe --matriz "Cidade/UF;Cidade/UF;..." [--html] [--excel]   matriz de distâncias + roteiro milk-run
  OpenRotas.exe --centro "Cand/UF;Cand/UF;..." [--destinos "Dest/UF;..."] [--k N] [--html] [--excel]   melhor ponto de apoio (+ perfil p50/p90/cobertura; --k N = N hubs)
  OpenRotas.exe --telemetria-ana [--atualizar]   telemetria local + atualização incremental (§35)
  OpenRotas.exe --auditoria --relatorio   salva o Relatório de Cobertura Nacional (.md) em exports/
  OpenRotas.exe --recursos      status dos recursos (Gerenciador de Recursos)
  OpenRotas.exe --recursos --html   abre a Central de Recursos (painel visual) no navegador
  OpenRotas.exe --atualizar     verifica atualização do app e das bases
  OpenRotas.exe --atualizar --baixar   aplica as atualizações pendentes (baixa/verifica)
  OpenRotas.exe --reparar       repara/atualiza tudo que puder, sem reinstalar (§18)
  OpenRotas.exe --central       abre a Central de Dados (baixar o Brasil inteiro com 1 clique)
  OpenRotas.exe --provisionar-grafo   baixa o grafo OSRM do Brasil (prepara o offline; sem Docker)
  OpenRotas.exe --benchmark     mede o OSRM local × público (evidência de desempenho, §9/§29)
  OpenRotas.exe --status-roteamento   mostra o motor ativo, a amostra reta × estimativa × OSRM e a paridade com a web
  OpenRotas.exe --chave-google SUA_CHAVE   grava a chave do Google Maps (online, iguala o resultado à web)
  OpenRotas.exe --telemetria    mostra o resumo do perfil de execução local (§42)
  OpenRotas.exe --versao        mostra a versão instalada
  OpenRotas.exe --help          esta ajuda
Roteamento das análises (dossiê, lote, matriz, centro, isócronas, comparar): por padrão AUTO — usa o
OSRM LOCAL se estiver no ar (distância rodoviária real) e, se não, a estimativa de sinuosidade. Força
com --osrm; desliga com --geodesico (linha reta) ou --sem-osrm.
Flags auxiliares: --silencioso (diagnóstico sem imprimir)."""


def _provisionar_grafo(paths) -> int:
    """Baixa/extrai o grafo OSRM do Brasil para o perfil do usuário (não precisa de Docker —
    Docker só é necessário para SERVIR). TURNKEY: usa o graph_url configurado OU o padrão
    (desktop_config.url_grafo_padrao) — o usuário não precisa achar URL nenhuma. Mostra
    progresso textual (a cada ~200 MB)."""
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(_AQUI), "resources"))
        import provisionamento as prov
    except Exception as e:
        print("Provisionamento indisponível: %s" % e)
        return 1
    if prov.grafo_instalado():
        print("O grafo do Brasil já está instalado em %s. Nada a baixar." % prov.pasta_de_dados())
        return 0
    print("Provisionando o grafo OSRM do Brasil (download único, ~6,7 GB — pode demorar)...")
    estado = {"ultimo": -1}

    def _prog(ev):
        if ev.get("fase") == "baixando":
            mb = int((ev.get("bytes") or 0) / (1024 * 1024))
            if mb - estado["ultimo"] >= 200:
                estado["ultimo"] = mb
                extra = ""
                if ev.get("velocidade_bps"):
                    extra += " · %s" % prov.humano_velocidade(ev.get("velocidade_bps"))
                if ev.get("eta_s") not in (None, -1):
                    extra += " · ETA %s" % prov.humano_eta(ev.get("eta_s"))
                p = (" parte %02d" % ev["parte"]) if ev.get("parte") is not None else ""
                print("  baixado%s: %s%s" % (p, prov.humano_bytes(ev.get("bytes") or 0), extra))
        elif ev.get("fase") == "concatenando":
            print("  concatenando %s parte(s)..." % ev.get("partes", "?"))
        elif ev.get("fase") == "extraindo":
            print("  extraindo o pacote...")

    r = prov.baixar_grafo(progresso=_prog)
    if r["ok"]:
        print("Grafo pronto em: %s" % r["caminho"])
        print("Para SERVIR (roteamento local/offline), ligue osrm.mode='docker' (ou use a Central "
              "de Dados → 'Ativar roteamento local') com o Docker Desktop instalado.")
        return 0
    print("Não foi possível provisionar o grafo: %s" % r["detalhe"])
    return 1


def _multimodal() -> int:
    """Inventário multimodal nacional (§8) + análise on-route opcional: o GeoIntelligenceRepository
    (§24) carrega as bases instaladas e responde consultas espaciais unificadas. Passe
    'lon,lat;lon,lat;...' para analisar os cruzamentos de uma rota. Sai ao terminar."""
    try:
        from geo import repositorio
        return repositorio._cli([a for a in sys.argv[1:] if a != "--multimodal"])
    except Exception as e:
        print("Repositório geoespacial indisponível: %s" % e)
        return 1


def _auditoria() -> int:
    """Auditoria de Cobertura Nacional (§3/§64): mede, dos dados REAIS instalados, a cobertura por
    UF/município/camada e imprime o laudo honesto. Com --relatorio, salva o Relatório de Cobertura
    Nacional (Markdown) em exports/. --rapido amostra as camadas grandes."""
    try:
        from audit import coverage_auditor as ca
        return ca._cli([a for a in sys.argv[1:] if a != "--auditoria"])
    except Exception as e:
        print("Auditoria indisponível: %s" % e)
        return 1


def _central_dados() -> int:
    """Abre a Central de Dados (janela nativa) — a opção DENTRO do software para baixar/instalar
    todo o conteúdo do Brasil direto na pasta do app. Cai para modo texto se não houver GUI."""
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(_AQUI), "resources"))
        import central_dados
        return central_dados.main([a for a in sys.argv[1:] if a != "--central"])
    except Exception as e:
        # O exe é de JANELA (console=False): um print aqui iria para o nada e o atalho
        # "Central de Dados" pareceria "não abrir". Mostra a causa num diálogo NATIVO visível.
        log.exception("Central de Dados indisponível.")
        _mostrar_erro_nativo(
            "OpenRotas — Central de Dados",
            "Não foi possível abrir a Central de Dados.\n\nDetalhe: %s\n\n"
            "Log em:\n%s" % (e, cfg.ensure_user_dirs().get("logs", "")))
        return 1


def _reparar() -> int:
    """Reparo de um clique (§18): verifica e conserta o que der (bases/grafo) sem reinstalar."""
    from resources import resource_manager as rm
    conf = cfg.carregar_config_usuario() or {}
    rel = rm.reparar_tudo(osrm_cfg=conf.get("osrm"), base_url=str(conf.get("dados_base_url", "") or ""))
    print("OpenRotas — Reparo/Atualização")
    print("=" * 48)
    v = rel["verificacao"]
    print("Integridade: %s" % ("OK" if v["ok"] else "problemas"))
    if v["faltam_obrigatorios"]:
        print("  faltam (obrigatórios, exigem reinstalar): %s" % ", ".join(v["faltam_obrigatorios"]))
    for p in v["problemas"]:
        print("  corrompido: %s" % p["chave"])
    for b in rel.get("bases_reparadas", []):
        print("  reparo %s: %s (%s)" % (b["chave"], "✓" if b["ok"] else "✗", b.get("detalhe", "")))
    for b in rel["bases_atualizadas"]:
        print("  atualização %s: %s (%s)" % (b["chave"], "✓" if b["ok"] else "✗", b.get("detalhe", "")))
    if rel["grafo"] is not None:
        print("  grafo: %s (%s)" % ("✓" if rel["grafo"]["ok"] else "✗", rel["grafo"].get("detalhe", "")))
    print("\nResultado: %s" % ("tudo OK ✓" if rel["ok"] else "pendências acima"))
    return 0 if rel["ok"] else 1


def _flags_nao_reconhecidas(argv) -> list:
    """Flags que SOBRARAM ao chegar na abertura da janela. Todos os modos CLI (--diagnostico,
    --dossie, --matriz, ...) consomem seu argumento e RETORNAM antes daqui; a abertura da janela
    não aceita flag nenhuma. Logo, qualquer token iniciado por '-' que chega aqui é um engano —
    um modo digitado errado ('--isocrona' por '--isocronas') ou uma flag auxiliar solta ('--html'
    sem um modo). Isso evita subir o app inteiro (processo pesado) em silêncio para uma opção que
    o usuário acha que vai fazer outra coisa. (A flag interna do processo-servidor é ignorada.)"""
    return [a for a in argv if a.startswith("-") and a != _SERVIDOR_FLAG]


def main() -> int:
    if "--help" in sys.argv or "-h" in sys.argv:
        print(_AJUDA)
        return 0
    if "--versao" in sys.argv or "--version" in sys.argv:
        print("OpenRotas Desktop %s" % getattr(cfg, "APP_VERSION", "?"))
        return 0
    paths = cfg.ensure_user_dirs()
    _configurar_logs(paths)

    # [PROCESSO FILHO — SÓ SERVIDOR] Quando reexecutado com a flag interna, este processo
    # NÃO abre janela: roda apenas o Streamlit, no próprio main thread (assim os handlers de
    # sinal do bootstrap do Streamlit são instalados sem erro). A saída já está redirecionada
    # para logs/streamlit-server.log pelo processo pai.
    if _SERVIDOR_FLAG in sys.argv or os.environ.get("OPENROTAS_STREAMLIT_CHILD") == "1":
        try:
            _iniciar_streamlit(dict(os.environ))
            return 0
        except Exception:
            log.exception("Servidor Streamlit (processo filho) encerrou com erro.")
            return 3

    # 1º uso: cria o desktop.json a partir do exemplo embarcado (template a preencher).
    try:
        criado = cfg.bootstrap_config_usuario()
        if criado:
            log.info("Config inicial criada em %s — preencha SUPABASE_* (ou use local_login).", criado)
    except Exception:
        pass

    # Modo DIAGNÓSTICO (usado pelo instalador no teste de integridade e pelo atalho
    # "Diagnóstico"): o MESMO executável roda o autodiagnóstico e sai, sem abrir a janela.
    if "--diagnostico" in sys.argv:
        import diagnostics
        return diagnostics.executar(verbose=("--silencioso" not in sys.argv))

    # Modo PREFLIGHT DO DOWNLOAD: guarda anti-regressão rodada no CI sobre o EXE empacotado —
    # confirma que os módulos da Central de Dados importam e que o TLS + fetch do asset do GitHub
    # funcionam. Sai com !=0 (reprova o build) se algo que quebraria o download do mapa estiver mal.
    if "--preflight-download" in sys.argv:
        import diagnostics
        return diagnostics.preflight_download(verbose=True)

    # Modo RECURSOS: Gerenciador de Recursos. Texto no terminal; com --html gera e abre a
    # Central de Recursos (painel visual) no navegador.
    if "--recursos" in sys.argv:
        _oc = (cfg.carregar_config_usuario() or {}).get("osrm")
        if "--html" in sys.argv:
            from resources import painel
            destino = paths["cache"] / "central_recursos.html"
            gerado = painel.gerar(destino, _oc)
            if gerado:
                print("Central de Recursos: %s" % gerado)
                try:
                    import webbrowser
                    from pathlib import Path as _P
                    webbrowser.open(_P(gerado).as_uri())   # file:/// válido em Windows e Unix
                except Exception:
                    pass
                return 0
            print("Falha ao gerar o painel; mostrando o resumo em texto.")
        from resources import resource_manager as rm
        print(rm.resumo_ambiente(_oc))
        return 0

    # Modo ATUALIZAR (§17/§19): verifica atualização do APP e das BASES (sem reinstalar) e sai.
    # Com --baixar, aplica o que puder (baixa bases pendentes e/ou o instalador do app).
    if "--atualizar" in sys.argv:
        return _verificar_atualizacoes(aplicar=("--baixar" in sys.argv))

    # Modo REPARAR (§18): verifica e conserta tudo que puder (bases/grafo) sem reinstalar, e sai.
    if "--reparar" in sys.argv:
        return _reparar()

    # Modo PROVISIONAR GRAFO: baixa/extrai o grafo OSRM do Brasil para o perfil do usuário
    # (não precisa de Docker — Docker só é necessário para SERVIR). Útil para preparar o
    # offline antes. Usa osrm.graph_url/graph_path da config.
    if "--provisionar-grafo" in sys.argv:
        return _provisionar_grafo(paths)

    # Modo CENTRAL DE DADOS: janela nativa para baixar/instalar o conteúdo do Brasil (grafo) com
    # um clique, direto na pasta de dados do app, e reparar/atualizar bases. Sai ao fechar.
    if "--central" in sys.argv:
        return _central_dados()

    # Modo AUDITORIA NACIONAL (§3/§64): prova objetiva de cobertura (UFs/municípios/camadas) a
    # partir dos dados reais instalados; com --relatorio salva o Relatório de Cobertura. Sai.
    if "--auditoria" in sys.argv:
        return _auditoria()

    # Modo MULTIMODAL (§8/§24): inventário dos modais + consulta espacial unificada (on-route). Sai.
    if "--multimodal" in sys.argv:
        return _multimodal()

    # Modo ROTAS NACIONAIS (§44): corredores inter-UF nas 5 regiões — detecta buracos regionais. Sai.
    if "--rotas-nacionais" in sys.argv:
        try:
            from audit import route_coverage
            return route_coverage._cli()
        except Exception as e:
            print("Teste nacional de rotas indisponível: %s" % e)
            return 1

    # Modo CATÁLOGO DE FONTES (§33): procedência/rastreabilidade de cada base; --md salva o
    # Catálogo de Dados Nacionais em exports/. Sai.
    if "--fontes" in sys.argv:
        try:
            from catalog import fontes
            return fontes._cli([a for a in sys.argv[1:] if a != "--fontes"])
        except Exception as e:
            print("Catálogo de fontes indisponível: %s" % e)
            return 1

    # Modo MAPA DE COBERTURA (§41): gera e abre o mapa visual (matriz UF × camada) no navegador.
    # Com --rota "A/UF;B/UF" sobrepõe a rota (marca UFs atravessadas). Sai.
    if "--mapa-cobertura" in sys.argv:
        try:
            from audit import coverage_map
            return coverage_map._cli([a for a in sys.argv[1:] if a != "--mapa-cobertura"])
        except Exception as e:
            print("Mapa de cobertura indisponível: %s" % e)
            return 1

    # Modo LOTE DE DOSSIÊS (§11): processa uma planilha de pares origem/destino → Excel consolidado. Sai.
    if "--dossie-lote" in sys.argv:
        try:
            from geo import dossie_lote
            return dossie_lote._cli([a for a in sys.argv[1:] if a != "--dossie-lote"])
        except Exception as e:
            print("Lote de dossiês indisponível: %s" % e)
            return 1

    # Modo SAÚDE DOS DADOS NACIONAIS (§39): painel único de status (cobertura/integridade/
    # multimodal/offline/recursos). Com --html, abre o board no navegador. Sai.
    if "--saude-nacional" in sys.argv:
        try:
            from audit import saude_nacional
            return saude_nacional._cli([a for a in sys.argv[1:] if a != "--saude-nacional"])
        except Exception as e:
            print("Saúde dos Dados Nacionais indisponível: %s" % e)
            return 1

    # Modo INTEGRIDADE (§20/§43): defeitos geométricos (inválidas/fora do Brasil/duplicatas). Sai.
    if "--integridade" in sys.argv:
        try:
            from audit import integridade
            return integridade._cli()
        except Exception as e:
            print("Auditoria de integridade indisponível: %s" % e)
            return 1

    # Modo DOSSIÊ DE ROTA (§27-30): integração TOTAL dos dados numa rota origem→destino. Sai.
    if "--dossie" in sys.argv:
        try:
            from geo import dossie_rota
            return dossie_rota._cli([a for a in sys.argv[1:] if a != "--dossie"])
        except Exception as e:
            print("Dossiê de rota indisponível: %s" % e)
            return 1

    # Modo PAINEL EXECUTIVO (desktop): visão única consolidada (mapa + KPIs + saúde + modais). Sai.
    if "--painel-executivo" in sys.argv:
        try:
            from resources import painel_executivo
            return painel_executivo._cli([a for a in sys.argv[1:] if a != "--painel-executivo"])
        except Exception as e:
            print("Painel Executivo indisponível: %s" % e)
            return 1

    # Modo COMPARAÇÃO DE ROTAS (desktop): ranqueia rotas candidatas por complexidade logística. Sai.
    if "--comparar" in sys.argv:
        try:
            from geo import dossie_comparativo
            return dossie_comparativo._cli([a for a in sys.argv[1:] if a != "--comparar"])
        except Exception as e:
            print("Comparação de rotas indisponível: %s" % e)
            return 1

    # Modo CONECTIVIDADE (§43): grafo topológico de uma malha (rodovias por padrão) e componentes. Sai.
    if "--conectividade" in sys.argv:
        try:
            from geo import grafo_topologico
            return grafo_topologico._cli([a for a in sys.argv[1:] if a != "--conectividade"])
        except Exception as e:
            print("Grafo topológico indisponível: %s" % e)
            return 1

    # Modo GRAFO MULTIMODAL (§8): conectividade entre modais (nós compartilhados por célula). Sai.
    if "--grafo-multimodal" in sys.argv:
        try:
            from geo import multimodal
            return multimodal._cli([a for a in sys.argv[1:] if a != "--grafo-multimodal"])
        except Exception as e:
            print("Grafo multimodal indisponível: %s" % e)
            return 1

    # Modo ISÓCRONAS (§29): alcance por faixas de distância a partir de um centro. Sai.
    if "--isocronas" in sys.argv:
        try:
            from geo import isocronas
            return isocronas._cli([a for a in sys.argv[1:] if a != "--isocronas"])
        except Exception as e:
            print("Isócronas indisponíveis: %s" % e)
            return 1

    # Modo MATRIZ O↔D (§29): matriz de distâncias entre vários centros. Sai.
    if "--matriz" in sys.argv:
        try:
            from geo import matriz_od
            return matriz_od._cli([a for a in sys.argv[1:] if a != "--matriz"])
        except Exception as e:
            print("Matriz origem↔destino indisponível: %s" % e)
            return 1

    # Modo CENTRO ÓTIMO (§29): melhor candidato (menor distância total / menor pior caso) aos destinos. Sai.
    if "--centro" in sys.argv:
        try:
            from geo import centro_otimo
            return centro_otimo._cli([a for a in sys.argv[1:] if a != "--centro"])
        except Exception as e:
            print("Centro ótimo indisponível: %s" % e)
            return 1

    # Modo STATUS DE ROTEAMENTO (§29): mostra o motor ativo e amostra reta × estimativa × OSRM real. Sai.
    if "--status-roteamento" in sys.argv:
        try:
            from geo import dossie_rota
            print(dossie_rota.render_diagnostico_roteamento(dossie_rota.diagnostico_roteamento()))
            # PARIDADE COM A WEB: quais provedores participam (o Google é o fator decisivo). Mostra
            # por que o resultado pode diferir da web e o que fazer para igualar.
            try:
                from resources import provisionamento as _prov
                _pv = _prov.status_provedores()
                _rot = {"completa": "✓ COMPLETA", "parcial": "~ PARCIAL", "estimado": "! ESTIMADO"}
                print("")
                print("Paridade com a aplicação web: %s" % _rot.get(_pv.get("paridade_web"), "?"))
                print("  Google: %s · OSRM local no ar: %s · Valhalla: %s · GraphHopper: %s"
                      % ("sim" if _pv.get("google") else "não",
                         "sim" if _pv.get("osrm_local_no_ar") else "não",
                         "sim" if _pv.get("valhalla") else "não",
                         "sim" if _pv.get("graphhopper") else "não"))
                try:
                    _ver = (_prov.status_motor_rotas() or {}).get("motor_nativo_versao")
                    if _ver:
                        print("  Motor OSRM nativo local: %s (p/ km idêntico, deve casar com o OSRM da web)"
                              % _ver)
                except Exception:
                    pass
                # Desempenho do /table: teto de coords detectado por servidor + tamanho do cache em disco.
                try:
                    from geo import matriz_od as _mo
                    _ec = _mo.estatisticas_cache()
                    _tetos = _ec.get("tetos") or {}
                    if _tetos:
                        print("  Teto OSRM /table detectado: %s"
                              % ", ".join("%s=%d coords" % (u or "(local)", t) for u, t in _tetos.items()))
                    else:
                        print("  Teto OSRM /table: padrão (%d coords/chamada; aprende sozinho se o "
                              "servidor recusar)" % _mo._MAX_COORDS)
                    print("  Cache de blocos /table: %d bloco(s) em disco (reaproveitados entre estudos)"
                          % int(_ec.get("blocos") or 0))
                except Exception:
                    pass
                print("  %s" % _pv.get("detalhe", ""))
            except Exception:
                pass
            return 0
        except Exception as e:
            print("Diagnóstico de roteamento indisponível: %s" % e)
            return 1

    # Define uma chave de PROVEDOR (Google/GraphHopper/Valhalla/ORS/OSRM) no desktop.json, sem editar
    # JSON à mão — torna frictionless alcançar a paridade com a web (basta colar a chave do Google).
    # Uso: --definir-chave NOME=VALOR [NOME=VALOR ...]  |  --chave-google VALOR
    if ("--definir-chave" in sys.argv) or ("--chave-google" in sys.argv):
        try:
            from resources import provisionamento as _prov
            _mapa = {}
            _av = sys.argv[1:]
            for _i, _a in enumerate(_av):
                if _a == "--chave-google" and _i + 1 < len(_av):
                    _mapa["GOOGLE_MAPS_API_KEY"] = _av[_i + 1]
                elif _a == "--definir-chave" and _i + 1 < len(_av) and "=" in _av[_i + 1]:
                    _k, _v = _av[_i + 1].split("=", 1)
                    _mapa[_k.strip()] = _v.strip()
            if not _mapa:
                print("uso: --chave-google SUA_CHAVE   |   --definir-chave GOOGLE_MAPS_API_KEY=SUA_CHAVE")
                return 2
            _r = _prov.definir_chaves_provedor(_mapa)
            print(_r.get("detalhe", ""))
            return 0 if _r.get("ok") else 1
        except Exception as e:
            print("Não foi possível definir a chave: %s" % e)
            return 1

    # Modo TELEMETRIA ANA (§11/§35): inventário local + atualização incremental (--atualizar online). Sai.
    if "--telemetria-ana" in sys.argv:
        try:
            sys.path.insert(0, os.path.join(os.path.dirname(_AQUI), "telemetry"))
            import ana_incremental
            return ana_incremental._cli([a for a in sys.argv[1:] if a != "--telemetria-ana"])
        except Exception as e:
            print("Telemetria ANA indisponível: %s" % e)
            return 1

    # Modo BENCHMARK (§9/§29): mede o OSRM local × público e sai (evidência do ganho).
    if "--benchmark" in sys.argv:
        try:
            from engines import benchmark
            conf = cfg.carregar_config_usuario() or {}
            url_local = (conf.get("osrm") or {}).get("url") or "http://localhost:5000"
            # [] (não None) → o benchmark usa seu padrão (local × público) sem reparsear o
            # argv do launcher, o que dispararia SystemExit(2) não capturável.
            return benchmark.main(["--url", url_local, "--rotulo", "OSRM configurado"]
                                  if "--local" in sys.argv else [])
        except Exception as e:
            print("Falha ao rodar o benchmark: %s" % e)
            return 1

    # Modo TELEMETRIA (§42): imprime o resumo do perfil de execução local e sai.
    if "--telemetria" in sys.argv:
        try:
            sys.path.insert(0, os.path.join(os.path.dirname(_AQUI), "telemetry"))
            import exec_profile
            return exec_profile._cli(["resumo"])
        except Exception as e:
            print("Perfil de execução indisponível: %s" % e)
            return 1

    # GUARDA DE OPÇÃO DESCONHECIDA: nenhum modo CLI reconheceu o argumento e chegamos à abertura
    # da JANELA. Se ainda há alguma flag (modo digitado errado ou flag auxiliar solta), avisa e sai
    # em vez de subir o app inteiro silenciosamente — o usuário veria "nada acontecer". O exe é de
    # janela (console oculto), então mostra também um diálogo nativo visível, além do print (CLI/dev).
    _soltas = _flags_nao_reconhecidas(sys.argv[1:])
    if _soltas:
        msg = ("Opção não reconhecida: %s\n\nVeja as opções disponíveis com:\n  OpenRotas.exe --help\n\n"
               "(Sem nenhuma opção, o OpenRotas abre a janela do aplicativo.)" % " ".join(_soltas))
        print(msg)
        _mostrar_erro_nativo("OpenRotas — opção não reconhecida", msg)
        return 2

    _t_inicio = time.perf_counter()
    log.info("OpenRotas Desktop iniciando. Config: %s", cfg.resumo_config())

    # [MOTOR LOCAL - Etapa 3] Garante um OSRM local (detecta/sobe/valida) conforme a config e
    # injeta a URL dele como OSRM_URL — assim o MESMO cliente de rotas da app usa o motor local.
    # Defensivo: qualquer falha → mantém o OSRM_URL atual/público (zero regressão).
    motor = None
    try:
        import engines.osrm_manager as osrm  # desktop/engines (mesmo diretório-pai no path)
        _conf = cfg.carregar_config_usuario()
        _osrm_cfg = dict(_conf.get("osrm") or {})
        # TURNKEY/AUTO-LIGA: se o mapa do Brasil JÁ está na máquina (perfil do usuário ou embarcado)
        # mas o modo ainda está 'off'/vazio (padrão do desktop.json recém-criado), LIGA o roteamento
        # local AUTOMATICAMENTE já NESTA sessão — sem o usuário abrir a Central de Dados nem
        # reiniciar. Sem isto, um mapa baixado ficava ocioso e as rotas iam para o OSRM público
        # (lento). Só promove se um grafo estiver presente; senão mantém 'off' (cai no público).
        _modo_atual = str(_osrm_cfg.get("mode", "")).lower().strip()
        _modo_efetivo = osrm.autoligar_se_tem_grafo(_modo_atual, paths["data_local"],
                                                    cfg.app_root() / "data_local")
        if _modo_efetivo != _modo_atual:
            _osrm_cfg["mode"] = _modo_efetivo
            log.info("[OSRM] mapa presente e modo estava '%s' → ativando roteamento local (%s) "
                     "automaticamente nesta sessão.", _modo_atual or "vazio", _modo_efetivo)
        # [GRAFO COMO PRODUTO] Nos modos que SERVEM o grafo localmente (nativo embarcado 'local',
        # 'auto' ou 'docker'), garante o grafo do Brasil na máquina (usa o já instalado; senão baixa
        # uma vez de graph_url para o perfil do usuário). Injeta o caminho resolvido em graph_path.
        # Sem url / modo que não serve → no-op (cai no público). Defensivo.
        if str(_osrm_cfg.get("mode", "")).lower() in ("docker", "local", "auto"):
            try:
                # 1º: grafo EMBUTIDO no bundle (instalador com embed_graph) em app_root/data_local.
                if not _osrm_cfg.get("graph_path"):
                    _dl_app = cfg.app_root() / "data_local"
                    # Aceita o arquivo-base avulso OU a família '<base>.osrm.*' (OSRM 5.x MLD).
                    _emb = osrm._base_osrm_em(_dl_app) if _dl_app.exists() else None
                    if _emb is not None:
                        _osrm_cfg["graph_path"] = str(_emb)
                        log.info("[OSRM] grafo embutido no bundle: %s", _emb)
                # 2º: senão, usa/baixa para o perfil do usuário (auto-provisionamento). TURNKEY:
                # se não houver graph_url na config, cai no padrão (Release oficial) para o
                # download funcionar sem o usuário ter de preencher URL.
                if not str(_osrm_cfg.get("graph_url", "") or "").strip():
                    _osrm_cfg["graph_url"] = cfg.resolver_graph_url(_conf)
                _gp = osrm.garantir_grafo(_osrm_cfg, paths["data_local"])
                if _gp:
                    _osrm_cfg["graph_path"] = _gp
            except Exception:
                log.warning("[OSRM] provisionamento do grafo falhou; seguindo.", exc_info=True)
        motor = osrm.resolver(_osrm_cfg, osrm_url_legado=_conf.get("OSRM_URL", "") or "")
        if motor.url:
            os.environ["OSRM_URL"] = motor.url   # preparar_secrets_e_env (abaixo) grava no secrets.toml
        log.info("[OSRM] modo=%s ativo=%s url=%s (%s)", motor.modo, motor.ativo, motor.url, motor.detalhe)
    except Exception:
        log.warning("[OSRM] gerenciamento do motor local falhou; usando OSRM público.", exc_info=True)

    # [OFFLINE - Etapa 4] Sinaliza modo offline por ENV (desktop-only; o app não é alterado).
    # Offline real = motor local + bases embarcadas (geocodificação/hidro já são locais); o
    # scraper do Google simplesmente falha e o fluxo cai no motor local, como já trata hoje.
    # [LOGIN LOCAL] Em modo offline OU login local explícito, liga o bypass de login do portão
    # de auth (OPENROTAS_DESKTOP_LOCAL) — opt-in; sem internet não há como validar no Supabase.
    try:
        _conf_off = cfg.carregar_config_usuario() or {}
        _offline = bool(_conf_off.get("offline"))
        _login_local = bool(_conf_off.get("local_login")) or _offline
        if _offline:
            os.environ["OPENROTAS_OFFLINE"] = "1"
            log.info("[OFFLINE] modo offline sinalizado (OPENROTAS_OFFLINE=1).")
        if _login_local:
            os.environ["OPENROTAS_DESKTOP_LOCAL"] = "1"
            log.info("[LOGIN LOCAL] bypass de login local ligado (OPENROTAS_DESKTOP_LOCAL=1).")
    except Exception:
        pass

    # [LOGIN SOCIAL NO DESKTOP] O retorno do OAuth (Google/Microsoft) precisa voltar PARA a janela
    # do app, que roda em http://127.0.0.1:PORTA. Se o usuário não definiu um APP_URL próprio,
    # usamos a URL local como redirect_to — assim o ?code= cai de volta na janela e a sessão é
    # concluída aqui. (Requer que http://127.0.0.1:PORTA esteja nas "Redirect URLs" do Supabase.)
    try:
        _conf_app = cfg.carregar_config_usuario() or {}
        if not str(_conf_app.get("APP_URL", "") or "").strip() and not os.environ.get("APP_URL"):
            os.environ["APP_URL"] = "http://127.0.0.1:%s" % cfg.PORTA_LOCAL
            log.info("[AUTH] APP_URL do desktop = %s (retorno do OAuth na janela).", os.environ["APP_URL"])
    except Exception:
        pass

    import atexit
    if motor is not None:
        atexit.register(lambda: __import__("engines.osrm_manager", fromlist=["encerrar"]).encerrar(motor))

    # O motor LOCAL (nativo/Docker) resolvido e NO AR tem prioridade no secrets.toml sobre o OSRM_URL
    # remoto da config embutida — assim o app embarcado usa o motor que de fato está servindo (e, offline,
    # não cai na linha reta por tentar um OSRM remoto morto). Se não há motor local no ar, passa None e o
    # secrets.toml segue o OSRM_URL da config (dedicado/público), como antes.
    _osrm_override = motor.url if (motor is not None and getattr(motor, "ativo", False)
                                   and getattr(motor, "url", None)) else None
    env = cfg.preparar_secrets_e_env(paths, osrm_url_override=_osrm_override)

    host, porta = "127.0.0.1", cfg.PORTA_LOCAL
    servidor = None
    if _porta_aberta(host, porta):
        log.info("Já havia algo na porta %s — reaproveitando (app já aberto?).", porta)
    else:
        # Sobe o Streamlit num PROCESSO separado (main thread dele → sem erro de signal).
        servidor = _subir_servidor_em_processo(env, paths)
        if servidor is None:
            _mostrar_erro_nativo(
                "OpenRotas — falha ao iniciar",
                "Não foi possível iniciar o motor do aplicativo.\n\n"
                "Veja o log em:\n%s" % paths["logs"])
            return 2
        if not _esperar_porta(host, porta):
            # O servidor morreu ou demorou demais — mostra a CAUSA (tail do log), não um
            # navegador morto.
            try:
                servidor.terminate()
            except Exception:
                pass
            cauda = _tail_arquivo(paths["logs"] / "streamlit-server.log", 25)
            log.error("Streamlit não respondeu a tempo na porta %s.\n%s", porta, cauda)
            _mostrar_erro_nativo(
                "OpenRotas — o motor não subiu",
                "O aplicativo não conseguiu iniciar o motor interno a tempo.\n\n"
                "Detalhes técnicos (últimas linhas do log):\n\n%s\n\n"
                "Log completo em:\n%s" % (cauda or "(sem detalhes)", paths["logs"]))
            return 2

    # Encerra o servidor ao sair, aconteça o que acontecer (fechar a janela, erro, etc.).
    import atexit as _atexit
    if servidor is not None:
        _atexit.register(lambda: _encerrar_servidor(servidor))

    url = "http://%s:%s" % (host, porta)
    log.info("App no ar em %s", url)

    # Perfil de execução (§42): tempo até o app ficar pronto + modo do motor. Alimenta o
    # resumo do Diagnóstico com dados reais de uso. Best-effort, nunca quebra.
    try:
        _hw = cfg.detectar_hardware()
        _tel("app_pronto", ms=round((time.perf_counter() - _t_inicio) * 1000.0, 1), ok=True,
             motor=(motor.modo if motor is not None else "off"),
             motor_ativo=bool(motor.ativo) if motor is not None else False,
             perfil=_hw.get("perfil"))
    except Exception:
        pass

    abriu, motivo = _abrir_janela(url)
    if not abriu:
        # Janela nativa indisponível: avisa de forma VISÍVEL (o usuário quer uma janela, não um
        # navegador) e, como último recurso, abre no navegador para não deixar o trabalho travado.
        log.warning("Janela nativa indisponível (%s) — recorrendo ao navegador.", motivo)
        _mostrar_erro_nativo(
            "OpenRotas — janela nativa indisponível",
            "Não foi possível abrir a janela nativa do aplicativo "
            "(%s).\n\nO OpenRotas vai abrir no seu navegador como alternativa.\n\n"
            "Se isso se repetir, instale o 'Microsoft Edge WebView2 Runtime' (o instalador "
            "tenta instalá-lo automaticamente) e abra o app novamente." % motivo)
        import webbrowser
        webbrowser.open(url)
        # Sem janela nativa: mantém o processo vivo enquanto o servidor roda.
        print("OpenRotas rodando em", url, "— feche esta janela para encerrar.")
        try:
            while True:
                if servidor is not None and servidor.poll() is not None:
                    break      # o servidor morreu — não há mais o que manter vivo
                time.sleep(2)
        except KeyboardInterrupt:
            pass
    _encerrar_servidor(servidor)
    return 0


if __name__ == "__main__":
    # Proteção padrão para apps congelados que possam usar multiprocessing — evita que um
    # processo-filho acidental reexecute o programa inteiro (recursão). Inócuo fora do bundle.
    try:
        import multiprocessing
        multiprocessing.freeze_support()
    except Exception:
        pass
    raise SystemExit(main())
