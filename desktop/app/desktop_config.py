# -*- coding: utf-8 -*-
"""OpenRotas Desktop — camada de CONFIGURAÇÃO (isolada da aplicação web).

Este módulo NÃO altera a aplicação web. Ele apenas PREPARA o ambiente local para que o
MESMO `streamlit_app.py` rode como um software de desktop, ativando as vantagens que só
existem na máquina do usuário — sem tocar numa linha do app web. A estratégia é usar os
pontos de extensão que a app JÁ lê (st.secrets / variáveis de ambiente), de modo que:

  • OSRM_URL  → aponta para um motor de rotas LOCAL (opcional), e a melhoria já no código
                (fast-fail do scraper quando há motor confiável) acelera o lote sozinha;
  • cache     → vai para um diretório PERSISTENTE no perfil do usuário (sobrevive a tudo);
  • workers   → a app já dimensiona pelos núcleos da CPU (num PC bom, usa mais naturalmente);
  • segredos  → Supabase (URL+anon) injetados via secrets.toml local, para o login funcionar.

Decisão de arquitetura (ver desktop/README.md): a edição desktop REUTILIZA a aplicação web
inteira (zero perda de funcionalidade) e a embrulha numa janela nativa — em vez de reescrever
a UI, o que arriscaria perder recursos. As vantagens locais entram por configuração.

Puro e defensivo: nunca levanta de propósito; em erro, degrada para padrões seguros.
"""
from __future__ import annotations

import os
import sys
import json
import logging
from pathlib import Path

logger = logging.getLogger("openrotas.desktop.config")

APP_NAME = "OpenRotas"
# Versão da edição desktop — FONTE ÚNICA DA VERDADE (§19). O instalador (openrotas.iss) e o
# verificador de atualizações (app_update.py) leem/casam com este valor.
APP_VERSION = "0.2.0"
# Porta local do servidor Streamlit embutido (alta, improvável de colidir).
PORTA_LOCAL = int(os.environ.get("OPENROTAS_PORT", "8537"))

# ---------------------------------------------------------------------------
# Repositório/Release do grafo OSRM do Brasil — fonte TURNKEY do "mapa de rotas"
# completo (§12/§32). O instalador fica leve (sem o grafo de vários GB embutido);
# o próprio software baixa o grafo UMA VEZ, direto para a pasta de dados do
# usuário, por um clique na Central de Dados ou por --provisionar-grafo. Assim o
# usuário tem TODO O BRASIL sem precisar editar config nem achar URL nenhuma.
# Sobrescrevíveis por ambiente (fork/mirror).
REPO = os.environ.get("OPENROTAS_REPO", "lucascardosolccr/OpenRotas")
GRAFO_RELEASE_TAG = os.environ.get("OPENROTAS_GRAFO_TAG", "osrm-brasil-latest")


def url_grafo_padrao() -> str:
    """URL PADRÃO do grafo OSRM do Brasil (1ª parte). O grafo é publicado em PARTES
    (brazil-osrm-mld.tar.gz.partNN) numa Release do GitHub; apontar para '…part00' basta —
    o provisionador detecta e baixa as demais, concatena e extrai. É o default turnkey quando
    a config do usuário não traz um graph_url próprio."""
    return ("https://github.com/%s/releases/download/%s/brazil-osrm-mld.tar.gz.part00"
            % (REPO, GRAFO_RELEASE_TAG))


def resolver_graph_url(conf: dict | None = None) -> str:
    """graph_url EFETIVO: o configurado em osrm.graph_url (se o usuário preencheu) tem
    prioridade; senão cai no padrão turnkey (url_grafo_padrao). Nunca levanta."""
    try:
        oc = dict((conf or carregar_config_usuario()).get("osrm") or {})
        u = str(oc.get("graph_url", "") or "").strip()
        return u or url_grafo_padrao()
    except Exception:
        return url_grafo_padrao()


