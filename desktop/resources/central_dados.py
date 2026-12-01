# -*- coding: utf-8 -*-
"""OpenRotas Desktop — CENTRAL DE DADOS (janela nativa) — §12/§17/§32.

A OPÇÃO DENTRO DO SOFTWARE para baixar e instalar, com UM CLIQUE, TODO o conteúdo pesado que não
cabe no instalador — hoje o grafo rodoviário OSRM do Brasil (vários GB) — direto para a pasta de
dados que a aplicação usa. Também repara/atualiza as bases e abre a pasta de dados.

É um INVÓLUCRO FINO sobre `provisionamento.py` (onde mora toda a lógica, testada): aqui só há
Tkinter (biblioteca-padrão do Python, empacotada pelo PyInstaller — sem dependência nova). O
download roda numa THREAD; o progresso chega à UI por uma fila consumida via `after` (sem travar
a janela). Defensivo de ponta a ponta: se não houver Tkinter/display, cai para a versão de texto
(CLI) sem quebrar.

Abre por: OpenRotas.exe --central   (atalho "OpenRotas — Central de Dados" no menu Iniciar)."""
from __future__ import annotations

import os
import sys
import queue
import logging
import threading
from pathlib import Path

_AQUI = Path(__file__).resolve().parent
for _p in (_AQUI, _AQUI.parent / "app", _AQUI.parent, _AQUI.parent / "data_local", _AQUI.parent / "engines"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import provisionamento as prov  # noqa: E402

logger = logging.getLogger("openrotas.desktop.central")


def _tkinter_disponivel() -> bool:
    """Há Tkinter E uma sessão gráfica utilizável? (No CI/headless, não.)"""
    if os.name == "posix" and sys.platform != "darwin" and not os.environ.get("DISPLAY"):
        return False
    try:
        import tkinter  # noqa: F401
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Fallback de TEXTO (sem GUI): mostra o inventário e baixa o grafo pela linha
# de comando, com progresso textual. Usado em headless ou se o Tk faltar.
# ---------------------------------------------------------------------------
def _resumo_texto() -> str:
    inv = prov.inventario()
    linhas = ["OpenRotas — Central de Dados (modo texto)", "=" * 48,
              "Pasta de dados: %s" % inv.get("pasta_dados", "?")]
    r = inv.get("resumo") or {}
    linhas.append("Recursos: %s instalados de %s." % (r.get("instalados", "?"), r.get("total", "?")))
    if r.get("faltam_obrigatorios"):
        linhas.append("  faltam (obrigatórios): %s" % ", ".join(r["faltam_obrigatorios"]))
    linhas.append("Grafo do Brasil (roteamento): %s"
                  % ("instalado ✓" if inv.get("grafo_instalado") else "AUSENTE (baixável, ~6,7 GB)"))
    return "\n".join(linhas)


def _executar_texto(baixar: bool) -> int:
    print(_resumo_texto())
    if not baixar:
        print("\nUse --central --baixar para baixar o grafo do Brasil agora (download único).")
        return 0
    if prov.grafo_instalado():
        print("\nO grafo do Brasil já está instalado. Nada a baixar.")
        return 0
    print("\nBaixando o grafo do Brasil (vários GB — download único)...")
    estado = {"ultimo": -1}

    def _prog(ev):
        if ev.get("fase") == "baixando":
            mb = int((ev.get("bytes") or 0) / (1024 * 1024))
            if mb - estado["ultimo"] >= 200:            # imprime a cada ~200 MB
                estado["ultimo"] = mb
                print("  baixado: %s" % prov.humano_bytes(ev.get("bytes") or 0))
        elif ev.get("fase") == "extraindo":
            print("  extraindo o pacote...")

    r = prov.baixar_grafo(progresso=_prog)
    print("  %s" % ("OK: %s" % r["caminho"] if r["ok"] else "falha: %s" % r["detalhe"]))
    return 0 if r["ok"] else 1


# ---------------------------------------------------------------------------
# GUI (Tkinter). Mantida pequena e defensiva; toda a lógica vem de provisionamento.
# ---------------------------------------------------------------------------
class _App:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk = tk, ttk
        self.root = root
        self.fila: "queue.Queue" = queue.Queue()
        self._ocupado = False
        self._ultimo_erro_grafo = ""     # motivo real da última falha de download (fase 'erro')
        self._auto_ativado = False       # garante a auto-ativação do roteamento só uma vez
        root.title("OpenRotas — Central de Dados")
        root.geometry("720x720")
        root.minsize(600, 560)

        # Identidade visual da marca (tema compartilhado) — só estilo, nenhum handler muda. No-op
        # defensivo se o módulo de tema não estiver presente.
        try:
            from resources import tema as _tema
        except Exception:
            try:
                import tema as _tema
            except Exception:
                _tema = None
        if _tema is not None:
            try:
                _tema.aplicar_tema_tk(root)
            except Exception:
                pass

        try:
            import desktop_config as _dc
            _ver = getattr(_dc, "APP_VERSION", "?")
        except Exception:
            _ver = "?"

        # ------------------------------------------------------------------ cabeçalho
        cab = ttk.Frame(root)
        cab.pack(fill="x", padx=16, pady=(12, 4))
        ttk.Label(cab, text="Central de Dados", font=("Segoe UI", 16, "bold")).pack(anchor="w")
        ttk.Label(cab, text="Baixe, instale e verifique todo o conteúdo do Brasil — direto na pasta do app.",
                  foreground="#5b6676").pack(anchor="w")
        ttk.Label(cab, text="versão %s" % _ver, foreground="#8a93a0", font=("Segoe UI", 8)).pack(anchor="w")
        # Aviso de atualização (aparece só quando há versão nova publicada).
        self.linha_update = ttk.Frame(cab)
        self.linha_update.pack(anchor="w", fill="x", pady=(2, 0))
        self.estado_update = ttk.Label(self.linha_update, text="", foreground="#1a7f4b")
        self.estado_update.pack(side="left")
        self.btn_update = ttk.Button(self.linha_update, text="Baixar atualização",
                                     command=self._on_baixar_update)   # exibido só quando há update
        self._update_url = ""
        self.resumo = ttk.Label(cab, text="", justify="left", foreground="#5b6676",
                                font=("Segoe UI", 9))
        self.resumo.pack(anchor="w", fill="x", pady=(4, 0))

        # ---------------------------------------------- rodapé FIXO (status + barra + fechar)
        # Empacotado ANTES das seções, no bottom, para ficar sempre visível mesmo com a janela
        # pequena; as seções ocupam o espaço restante acima.
        rodape = ttk.Frame(root)
        rodape.pack(side="bottom", fill="x", padx=16, pady=(4, 10))
        fechar_row = ttk.Frame(rodape)
        fechar_row.pack(fill="x", pady=(6, 0))
        ttk.Button(fechar_row, text="Fechar", command=root.destroy).pack(side="right")
        self.estado_perf = ttk.Label(rodape, text="", foreground="#5b6676", font=("Segoe UI", 8))
        self.estado_perf.pack(fill="x")
        self.status = ttk.Label(rodape, text="Pronto.", foreground="#5b6676")
        self.status.pack(fill="x")
        self.barra = ttk.Progressbar(rodape, mode="determinate", maximum=100)
        self.barra.pack(fill="x")

        # ---------------------------------------------------- helpers de seção/linha de botões
        def _secao(titulo, dica=""):
            fr = ttk.LabelFrame(root, text=titulo)
            fr.pack(fill="x", padx=16, pady=6)
            if dica:
                ttk.Label(fr, text=dica, foreground="#5b6676",
                          wraplength=660, justify="left").pack(anchor="w", padx=12, pady=(6, 0))
            return fr

        def _linha(parent):
            ln = ttk.Frame(parent)
            ln.pack(anchor="w", fill="x", padx=12, pady=(6, 8))
            return ln

        # ------------------------------------------------------------------ SEÇÃO: mapa de rotas
        grafo = _secao("Mapa de rotas do Brasil (roteamento local/offline)")
        self.estado_grafo = ttk.Label(grafo, text="", justify="left")
        self.estado_grafo.pack(anchor="w", padx=12, pady=(8, 2))
        self.estado_motor = ttk.Label(grafo, text="Motor de rotas: verificando…",
                                      justify="left", foreground="#5b6676")
        self.estado_motor.pack(anchor="w", padx=12, pady=(0, 2))
        lg = _linha(grafo)
        self.btn_baixar = ttk.Button(lg, text="Baixar o mapa do Brasil (~6,7 GB)",
                                     command=self._on_baixar_grafo)
        self.btn_baixar.pack(side="left")
        ttk.Button(lg, text="Testar motor de rotas", command=self._on_testar_motor).pack(side="left", padx=8)
        ttk.Label(grafo, text="Não baixou pelo app? Baixe as partes pelo navegador e importe a pasta:",
                  foreground="#5b6676").pack(anchor="w", padx=12)
        lg2 = _linha(grafo)
        ttk.Button(lg2, text="Abrir página de download",
                   command=self._on_abrir_pagina_download).pack(side="left")
        ttk.Button(lg2, text="Importar mapa de uma pasta…",
                   command=self._on_importar_local).pack(side="left", padx=8)
        ttk.Button(lg2, text="Ativar roteamento local",
                   command=self._on_ativar_local).pack(side="left")

        # ------------------------------------------------------------------ SEÇÃO: paridade com a web
        chave = _secao("Igualar o resultado da web (online)",
                       dica="Online, o Google Maps participa do consenso de rotas e costuma vencer muitos "
                            "pares — é o que faz o resultado bater com a aplicação web. Cole sua chave do "
                            "Google Maps para o desktop rotear igual à web quando houver internet.")
        lc = _linha(chave)
        ttk.Label(lc, text="Chave Google Maps:").pack(side="left")
        self.ent_chave_google = ttk.Entry(lc, width=44, show="•")
        self.ent_chave_google.pack(side="left", padx=6)
        ttk.Button(lc, text="Salvar chave", command=self._on_salvar_chave_google).pack(side="left")
        self.estado_chave = ttk.Label(chave, text="", justify="left", foreground="#5b6676")
        self.estado_chave.pack(anchor="w", padx=12, pady=(2, 2))

        # ------------------------------------------------------------------ SEÇÃO: bases nacionais
        bases = _secao("Bases nacionais do Brasil",
                       dica="Municípios, hidrografia, rodovias e demais camadas que alimentam a "
                            "geocodificação e a inteligência da rota.")
        lb = _linha(bases)
        ttk.Button(lb, text="Reparar/instalar bases nacionais",
                   command=self._on_reparar).pack(side="left")
        ttk.Button(lb, text="Verificar integridade das bases",
                   command=self._on_verificar_integridade).pack(side="left", padx=8)

        # ------------------------------------------------------------------ SEÇÃO: dossiê de rota
        dossie = _secao("Dossiê de Rota (origem → destino)")
        linha = ttk.Frame(dossie)
        linha.pack(fill="x", padx=12, pady=(8, 2))
        ttk.Label(linha, text="Origem:").pack(side="left")
        self.ent_origem = ttk.Entry(linha, width=22)
        self.ent_origem.insert(0, "São Paulo/SP")
        self.ent_origem.pack(side="left", padx=(4, 10))
        ttk.Label(linha, text="Destino:").pack(side="left")
        self.ent_destino = ttk.Entry(linha, width=22)
        self.ent_destino.insert(0, "Rio de Janeiro/RJ")
        self.ent_destino.pack(side="left", padx=4)
        ld = _linha(dossie)
        ttk.Button(ld, text="Gerar dossiê (HTML)", command=self._on_dossie).pack(side="left")
        ttk.Button(ld, text="Dossiê em lote (planilha)…",
                   command=self._on_dossie_lote).pack(side="left", padx=8)

        # ------------------------------------------------------------- SEÇÃO: análises avançadas
        ana = _secao("Análises avançadas (abrem no navegador)",
                     dica="Painéis e estudos gerados a partir das bases nacionais instaladas.")
        la1 = _linha(ana)
        ttk.Button(la1, text="Painel Executivo",
                   command=lambda: self._analise("Painel Executivo", prov.gerar_painel_executivo)).pack(side="left")
        ttk.Button(la1, text="Mapa de Cobertura",
                   command=lambda: self._analise("Mapa de Cobertura", prov.gerar_mapa_cobertura)).pack(side="left", padx=8)
        ttk.Button(la1, text="Conectividade Multimodal",
                   command=lambda: self._analise("Conectividade Multimodal",
                                                 prov.gerar_conectividade_multimodal)).pack(side="left")
        la2 = _linha(ana)
        ttk.Button(la2, text="Isócronas (alcance)…", command=self._on_isocronas).pack(side="left")
        ttk.Button(la2, text="Matriz origem↔destino…", command=self._on_matriz).pack(side="left", padx=8)
        ttk.Button(la2, text="Comparar rotas…", command=self._on_comparar).pack(side="left")
        la3 = _linha(ana)
        ttk.Button(la3, text="Centro ótimo…", command=self._on_centro).pack(side="left")

        # ------------------------------------------------------------- SEÇÃO: sistema / diagnóstico
        sis = _secao("Sistema, diagnóstico e pastas")
        ls1 = _linha(sis)
        ttk.Button(ls1, text="Diagnóstico completo", command=self._on_diagnostico).pack(side="left")
        ttk.Button(ls1, text="Saúde Nacional dos dados",
                   command=self._on_saude_nacional).pack(side="left", padx=8)
        ls2 = _linha(sis)
        ttk.Button(ls2, text="Abrir pasta de dados", command=self._on_abrir).pack(side="left")
        ttk.Button(ls2, text="Downloads",
                   command=lambda: self._on_abrir_pasta("downloads")).pack(side="left", padx=8)
        ttk.Button(ls2, text="Exports",
                   command=lambda: self._on_abrir_pasta("exports")).pack(side="left")
        ttk.Button(ls2, text="Logs",
                   command=lambda: self._on_abrir_pasta("logs")).pack(side="left", padx=8)

        self._atualizar_inventario()
        self.root.after(150, self._bombear_fila)

    # ---- helpers de UI ----
    def _set_status(self, txt, cor="#5b6676"):
        self.status.config(text=txt, foreground=cor)

    def _atualizar_inventario(self):
        inv = prov.inventario()
        r = inv.get("resumo") or {}
        self.resumo.config(text="Pasta de dados: %s\nRecursos: %s de %s instalados."
                           % (inv.get("pasta_dados", "?"), r.get("instalados", "?"), r.get("total", "?")))
        if inv.get("grafo_instalado"):
            # O mapa JÁ está na máquina → nada a baixar (botão desabilitado de propósito).
            self.btn_baixar.config(state="disabled")
            if not self._auto_ativado and not prov.roteamento_local_ativo():
                # TURNKEY/RECUPERAÇÃO: o grafo está presente mas o roteamento ficou 'off' (ex.: foi
                # extraído num clique que um bug antigo reportou como falha, então a ativação
                # automática nunca rodou). Liga sozinho — uma única vez — sem o usuário fazer nada.
                self._auto_ativado = True
                self.estado_grafo.config(text="Instalado ✓ — ligando o roteamento local…")
                threading.Thread(target=self._thread_ativar_auto, daemon=True).start()
            else:
                self.estado_grafo.config(
                    text="Instalado ✓ — roteamento local disponível (reabra o app para ativar).")
        else:
            self.estado_grafo.config(text="Ausente. Baixe uma vez para ter o Brasil inteiro offline.")
            self.btn_baixar.config(state=("disabled" if self._ocupado else "normal"))
        # Atualiza o status AO VIVO do motor de rotas (ping no 127.0.0.1) em segundo plano.
        threading.Thread(target=self._thread_status_motor, daemon=True).start()
        # Checa atualização do app e o desempenho local — ambos em segundo plano (podem fazer rede).
        threading.Thread(target=self._thread_update, daemon=True).start()
        threading.Thread(target=self._thread_perf, daemon=True).start()

    def _thread_update(self):
        try:
            u = prov.checar_atualizacao()
        except Exception as e:
            u = {"ha_atualizacao": False, "disponivel": False, "detalhe": "erro: %s" % e}
        self.fila.put(("update_status", u))

    def _thread_perf(self):
        try:
            p = prov.resumo_desempenho()
        except Exception as e:
            p = {"texto": "desempenho indisponível: %s" % e}
        self.fila.put(("perf_status", p))

    def _on_baixar_update(self):
        """Baixa a atualização DENTRO do app (para a pasta updates) com barra; ao terminar, abre a
        pasta. Se o download no app falhar, cai no navegador (robusto)."""
        if self._ocupado:
            return
        self._travar(True)
        self.barra.config(mode="indeterminate")
        self.barra.start(12)
        self._set_status("Baixando a atualização (pode levar alguns minutos)…")
        threading.Thread(target=self._thread_baixar_update, daemon=True).start()

    def _thread_baixar_update(self):
        try:
            r = prov.baixar_atualizacao()
        except Exception as e:
            r = {"ok": False, "detalhe": "erro: %s" % e}
        self.fila.put(("update_fim", r))

    def _on_diagnostico(self):
        """Abre uma janela com o autodiagnóstico completo (bases, offline, motor, desempenho)."""
        self._set_status("Gerando diagnóstico…")
        threading.Thread(target=self._thread_diagnostico, daemon=True).start()

    def _thread_diagnostico(self):
        try:
            txt = prov.relatorio_diagnostico()
        except Exception as e:
            txt = "Falha ao gerar o diagnóstico: %s" % e
        self.fila.put(("diagnostico_fim", txt))

    def _mostrar_diagnostico(self, texto):
        """Janela de texto rolável (somente leitura) com o relatório de diagnóstico."""
        try:
            tk, ttk = self.tk, self.ttk
            top = tk.Toplevel(self.root)
            top.title("OpenRotas — Diagnóstico")
            top.geometry("720x560")
            quadro = ttk.Frame(top)
            quadro.pack(fill="both", expand=True, padx=12, pady=12)
            sb = ttk.Scrollbar(quadro, orient="vertical")
            txt = tk.Text(quadro, wrap="word", yscrollcommand=sb.set,
                          font=("Consolas", 9), background="#0E1117", foreground="#F9FAFB",
                          insertbackground="#F9FAFB", relief="flat")
            sb.config(command=txt.yview)
            sb.pack(side="right", fill="y")
            txt.pack(side="left", fill="both", expand=True)
            txt.insert("1.0", texto or "(sem conteúdo)")
            txt.config(state="disabled")
            ttk.Button(top, text="Fechar", command=top.destroy).pack(pady=(0, 10))
        except Exception as e:
            self._set_status("Diagnóstico pronto, mas não consegui abrir a janela: %s" % e, "#b42318")

    def _on_abrir_pasta(self, tipo):
        try:
            ok = prov.abrir_pasta_dados(prov.pasta_por_tipo(tipo))
            if not ok:
                self._set_status("Pasta: %s" % prov.pasta_por_tipo(tipo), "#5b6676")
        except Exception as e:
            self._set_status("Não consegui abrir a pasta: %s" % e, "#b42318")

    def _on_dossie_lote(self):
        """Escolhe uma planilha de pares (CSV/XLSX) e gera o dossiê consolidado em exports/."""
        if self._ocupado:
            return
        from tkinter import filedialog
        caminho = filedialog.askopenfilename(
            title="Planilha de pares origem→destino (CSV ou XLSX)",
            filetypes=[("Planilhas", "*.csv *.xlsx *.xls"), ("Todos", "*.*")])
        if not caminho:
            return
        self._travar(True)
        self.barra.config(mode="determinate", value=0, maximum=100)
        self._set_status("Processando dossiê em lote…")
        threading.Thread(target=self._thread_dossie_lote, args=(caminho,), daemon=True).start()

    def _thread_dossie_lote(self, caminho):
        def _prog(ev):
            self.fila.put(("lote_prog", ev))
        try:
            r = prov.processar_dossie_lote(caminho, progresso=_prog)
        except Exception as e:
            r = {"ok": False, "detalhe": "erro: %s" % e}
        self.fila.put(("lote_fim", r))

    def _on_saude_nacional(self):
        self._set_status("Avaliando a saúde nacional dos dados…")
        threading.Thread(target=self._thread_saude, daemon=True).start()

    def _thread_saude(self):
        try:
            txt = prov.saude_nacional_texto(rapido=True)
        except Exception as e:
            txt = "Falha ao avaliar a saúde nacional: %s" % e
        self.fila.put(("saude_fim", txt))

    def _on_verificar_integridade(self):
        self._set_status("Verificando integridade das bases…")
        threading.Thread(target=self._thread_integridade, daemon=True).start()

    def _thread_integridade(self):
        try:
            r = prov.verificar_integridade()
        except Exception as e:
            r = {"ok": False, "detalhe": "falha: %s" % e}
        self.fila.put(("integridade_fim", r))

    # ---- análises avançadas (geram HTML e abrem no navegador) ----
    def _analise(self, label, func):
        self._set_status("Gerando %s…" % label)

        def _prog(feitos, total):
            # chamado das threads do OSRM — marshala p/ a UI pela fila (thread-safe)
            try:
                self.fila.put(("analise_progresso", {"label": label, "feitos": feitos, "total": total}))
            except Exception:
                pass

        def _t():
            try:
                cam = func(_prog)
            except Exception:
                cam = None
            self.fila.put(("analise_fim", {"label": label, "caminho": cam}))
        threading.Thread(target=_t, daemon=True).start()

    def _on_isocronas(self):
        from tkinter import simpledialog
        o = simpledialog.askstring("Isócronas de alcance", "Origem (Cidade/UF ou lon,lat):",
                                   initialvalue="Brasília/DF", parent=self.root)
        if o:
            self._analise("Isócronas", lambda prog, oo=o: prov.gerar_isocronas(oo))

    def _on_matriz(self):
        from tkinter import simpledialog
        s = simpledialog.askstring("Matriz origem↔destino", "Locais separados por ; (Cidade/UF):",
                                   initialvalue="São Paulo/SP;Rio de Janeiro/RJ;Brasília/DF",
                                   parent=self.root)
        if s:
            self._analise("Matriz O↔D", lambda prog, ss=s: prov.gerar_matriz_od(ss, progresso=prog))

    def _on_centro(self):
        from tkinter import simpledialog
        cand = simpledialog.askstring("Centro ótimo — candidatos",
                                      "Candidatos separados por ; (Cidade/UF):",
                                      initialvalue="Goiânia/GO;São Paulo/SP;Brasília/DF",
                                      parent=self.root)
        if not cand:
            return
        dest = simpledialog.askstring("Centro ótimo — destinos",
                                      "Destinos separados por ; (vazio = usar os candidatos):",
                                      initialvalue="",
                                      parent=self.root)
        kk = simpledialog.askinteger("Centro ótimo — nº de hubs",
                                     "Quantos centros de apoio (hubs)? 1 = um único centro:",
                                     initialvalue=1, minvalue=1, maxvalue=50, parent=self.root)
        self._analise("Centro Ótimo",
                      lambda prog, c=cand, d=(dest or None), k=kk:
                      prov.gerar_centro_otimo(c, destinos=d, k=k, progresso=prog))

    def _on_comparar(self):
        from tkinter import simpledialog
        s = simpledialog.askstring("Comparar rotas",
                                   "Rotas separadas por || (ex.: A/UF;B/UF || A/UF;C/UF):",
                                   initialvalue="São Paulo/SP;Rio de Janeiro/RJ || São Paulo/SP;Curitiba/PR",
                                   parent=self.root)
        if s:
            rotas = [p.strip() for p in s.split("||") if p.strip()]
            self._analise("Comparação de Rotas",
                          lambda prog, rr=rotas: (prov.comparar_rotas(rr) or {}).get("html"))

    def _on_testar_motor(self):
        try:
            self.estado_motor.config(text="Motor de rotas: testando…", foreground="#5b6676")
        except Exception:
            pass
        threading.Thread(target=self._thread_status_motor, daemon=True).start()

    def _thread_status_motor(self):
        try:
            st = prov.status_motor_rotas()
            try:
                st["_provedores"] = prov.status_provedores()   # paridade com a web (Google + motores)
            except Exception:
                st["_provedores"] = None
        except Exception as e:
            st = {"local_no_ar": False, "detalhe": "falha ao testar: %s" % e}
        self.fila.put(("motor_status", st))

    def _travar(self, travar: bool):
        self._ocupado = travar
        estado = "disabled" if travar else "normal"
        try:
            self.btn_baixar.config(state=estado)
        except Exception:
            pass

    # ---- ações (rodam em thread; progresso volta pela fila) ----
    def _on_baixar_grafo(self):
        if self._ocupado:
            return
        self._ultimo_erro_grafo = ""     # zera o motivo da tentativa anterior
        self._travar(True)
        self.barra.config(mode="indeterminate")
        self.barra.start(12)
        self._set_status("Baixando o mapa do Brasil (download único, pode demorar)...")
        threading.Thread(target=self._thread_baixar, daemon=True).start()

    def _thread_baixar(self):
        def _prog(ev):
            self.fila.put(("grafo", ev))
        r = prov.baixar_grafo(progresso=_prog)
        self.fila.put(("grafo_fim", r))

    def _thread_ativar_auto(self):
        """Liga o roteamento local em segundo plano (não trava a janela). Resultado volta pela fila."""
        try:
            r = prov.ativar_roteamento_local()
        except Exception as e:
            r = {"ok": False, "detalhe": "erro: %s" % e}
        self.fila.put(("auto_ativar_fim", r))

    def _on_abrir_pagina_download(self):
        """Abre, no navegador do sistema, a página de download das partes do mapa."""
        try:
            import webbrowser
            webbrowser.open("https://github.com/lucascardosolccr/OpenRotas/releases/tag/osrm-brasil-latest")
            self._set_status("Baixe no navegador os arquivos 'brazil-osrm-mld.tar.gz.part00/01/02' "
                             "para uma pasta e use 'Importar mapa de uma pasta…'.")
        except Exception as e:
            self._set_status("Não consegui abrir o navegador: %s" % e, "#b42318")

    def _on_importar_local(self):
        """Pede uma pasta com as partes baixadas pelo navegador e monta o mapa offline (sem rede)."""
        if self._ocupado:
            return
        from tkinter import filedialog
        pasta = filedialog.askdirectory(title="Pasta com os arquivos do mapa (brazil-osrm-mld.tar.gz.part*)")
        if not pasta:
            return
        self._ultimo_erro_grafo = ""
        self._travar(True)
        self.barra.config(mode="indeterminate")
        self.barra.start(12)
        self._set_status("Montando o mapa a partir da pasta (offline)...")
        threading.Thread(target=self._thread_importar, args=(pasta,), daemon=True).start()

    def _thread_importar(self, pasta):
        def _prog(ev):
            self.fila.put(("grafo", ev))
        r = prov.importar_grafo_de_pasta(pasta, progresso=_prog)
        self.fila.put(("grafo_fim", r))

    def _on_reparar(self):
        if self._ocupado:
            return
        self._travar(True)
        self._set_status("Reparando/atualizando bases...")
        threading.Thread(target=lambda: self.fila.put(("reparo_fim", prov.reparar_bases())),
                         daemon=True).start()

    def _on_ativar_local(self):
        r = prov.ativar_roteamento_local()
        self._set_status(r.get("detalhe", ""), "#1a7f4b" if r.get("ok") else "#b42318")

    def _on_salvar_chave_google(self):
        # Grava a chave do Google no desktop.json (frictionless) — online, iguala o resultado à web.
        chave = self.ent_chave_google.get().strip()
        if not chave:
            self.estado_chave.config(text="Cole a chave do Google Maps antes de salvar.", foreground="#b42318")
            return
        r = prov.definir_chaves_provedor({"GOOGLE_MAPS_API_KEY": chave})
        cor = "#1a7f4b" if r.get("ok") else "#b42318"
        self.estado_chave.config(text=r.get("detalhe", ""), foreground=cor)
        if r.get("ok"):
            self.ent_chave_google.delete(0, "end")        # não deixa a chave visível na tela após salvar
        self._set_status(r.get("detalhe", ""), cor)

    def _on_abrir(self):
        prov.abrir_pasta_dados()

    def _on_dossie(self):
        if self._ocupado:
            return
        origem = self.ent_origem.get().strip()
        destino = self.ent_destino.get().strip()
        if not origem or not destino:
            self._set_status("Informe origem e destino.", "#b42318")
            return
        self._travar(True)
        self._set_status("Gerando dossiê %s → %s..." % (origem, destino))
        threading.Thread(target=self._thread_dossie, args=(origem, destino), daemon=True).start()

    def _thread_dossie(self, origem, destino):
        try:
            from geo import dossie_rota
            dd, _ = dossie_rota.dossie_por_nomes([origem, destino])
            if dd.get("erro"):
                self.fila.put(("dossie_fim", {"ok": False, "detalhe": dd["erro"]}))
                return
            destino_html = prov.pasta_de_dados().parent / "exports" / "dossie_rota.html"
            got = dossie_rota.gerar_html(dd, destino_html)
            if got:
                try:
                    prov.abrir_pasta_dados(Path(got).parent)
                except Exception:
                    pass
            self.fila.put(("dossie_fim", {"ok": bool(got), "caminho": got}))
        except Exception as e:
            self.fila.put(("dossie_fim", {"ok": False, "detalhe": str(e)}))

    # ---- consumidor da fila (thread-safe via after) ----
    def _bombear_fila(self):
        try:
            while True:
                tipo, dado = self.fila.get_nowait()
                if tipo == "grafo":
                    fase = (dado or {}).get("fase")
                    b = (dado or {}).get("bytes") or 0
                    if fase == "erro":
                        # MOTIVO REAL da falha (rede/TLS/servidor/integridade) — guarda para compor
                        # a mensagem final em vez do texto genérico.
                        self._ultimo_erro_grafo = (dado or {}).get("detalhe") or ""
                        self._set_status("Problema no download: %s" % self._ultimo_erro_grafo, "#b42318")
                    elif fase == "extraindo":
                        self._set_status("Extraindo o pacote do grafo...")
                    elif fase == "concatenando":
                        self._set_status("Concatenando %s parte(s)..." % (dado or {}).get("partes", "?"))
                    elif b:
                        txt = "Baixando: %s" % prov.humano_bytes(b)
                        if (dado or {}).get("parte") is not None:
                            txt += " (parte %02d)" % dado["parte"]
                        if (dado or {}).get("velocidade_bps"):
                            txt += " · %s" % prov.humano_velocidade(dado["velocidade_bps"])
                        if (dado or {}).get("eta_s") not in (None, -1):
                            txt += " · ETA %s" % prov.humano_eta(dado["eta_s"])
                        self._set_status(txt)
                elif tipo == "grafo_fim":
                    self.barra.stop()
                    self.barra.config(mode="determinate", value=(100 if dado.get("ok") else 0))
                    if dado.get("ok"):
                        # Turnkey: assim que o mapa chega, LIGA o roteamento local sozinho (modo
                        # 'auto' → motor nativo embarcado, sem Docker). O usuário não precisa de mais
                        # nenhum passo — o próximo estudo já roda rápido e offline.
                        try:
                            r = prov.ativar_roteamento_local()
                            self._set_status("Mapa instalado ✓ — " + r.get("detalhe", "roteamento local ligado."),
                                             "#1a7f4b")
                        except Exception:
                            self._set_status(dado.get("detalhe", "Mapa instalado ✓"), "#1a7f4b")
                    else:
                        # Junta o motivo REAL capturado durante o download (fase 'erro') à mensagem
                        # final — assim o usuário (e o suporte) vê a causa, não só o texto genérico.
                        _base = dado.get("detalhe", "")
                        _causa = getattr(self, "_ultimo_erro_grafo", "")
                        _msg = ("%s  [causa: %s]" % (_base, _causa)) if _causa else _base
                        self._set_status(_msg, "#b42318")
                    self._travar(False)
                    self._atualizar_inventario()
                elif tipo == "motor_status":
                    _noar = bool((dado or {}).get("local_no_ar"))
                    _txt = "Motor de rotas: %s" % (dado or {}).get("detalhe", "?")
                    # Diz, em uma linha, o que as ANÁLISES (matriz/isócronas/centro/dossiê) vão usar de fato:
                    # distância rodoviária real (OSRM local no ar) ou estimativa de sinuosidade. É o que muda
                    # o número que o usuário vê, então vale explicitar além do status do motor em si.
                    _fmodo = (dado or {}).get("ferramentas_modo")
                    if _fmodo:
                        _txt += "\nAnálises usam: %s" % _fmodo
                    # Veredito de paridade com a web (o Google é o fator decisivo): ajuda o usuário a
                    # entender/agir quando o resultado difere do web.
                    _pv = (dado or {}).get("_provedores") or {}
                    _par = _pv.get("paridade_web")
                    if _par:
                        _rot = {"completa": "igual à web (Google ativo)",
                                "parcial": "pode diferir da web (sem Google)",
                                "estimado": "estimado (sem Google e sem OSRM local)"}.get(_par, _par)
                        _txt += "\nParidade com a web: %s" % _rot
                    self.estado_motor.config(text=_txt, foreground=("#1a7f4b" if _noar else "#9a6700"))
                elif tipo == "update_status":
                    d = dado or {}
                    if d.get("ha_atualizacao") and d.get("url_instalador"):
                        self._update_url = d.get("url_instalador") or ""
                        self.estado_update.config(
                            text="↑ Nova versão %s disponível (você tem %s)."
                                 % (d.get("remota", "?"), d.get("atual", "?")), foreground="#1a7f4b")
                        try:
                            self.btn_update.pack(side="left", padx=8)
                        except Exception:
                            pass
                    else:
                        self.estado_update.config(text="")
                        try:
                            self.btn_update.pack_forget()
                        except Exception:
                            pass
                elif tipo == "perf_status":
                    self.estado_perf.config(text=(dado or {}).get("texto", ""))
                elif tipo == "update_fim":
                    self.barra.stop()
                    self.barra.config(mode="determinate", value=0)
                    self._travar(False)
                    d = dado or {}
                    if d.get("ok") and d.get("caminho"):
                        import os as _os
                        self._set_status("Atualização baixada ✓ — abra o instalador em: %s"
                                         % d.get("caminho"), "#1a7f4b")
                        try:
                            prov.abrir_pasta_dados(_os.path.dirname(d["caminho"]))
                        except Exception:
                            pass
                    else:
                        # fallback: navegador
                        import webbrowser
                        url = self._update_url or "https://github.com/lucascardosolccr/OpenRotas/releases/tag/desktop-latest"
                        try:
                            webbrowser.open(url)
                            self._set_status("Baixando a atualização pelo navegador (o download no "
                                             "app falhou: %s)." % d.get("detalhe", ""), "#9a6700")
                        except Exception as e:
                            self._set_status("Não consegui baixar a atualização: %s" % e, "#b42318")
                elif tipo == "integridade_fim":
                    _ok = bool((dado or {}).get("ok"))
                    self._set_status("Integridade: %s" % (dado or {}).get("detalhe", "?"),
                                     "#1a7f4b" if _ok else "#9a6700")
                    self._atualizar_inventario()
                elif tipo == "analise_progresso":
                    _d = dado or {}
                    _tot = _d.get("total") or 0
                    _fei = _d.get("feitos") or 0
                    if _tot:
                        _pct = int(100 * _fei / _tot) if _tot else 0
                        self._set_status("Gerando %s… roteando %d/%d blocos (%d%%)"
                                         % (_d.get("label", "análise"), _fei, _tot, _pct))
                elif tipo == "analise_fim":
                    _cam = (dado or {}).get("caminho")
                    _lbl = (dado or {}).get("label", "Análise")
                    if _cam:
                        self._set_status("%s pronto ✓ — %s" % (_lbl, _cam), "#1a7f4b")
                        try:
                            import webbrowser
                            from pathlib import Path as _P
                            webbrowser.open(_P(_cam).as_uri())
                        except Exception:
                            pass
                    else:
                        self._set_status("%s: não foi possível gerar (bases ausentes ou entrada "
                                         "inválida)." % _lbl, "#9a6700")
                elif tipo == "diagnostico_fim":
                    self._set_status("Diagnóstico pronto.", "#1a7f4b")
                    self._mostrar_diagnostico(dado)
                elif tipo == "saude_fim":
                    self._set_status("Saúde nacional avaliada.", "#1a7f4b")
                    self._mostrar_diagnostico(dado)
                elif tipo == "auto_ativar_fim":
                    if dado.get("ok"):
                        self.estado_grafo.config(
                            text="Instalado ✓ — " + dado.get("detalhe", "roteamento local ligado."))
                        self._set_status("Roteamento local ligado automaticamente. "
                                         "Reabra o app para o motor local entrar no ar.", "#1a7f4b")
                    else:
                        self.estado_grafo.config(text="Instalado ✓ — roteamento local disponível.")
                elif tipo == "dossie_fim":
                    if dado.get("ok"):
                        self._set_status("Dossiê gerado: %s" % dado.get("caminho", ""), "#1a7f4b")
                    else:
                        self._set_status("Dossiê: %s" % dado.get("detalhe", "falha"), "#b42318")
                    self._travar(False)
                elif tipo == "lote_prog":
                    d = dado or {}
                    tot = d.get("total") or 0
                    if tot:
                        self.barra.config(value=int(100 * (d.get("feito", 0) / tot)))
                    self._set_status("Dossiê em lote: %s/%s — %s → %s"
                                     % (d.get("feito", "?"), tot, d.get("origem", ""), d.get("destino", "")))
                elif tipo == "lote_fim":
                    self._travar(False)
                    self.barra.config(value=100 if dado.get("ok") else 0)
                    if dado.get("ok"):
                        self._set_status("Dossiê em lote pronto ✓ — %s linha(s), %s erro(s): %s"
                                         % (dado.get("linhas", "?"), dado.get("erros", 0),
                                            dado.get("saida", "")), "#1a7f4b")
                    else:
                        self._set_status("Dossiê em lote: %s" % dado.get("detalhe", "falha"), "#b42318")
                elif tipo == "reparo_fim":
                    ok = bool((dado or {}).get("ok"))
                    self._set_status("Bases: %s" % ("tudo OK ✓" if ok else "ver detalhes/log"),
                                     "#1a7f4b" if ok else "#9a6700")
                    self._travar(False)
                    self._atualizar_inventario()
        except queue.Empty:
            pass
        self.root.after(200, self._bombear_fila)


def abrir_gui() -> int:
    """Abre a janela da Central de Dados. Devolve 0 ao fechar; 2 se o Tk não estiver disponível."""
    try:
        import tkinter as tk
    except Exception:
        return 2
    try:
        root = tk.Tk()
        _App(root)
        root.mainloop()
        return 0
    except Exception:
        logger.warning("[CENTRAL] falha ao abrir a GUI; caindo para o modo texto.", exc_info=True)
        return 2


def main(argv=None) -> int:
    """Ponto de entrada. GUI quando possível; senão, modo texto. `--baixar` (modo texto) baixa já."""
    argv = argv if argv is not None else sys.argv[1:]
    if _tkinter_disponivel():
        rc = abrir_gui()
        if rc != 2:
            return rc
    return _executar_texto(baixar=("--baixar" in argv))


if __name__ == "__main__":
    raise SystemExit(main())