# ---------------------------------------------------------------------------
# Localização de arquivos — funciona tanto em DEV (rodando do repositório) quanto
# EMPACOTADO (PyInstaller onedir, onde os recursos ficam ao lado do executável).
# ---------------------------------------------------------------------------
def app_root() -> Path:
    """Raiz onde vive o streamlit_app.py e as bases. Em DEV = raiz do repositório
    (dois níveis acima de desktop/app/). Empacotado = pasta do bundle (sys._MEIPASS
    para onefile, ou o diretório do executável para onedir)."""
    # PyInstaller define sys.frozen e, no onefile, sys._MEIPASS.
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", None) or os.path.dirname(sys.executable)
        return Path(base)
    # DEV: .../OpenRotas/desktop/app/desktop_config.py → raiz do repo
    return Path(__file__).resolve().parents[2]


def user_data_dir() -> Path:
    """Diretório PERSISTENTE de dados do usuário (cache/logs/config), fora da pasta de
    instalação — assim uma atualização do app NÃO apaga cache nem configurações (§19).
    Windows: %LOCALAPPDATA%\\OpenRotas ; demais: ~/.local/share/OpenRotas."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    d = Path(base) / APP_NAME
    return d


def ensure_user_dirs() -> dict:
    """Cria (idempotente) a árvore persistente do usuário e devolve os caminhos."""
    base = user_data_dir()
    paths = {
        "base": base,
        "cache": base / "cache",
        "logs": base / "logs",
        "config": base / "config",
        "exports": base / "exports",
        "data_local": base / "data_local",   # grafos/mapas grandes instalados à parte (§19/§32)
    }
    for p in paths.values():
        try:
            p.mkdir(parents=True, exist_ok=True)
        except Exception:
            logger.warning("Não foi possível criar %s", p, exc_info=True)
    return paths


# ---------------------------------------------------------------------------
# Hardware — dimensionamento automático (§24/§25). Sem exigir psutil (fallback nativo).
# ---------------------------------------------------------------------------
def detectar_hardware() -> dict:
    cpus = os.cpu_count() or 4
    ram_gb = _ram_total_gb()
    # Perfil automático: PC robusto → performance; modesto → equilibrado.
    if ram_gb and ram_gb >= 16 and cpus >= 8:
        perfil = "performance"
    elif ram_gb and ram_gb >= 8:
        perfil = "equilibrado"
    else:
        perfil = "economico"
    return {"cpus": cpus, "ram_gb": ram_gb, "perfil": perfil}


def _ram_total_gb():
    # 1) psutil se disponível (mais preciso/portável)
    try:
        import psutil  # type: ignore
        return round(psutil.virtual_memory().total / (1024 ** 3), 1)
    except Exception:
        pass
    # 2) Windows nativo
    if os.name == "nt":
        try:
            import ctypes
            class _MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            ms = _MS(); ms.dwLength = ctypes.sizeof(_MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
            return round(ms.ullTotalPhys / (1024 ** 3), 1)
        except Exception:
            return None
    # 3) POSIX
    try:
        return round((os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")) / (1024 ** 3), 1)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Config local do usuário (desktop.json) — OSRM_URL, Supabase, modo offline…
# ---------------------------------------------------------------------------
def _caminho_exemplo_config() -> Path | None:
    """Localiza o desktop.example.json embarcado (dev ou empacotado). None se não achar."""
    candidatos = [
        Path(__file__).resolve().parents[1] / "config" / "desktop.example.json",   # dev: desktop/config/
        app_root() / "config" / "desktop.example.json",                            # empacotado ({app}/config)
        app_root() / "desktop" / "config" / "desktop.example.json",
    ]
    for c in candidatos:
        try:
            if c.exists():
                return c
        except Exception:
            pass
    return None


def bootstrap_config_usuario() -> Path | None:
    """1º uso: se não houver <user_data>/config/desktop.json, cria um a partir do exemplo
    embarcado (um TEMPLATE com placeholders para o usuário preencher). Devolve o caminho se
    CRIOU agora; None se já existia ou não foi possível. Nunca levanta."""
    try:
        destino = user_data_dir() / "config" / "desktop.json"
        if destino.exists():
            return None
        exemplo = _caminho_exemplo_config()
        if not exemplo:
            return None
        destino.parent.mkdir(parents=True, exist_ok=True)
        import shutil
        shutil.copyfile(str(exemplo), str(destino))
        logger.info("desktop.json criado a partir do exemplo em %s (preencha as chaves).", destino)
        return destino
    except Exception:
        logger.warning("Não foi possível criar o desktop.json inicial.", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# CONFIGURAÇÃO PADRÃO EMBUTIDA (instalador turnkey) — §19/§42
# ---------------------------------------------------------------------------
# Para distribuir o app já configurado (ex.: SUPABASE_URL/ANON_KEY) sem o usuário
# final mexer em arquivo, o build injeta essas chaves num pequeno blob OFUSCADO
# (config/_config_padrao.ork), gerado no CI a partir de SECRETS do GitHub —
# NUNCA do código-fonte. Honestidade de segurança: a chave anon/publishable é
# PÚBLICA por natureza (vai para todo cliente) e a proteção real é o RLS do
# Supabase; a ofuscação só evita texto puro no disco — não é "inquebrável", e a
# service_role JAMAIS é embutida. Valores que o usuário põe no desktop.json
# SEMPRE têm prioridade sobre os embutidos.
import base64 as _base64
import hashlib as _hashlib

_OFUSCA_SALT = b"OpenRotas-Desktop-config-v1"   # não é segredo: só embaralha o blob


def _desofuscar(blob: bytes) -> str:
    raw = _base64.b64decode(blob)
    chave = _hashlib.sha256(_OFUSCA_SALT).digest()
    return bytes(b ^ chave[i % len(chave)] for i, b in enumerate(raw)).decode("utf-8")


def _eh_placeholder(v) -> bool:
    """True se o valor é vazio ou um PLACEHOLDER do desktop.example.json (p.ex.
    'https://SEUPROJETO...', 'eyJ...SUA_CHAVE') — nesse caso cai no embutido."""
    if not isinstance(v, str):
        return v in (None, "")
    s = v.strip()
    return (not s) or ("SEUPROJETO" in s) or ("SUA_CHAVE" in s) or ("COLE_AQUI" in s)


def _defaults_embutidos() -> dict:
    """Lê o blob embutido (config/_config_padrao.ork) ao lado do app e devolve o dict de
    padrões. {} se não existir (build sem turnkey) ou inválido. Nunca levanta."""
    candidatos = [
        app_root() / "config" / "_config_padrao.ork",                 # empacotado ({app}/config)
        Path(__file__).resolve().parents[1] / "config" / "_config_padrao.ork",  # dev
    ]
    for c in candidatos:
        try:
            if c.exists():
                return json.loads(_desofuscar(c.read_bytes()))
        except Exception:
            logger.warning("Config padrão embutida inválida — ignorando.", exc_info=True)
    return {}


def _mesclar_config(defaults: dict, usuario: dict) -> dict:
    """Mescla defaults embutidos + config do usuário. O usuário vence, EXCETO quando o valor
    dele é vazio/placeholder (aí mantém o embutido). Dicts aninhados (ex.: osrm) são mesclados
    raso. Puro; nunca levanta."""
    try:
        eff = dict(defaults or {})
        for k, v in (usuario or {}).items():
            if isinstance(v, dict) and isinstance(eff.get(k), dict):
                _sub = dict(eff[k]); _sub.update({kk: vv for kk, vv in v.items() if not _eh_placeholder(vv)})
                eff[k] = _sub
            elif _eh_placeholder(v):
                continue  # mantém o embutido
            else:
                eff[k] = v
        return eff
    except Exception:
        return dict(usuario or {}) or dict(defaults or {})


def carregar_config_usuario() -> dict:
    """Config EFETIVA: defaults embutidos (instalador turnkey) + <user_data>/config/desktop.json,
    com o que o usuário preencheu tendo prioridade (placeholders são ignorados). Nunca levanta —
    devolve os embutidos (ou {}) se o desktop.json não existir/for inválido."""
    cfg_path = user_data_dir() / "config" / "desktop.json"
    usuario = {}
    try:
        if cfg_path.exists():
            usuario = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        logger.warning("desktop.json inválido — usando padrões.", exc_info=True)
    return _mesclar_config(_defaults_embutidos(), usuario)


def preparar_secrets_e_env(paths: dict, osrm_url_override: str | None = None) -> dict:
    """Escreve um .streamlit/secrets.toml LOCAL (ao lado do app) a partir da config do
    usuário, e devolve o dicionário de variáveis de ambiente para o processo do Streamlit.

    NÃO toca no app web: apenas popula st.secrets (SUPABASE_*, OSRM_URL…) que a app já lê.
    Segredos ficam no perfil do usuário, nunca commitados (§42).

    `osrm_url_override`: a URL do motor OSRM que o launcher JÁ resolveu e validou (no ar) nesta
    sessão — tipicamente o motor LOCAL (nativo/Docker) auto-iniciado. Tem PRIORIDADE sobre o
    OSRM_URL da config embutida/usuário, porque é o motor que de fato está servindo agora. Sem ele
    (motor local indisponível), cai no OSRM_URL da config (dedicado/público), como antes. Isto corrige
    o 'split-brain' em que o launcher subia o motor local mas o app embarcado lia o OSRM remoto da
    config do secrets.toml — e, offline, o remoto morto fazia a rota cair na linha reta (resultado
    muito diferente do web)."""
    cfg = carregar_config_usuario()
    # 1) secrets.toml ao lado do streamlit_app.py (onde o Streamlit procura).
    linhas = []
    for chave in ("SUPABASE_URL", "SUPABASE_ANON_KEY", "OSRM_URL", "VALHALLA_URL",
                  "GRAPHHOPPER_URL", "ORS_API_KEY", "GRAPHHOPPER_API_KEY", "GOOGLE_MAPS_API_KEY", "APP_URL"):
        if chave == "OSRM_URL" and osrm_url_override:
            val = osrm_url_override            # motor resolvido/no ar (local) — prioridade sobre a config
        else:
            val = cfg.get(chave) or os.environ.get(chave)
        if val:
            linhas.append('%s = "%s"' % (chave, str(val).replace('"', '\\"')))
    try:
        st_dir = app_root() / ".streamlit"
        st_dir.mkdir(parents=True, exist_ok=True)
        secrets_path = st_dir / "secrets.toml"
        # Só sobrescreve se temos algo a escrever OU se não existe ainda (não apaga um
        # secrets.toml que o usuário tenha editado à mão com nada).
        if linhas:
            secrets_path.write_text("\n".join(linhas) + "\n", encoding="utf-8")
    except Exception:
        logger.warning("Não foi possível preparar secrets.toml local.", exc_info=True)

    # 2) Variáveis de ambiente do processo Streamlit (headless, local, sem telemetria).
    env = dict(os.environ)
    env.update({
        "STREAMLIT_SERVER_PORT": str(PORTA_LOCAL),
        "STREAMLIT_SERVER_ADDRESS": "127.0.0.1",
        "STREAMLIT_SERVER_HEADLESS": "true",
        "STREAMLIT_BROWSER_GATHER_USAGE_STATS": "false",
        "STREAMLIT_GLOBAL_DEVELOPMENT_MODE": "false",
        # Cache persistente do app (diskcache) apontado para o perfil do usuário.
        "OPENROTAS_CACHE_DIR": str(paths["cache"]),
        "OPENROTAS_DESKTOP": "1",  # sinalizador para futuros ajustes opt-in (ver README/roadmap)
    })
    return env


def perfil_desempenho(hw: dict | None = None) -> dict:
    """[Etapa 5 / §24/§25] Recomenda parâmetros de desempenho a partir do hardware, SEM impor
    complexidade ao usuário (modo automático). Nota honesta: a aplicação já dimensiona os workers
    de rota pelos núcleos da CPU (min(32, max(8, CPU*4))) e usa disco local persistente — então,
    rodando localmente, o paralelismo já escala sozinho. Este perfil é informativo (mostrado no
    diagnóstico) e base para ajustes opt-in futuros, sem tocar na app web (§1)."""
    hw = hw or detectar_hardware()
    cpus = hw.get("cpus") or 4
    ram = hw.get("ram_gb") or 8
    workers = min(32, max(8, cpus * 4))                  # espelha a fórmula já usada pela app
    cache_mb = int(min(4096, max(512, (ram or 8) * 128)))  # ~1/8 da RAM, entre 512 MB e 4 GB
    return {
        "modo": hw.get("perfil", "equilibrado"),
        "workers_rota": workers,
        "cache_mb_sugerido": cache_mb,
        "observacao": "a app já escala workers pela CPU automaticamente ao rodar local",
    }


def validar_config(conf: dict | None = None) -> list:
    """Valida a config do usuário e devolve avisos ACIONÁVEIS (nível, mensagem) para o
    diagnóstico/Central de Recursos. Pura: não toca em rede nem em Docker. Nunca levanta.
    Níveis: 'erro' (impede algo importante), 'aviso' (degrada), 'info' (dica)."""
    try:
        conf = conf if conf is not None else carregar_config_usuario()
    except Exception:
        conf = {}
    avisos = []
    offline = bool(conf.get("offline"))
    login_local = bool(conf.get("local_login")) or offline
    # Supabase (login na nuvem) — só é problema se NÃO for login local/offline.
    if not login_local:
        if not str(conf.get("SUPABASE_URL", "")).strip() or not str(conf.get("SUPABASE_ANON_KEY", "")).strip():
            avisos.append(("aviso", "SUPABASE_URL/SUPABASE_ANON_KEY ausentes: o login na nuvem não vai "
                                    "funcionar. Preencha-os ou use local_login=true para login local."))
    # Nunca a service_role no cliente (regra de segurança do projeto).
    chave = str(conf.get("SUPABASE_ANON_KEY", ""))
    if "service_role" in chave or "service_role" in str(conf.get("SUPABASE_SERVICE_KEY", "")):
        avisos.append(("erro", "Detectada possível service_role key na config. Use SOMENTE a anon key "
                               "pública no cliente (a segurança depende do RLS). Remova a service_role."))
    # Motor de rotas local.
    osrm = conf.get("osrm") or {}
    modo = str(osrm.get("mode", "")).lower().strip()
    tem_fonte_grafo = bool(str(osrm.get("graph_url", "")).strip() or str(osrm.get("graph_path", "")).strip())
    if modo == "docker" and not tem_fonte_grafo:
        avisos.append(("aviso", "osrm.mode='docker' sem graph_url/graph_path: nada a servir localmente; "
                                "o app cairá no OSRM público. Aponte graph_url para o grafo (Release)."))
    if modo in ("off", "", "none") and str(osrm.get("graph_url", "")).strip():
        avisos.append(("info", "graph_url está preenchido mas osrm.mode='off' (usa OSRM público). "
                               "Mude para 'docker' para servir o grafo local/offline."))
    if offline and modo in ("off", "", "none"):
        avisos.append(("aviso", "offline=true mas sem motor de rotas local (osrm.mode='off'): o "
                                "roteamento não funcionará sem internet. Configure osrm.mode='docker'."))
    return avisos


def resumo_config() -> dict:
    """Snapshot legível para log/diagnóstico de inicialização."""
    hw = detectar_hardware()
    cfg = carregar_config_usuario()
    return {
        "app_root": str(app_root()),
        "user_data": str(user_data_dir()),
        "porta": PORTA_LOCAL,
        "hardware": hw,
        "osrm_local": bool(cfg.get("OSRM_URL")),
        "offline": bool(cfg.get("offline")),
    }
