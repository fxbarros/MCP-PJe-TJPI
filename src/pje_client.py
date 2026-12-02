"""Cliente de automacao do PJe-TJPI (1o e 2o graus) via Playwright.

Funcionalidades:
- Login automatico (CPF + senha + 2FA TOTP)
- Troca automatica de perfil (advogado/procurador)
- Consulta de expedientes pendentes
- Consulta de processo por numero CNJ
- Busca por nome, CPF, CNPJ, OAB
- Listagem e leitura de documentos (HTML e PDF)
- Tratamento automatico do aviso da Resolucao CNJ 121/2010
"""
import asyncio
import functools
import html as html_module
import io
import json
import re
import sys
import time

import pdfplumber
import pyotp
from patchright.async_api import async_playwright
from scrapling.parser import Selector



def _log(msg: str) -> None:
    """Loga em stderr (stdout quebra o transporte stdio do MCP)."""
    print(msg, file=sys.stderr, flush=True)


def _serializa(metodo):
    """Serializa metodos publicos com o lock de operacao do cliente.

    O MCP client pode disparar tool calls em PARALELO; como o singleton
    compartilha uma unica page do Playwright, duas operacoes simultaneas
    navegariam uma por cima da outra e corromperiam o scraping.
    OBS: o lock NAO e reentrante - metodo decorado nao pode chamar outro
    metodo decorado (use os helpers privados _abrir_autos_processo etc.).
    """
    @functools.wraps(metodo)
    async def wrapper(self, *args, **kwargs):
        async with self._op_lock:
            return await metodo(self, *args, **kwargs)
    return wrapper


def _html_para_texto(html: str) -> str:
    """Extrai texto legivel de HTML sem precisar renderizar numa page."""
    html = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>|</h[1-6]>", "\n", html)
    texto = re.sub(r"<[^>]+>", " ", html)
    texto = html_module.unescape(texto)
    texto = re.sub(r"[ \t]+", " ", texto)
    texto = re.sub(r" ?\n ?", "\n", texto)
    texto = re.sub(r"\n{3,}", "\n\n", texto)
    return texto.strip()


class PJeClient:
    """Cliente para automatizar consultas ao PJe-TJPI (1º ou 2º grau)."""

    def __init__(self, cpf, senha, totp_seed, persona="advogado", headless=True,
                 grau="1g"):
        """Inicializa o cliente.

        Args:
            cpf: CPF do usuario (so numeros)
            senha: Senha do PDPJ
            totp_seed: Seed TOTP em Base32 (gerada ao configurar 2FA)
            persona: "advogado" (default) ou "procurador"
            grau: "1g" (default) ou "2g" - instancia do PJe-TJPI a usar
            headless: True (default). Desde 24/08/2026 o SSO usa AWS WAF
                ("Human Verification"); Chromium headless PURO era barrado,
                mas com PATCHRIGHT (ver import) o WAF libera o token em
                silencio mesmo headless (testado com perfil zerado). Use
                headless=False (PJE_HEADLESS=0) so pra debug visual.
        """
        self.cpf = cpf
        self.senha = senha
        self.totp = pyotp.TOTP(totp_seed)
        self.headless = headless

        if persona not in ("advogado", "procurador"):
            raise ValueError(
                f"Persona invalida: {persona}. Use 'advogado' ou 'procurador'."
            )
        self.persona = persona

        if grau not in ("1g", "2g"):
            raise ValueError(f"Grau invalido: {grau}. Use '1g' ou '2g'.")
        self.grau = grau
        self.url_base = f"https://pje.tjpi.jus.br/{grau}"

        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._op_lock = asyncio.Lock()  # serializa operacoes (page compartilhada)
        self._ultimo_processo_foi_terceiro = False
        self._ultimo_processo_id = None  # ID interno do PJe extraido da URL dos autos
        self._ultimo_processo_cnj = None  # CNJ (so digitos) a que o id acima pertence
        self._ultimo_processo_ca = None  # Codigo de autenticacao da sessao (URL dos autos)
        self._id_usuario = None  # idUsuario do REST (lazy, p/ Area de download)

    async def __aenter__(self):
        await self._iniciar()
        await self._login()
        await self._trocar_perfil()
        return self

    async def __aexit__(self, *args):
        await self._fechar()

    # ========== SETUP / TEARDOWN ==========

    async def _iniciar(self):
        """Inicia o browser PATCHRIGHT (Playwright undetected).

        A troca playwright -> patchright (so o import muda; mesma API) e' o que
        derrota o WAF anti-robo do sso.cloud.pje.jus.br (AWS WAF, desde 08/2026).
        O WAF tenta emitir o token EM SILENCIO checando o fingerprint do browser;
        com Playwright puro a checagem falhava e o SSO exibia "Human Verification"
        (travando as tools com timeout esperando numeroProcesso). Com patchright
        a checagem passa e o token vem sozinho - inclusive headless (testado
        24/08/2026 com perfil zerado). Sem perfil persistente de proposito: nao
        e' preciso pra passar o WAF, e ele travaria o lock do Chromium quando ha
        varias instancias do Claude abertas (cada uma sobe seu server).
        """
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(headless=self.headless)
        self._context = await self._browser.new_context(
            viewport={"width": 1280, "height": 800}
        )
        self._page = await self._context.new_page()

        # Handler global para dialogs (Resolucao CNJ 121 etc.)
        self._context.on("page", self._setup_dialog_handler)
        self._setup_dialog_handler(self._page)

    def _setup_dialog_handler(self, page):
        """Aceita automaticamente qualquer dialog de confirmacao do PJe."""
        async def handle_dialog(dialog):
            msg = dialog.message[:200]
            _log(f"[DIALOG] Aceitando: {msg[:100]}...")
            # Resolucao CNJ 121 = processo de terceiro
            if "Resolução" in msg or "121" in msg or "não faz parte" in msg:
                self._ultimo_processo_foi_terceiro = True
            await dialog.accept()
        page.on("dialog", handle_dialog)

    async def _fechar(self):
        """Fecha browser e Playwright."""
        if self._browser:
            try:
                await self._browser.close()
            except Exception:
                pass
        if self._pw:
            try:
                await self._pw.stop()
            except Exception:
                pass

    # ========== LOGIN E TROCA DE PERFIL ==========

    async def _codigo_totp(self):
        """Gera codigo TOTP, esperando se estiver perto de virar ciclo.

        Espera com asyncio.sleep (nao time.sleep) pra nao travar o event
        loop do servidor MCP enquanto aguarda o proximo ciclo.
        """
        restante = self.totp.interval - (int(time.time()) % self.totp.interval)
        if restante < 3:
            await asyncio.sleep(restante + 1)
        return self.totp.now()

    async def _login(self):
        """Faz login no SSO do CNJ com CPF + senha + TOTP.

        Wrapper com 1 retry pra tolerar flakes esporadicas (p.ex. servidor
        redirecionando antes do 2FA aparecer, TOTP no fim do ciclo, etc.).
        """
        for tentativa in range(2):
            try:
                return await self._login_uma_vez()
            except Exception as e:
                if tentativa == 0:
                    _log(
                        f"[LOGIN] Falha na 1a tentativa ({e.__class__.__name__}: "
                        f"{str(e)[:120]}), retry em 5s..."
                    )
                    await asyncio.sleep(5)
                else:
                    raise

    async def _login_uma_vez(self):
        """Implementacao do login (1 tentativa).

        Se ja existe sessao valida nos cookies, pula o formulario de login -
        basta navegar pra login.seam e o PJe redireciona direto pro painel.
        Tambem detecta quando o servidor PULA o 2FA apos CPF+senha (cookie
        de "trust this device" ou sessao parcial) - nesse caso retorna sem
        tentar preencher o codigo TOTP.
        """
        _log(f"[LOGIN] Iniciando...")
        await self._page.goto(f"{self.url_base}/login.seam", wait_until="domcontentloaded")

        # Se ja esta logado, login.seam redireciona pro painel ou mostra a mesma pagina
        # mas SEM o formulario de login. Detecta verificando se input#username existe.
        # (o proprio wait_for_selector ja da o tempo de renderizacao - sem sleep fixo)
        try:
            await self._page.wait_for_selector("input#username", timeout=4000)
            tem_form_login = True
        except Exception:
            tem_form_login = False

        if not tem_form_login:
            url_atual = self._page.url
            _log(f"[LOGIN] Ja logado (sessao em cache). URL atual: {url_atual}")
            return

        # CPF + senha
        await self._page.fill("input#username", self.cpf)
        await self._page.fill("input#password", self.senha)
        try:
            await self._page.click("input#kc-login", timeout=3000)
        except Exception:
            # Fallback com timeout curto: se o SSO ja redirecionou (sessao em
            # cache), button[type='submit'] nao existe mais. Sem timeout
            # explicito, o click default de 30s ficava pendurado e estourava o
            # timeout do MCP. Ultimo recurso: Enter no campo de senha submete o
            # form Keycloak de forma confiavel.
            try:
                await self._page.click("button[type='submit']", timeout=3000)
            except Exception:
                await self._page.press("input#password", "Enter")
        await self._page.wait_for_load_state("domcontentloaded", timeout=15000)

        # Se o servidor pulou o 2FA (cookie de trust ou sessao parcial),
        # ja estamos logados - vai direto pra home.seam ou similar.
        url_pos_senha = self._page.url
        if any(p in url_pos_senha for p in ["home.seam", "painel", "ssoCallback", "Painel"]):
            _log(f"[LOGIN] Servidor pulou 2FA, ja logado. URL: {url_pos_senha}")
            return

        # Se o SSO re-renderizou o PROPRIO formulario de login (senha expirada,
        # senha invalida, conta bloqueada...), nao ha 2FA nenhum - o codigo
        # antigo enchia o campo de CPF com o TOTP e declarava OK em silencio.
        # Descoberto em 10/07/2026: "Senha expirada. Solicite uma nova senha".
        await asyncio.sleep(1)  # toast de erro do Keycloak renderiza pos-load
        if await self._page.locator("input#password").count():
            erro = await self._erro_sso()
            raise RuntimeError(
                f"Login rejeitado pelo SSO: {erro or 'formulario de login reapareceu sem mensagem de erro legivel (entre manualmente em sso.cloud.pje.jus.br para ver o motivo)'}. "
                "Se a senha expirou/mudou, redefina no PDPJ e rode setup_credenciais.py."
            )

        # 2FA - campo de codigo e' o input de texto da tela do OTP
        codigo = await self._codigo_totp()
        await self._page.wait_for_selector("input[type='text']", timeout=15000)
        await self._page.fill("input[type='text']", codigo)
        try:
            await self._page.click("input#kc-login", timeout=2000)
        except Exception:
            try:
                await self._page.click("button[type='submit']", timeout=2000)
            except Exception:
                await self._page.press("input[type='text']", "Enter")
        await self._page.wait_for_load_state("domcontentloaded", timeout=30000)

        # So declara OK depois de SAIR do dominio do SSO: "OK" falso mascarava
        # a falha e as tools quebravam depois com "nao consegui preencher campo".
        try:
            await self._page.wait_for_url(
                lambda url: "sso.cloud.pje.jus.br" not in url, timeout=15000)
        except Exception:
            erro = await self._erro_sso()
            raise RuntimeError(
                f"Login nao completou (preso no SSO apos 2FA): "
                f"{erro or self._page.url}. TOTP errado? Senha expirada?"
            )
        _log(f"[LOGIN] OK")

    async def _erro_sso(self):
        """Extrai a mensagem de erro visivel na tela do SSO (Keycloak), se houver.

        1o: elementos de erro do Keycloak (#input-error, .kc-feedback-text,
        alertas). 2o: varre o texto visivel por linhas curtas com cara de erro,
        IGNORANDO textos de links e botoes - antes o link "Solicitar nova
        senha" da tela de login era devolvido como se fosse o erro (visto em
        02/12/2026), escondendo a causa real.
        """
        try:
            dados = await self._page.evaluate("""
                () => {
                    const vis = el => el && el.offsetParent !== null;
                    const txt = el => (el.innerText || '').trim();
                    const sels = ['#input-error', '#input-error-username',
                                  '#input-error-password', '#input-error-otp-code',
                                  '.kc-feedback-text', '.pf-c-alert__title',
                                  '.alert-error', '.alert-warning', '.alert',
                                  '[role="alert"]', '.kc-error-message'];
                    const erros = [];
                    for (const s of sels) {
                        document.querySelectorAll(s).forEach(el => {
                            if (vis(el) && txt(el)) erros.push(txt(el));
                        });
                    }
                    const controles = new Set();
                    document.querySelectorAll('a, button, input[type=submit], label')
                        .forEach(el => {
                            const t = txt(el) || (el.value || '').trim();
                            if (t) controles.add(t.toLowerCase());
                        });
                    return {erros, texto: document.body.innerText,
                            controles: Array.from(controles)};
                }
            """)
            if dados["erros"]:
                return dados["erros"][0].splitlines()[0].strip()
            controles = set(dados["controles"])
            linhas = [l.strip() for l in dados["texto"].splitlines()
                      if l.strip() and len(l.strip()) < 160
                      and l.strip().lower() not in controles]
            # ordem = prioridade
            for chave in ("expirad", "inválid", "invalid", "incorret", "bloquead",
                          "desconhecid", "não foi possível", "tente novamente"):
                for l in linhas:
                    if chave in l.lower():
                        return l
        except Exception:
            pass
        return None

    async def _trocar_perfil(self):
        """Abre o dropdown do usuario e troca para a persona desejada.

        Tolerante: se nao achar o dropdown ou o link da persona, assume que
        ja esta no perfil correto (sessao em cache).
        """
        _log(f"[PERFIL] Trocando para perfil: {self.persona}")

        # Abre o dropdown do menu do usuario (o timeout do click ja espera o
        # elemento aparecer - sem sleep fixo antes)
        clicou_dropdown = False
        for sel in ["li.menu-usuario a.dropdown-toggle", "a.dropdown-toggle"]:
            try:
                await self._page.click(sel, timeout=5000)
                clicou_dropdown = True
                break
            except Exception:
                continue

        if not clicou_dropdown:
            _log(f"[PERFIL] Dropdown nao encontrado - assumindo perfil ja correto")
            return

        await asyncio.sleep(0.5)  # animacao do dropdown

        # Clica no link da persona correta
        if self.persona == "procurador":
            seletores = [
                "a:has-text('Procuradoria')",
                "a:has-text('Procurador')",
            ]
        else:
            seletores = [
                "a:has-text('Advogado(a)')",
                "a:has-text('Advogado')",
            ]

        clicou = False
        for sel in seletores:
            try:
                await self._page.click(sel, timeout=4000)
                clicou = True
                break
            except Exception:
                continue

        if not clicou:
            _log(f"[PERFIL] Link {self.persona} nao encontrado - perfil pode ja estar correto")
            return

        await self._page.wait_for_load_state("domcontentloaded", timeout=15000)
        _log(f"[PERFIL] OK - persona: {self.persona}")

    # ========== EXPEDIENTES PENDENTES ==========

    @_serializa
    async def expedientes_pendentes(self):
        """Lista expedientes pendentes de ciencia/resposta."""
        _log(f"[EXP] Navegando pro painel...")
        await self._page.goto(
            f"{self.url_base}/Painel/painel_usuario/advogado.seam",
            wait_until="domcontentloaded"
        )
        await asyncio.sleep(3)

        titulo = await self._page.title()
        resultado = {
            "titulo_pagina": titulo,
            "contadores": {},
            "expedientes": [],
        }

        # Extrai contadores das categorias
        try:
            texto_pagina = await self._page.inner_text("body")
            padroes = [
                r"(Pendentes de ciência ou de resposta)\s*(\d+)",
                r"(Apenas pendentes de ciência)\s*(\d+)",
                r"(Ciência dada pelo destinatário direto ou indireto - pendente de resposta)\s*(\d+)",
                r"(Ciência dada pelo Judiciário - pendente de resposta)\s*(\d+)",
                r"(Cujo prazo findou nos últimos 10 dias - sem resposta)\s*(\d+)",
                r"(Sem prazo)\s*(\d+)",
                r"(Respondidos nos últimos 10 dias)\s*(\d+)",
            ]
            for pad in padroes:
                m = re.search(pad, texto_pagina, re.DOTALL)
                if m:
                    resultado["contadores"][m.group(1).strip()] = int(m.group(2))
        except Exception:
            pass

        # Expande a categoria principal
        try:
            await self._page.click(
                "text=Pendentes de ciência ou de resposta", timeout=3000
            )
            await asyncio.sleep(2)
        except Exception:
            pass

        # Itera pelas comarcas e extrai expedientes detalhados
        comarcas_processadas = set()
        for _ in range(5):
            comarcas_els = await self._page.query_selector_all(
                "text=/Comarca de \\w+/"
            )
            if not comarcas_els:
                break
            houve_click = False
            for el in comarcas_els:
                try:
                    nome = (await el.inner_text()).strip()
                    if nome in comarcas_processadas:
                        continue
                    comarcas_processadas.add(nome)
                    await el.click()
                    await asyncio.sleep(1)
                    try:
                        await self._page.click(
                            "text=Caixa de entrada", timeout=2000
                        )
                        await asyncio.sleep(2)
                    except Exception:
                        pass
                    texto_atual = await self._page.inner_text("body")
                    for m in re.finditer(
                        r"([A-ZÁÉÍÓÚÂÊÔÃÕÇ][A-ZÁÉÍÓÚÂÊÔÃÕÇa-záéíóúâêôãõç\s]+?)\s*"
                        r"(Despacho|Decisão|Sentença|Intimação)\s*\((\d+)\).*?"
                        r"Prazo:\s*(\d+\s*dias?).*?"
                        r"Data limite prevista para manifestação:\s*"
                        r"(\d{2}/\d{2}/\d{4}\s*\d{2}:\d{2})"
                        r".*?(\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4})",
                        texto_atual,
                        re.DOTALL,
                    ):
                        item = {
                            "comarca": nome,
                            "parte": m.group(1).strip()[-100:],
                            "tipo": m.group(2),
                            "id_expediente": m.group(3),
                            "prazo": m.group(4),
                            "data_limite": m.group(5),
                            "numero_processo": m.group(6),
                        }
                        if item not in resultado["expedientes"]:
                            resultado["expedientes"].append(item)
                    houve_click = True
                except Exception:
                    continue
            if not houve_click:
                break

        return resultado

    # ========== CONSULTA DE PROCESSO POR CNJ ==========

    async def _abrir_autos_processo(self, numero_cnj):
        """Busca pelo numero CNJ e abre os autos. Retorna a page dos autos."""
        self._ultimo_processo_foi_terceiro = False
        _log(f"[PROC] Buscando {numero_cnj}...")
        await self._page.goto(
            f"{self.url_base}/Processo/ConsultaProcesso/listView.seam",
            wait_until="domcontentloaded"
        )

        # Parse do CNJ em 5 segmentos (pula o J fixo)
        so_digitos = re.sub(r"\D", "", numero_cnj)
        if len(so_digitos) != 20:
            raise ValueError(
                f"Numero CNJ invalido (esperado 20 digitos, recebi {len(so_digitos)}): {numero_cnj}"
            )
        partes = [
            so_digitos[0:7],    # NNNNNNN
            so_digitos[7:9],    # DD
            so_digitos[9:13],   # AAAA
            so_digitos[14:16],  # TR (pula o J fixo)
            so_digitos[16:20],  # OOOO
        ]
        _log(f"[PROC] Partes do numero: {partes}")

        # PJe-TJPI tem 6 campos de input; os campos J e TR ja vem preenchidos.
        # wait_for_selector espera o form renderizar (substitui sleep fixo).
        await self._page.wait_for_selector(
            "input[id*='numeroProcesso']", timeout=10000
        )
        inputs = await self._page.query_selector_all(
            "input[id*='numeroProcesso']"
        )
        _log(f"[PROC] Campos encontrados: {len(inputs)}")

        if len(inputs) >= 6:
            await inputs[0].fill(partes[0])  # N: 0801447
            await inputs[1].fill(partes[1])  # DD: 61
            await inputs[2].fill(partes[2])  # AAAA: 2024
            # Pula indice 3 (J) e 4 (TR) - ja vem preenchidos
            await inputs[5].fill(partes[4])  # OOOO: 0037
            _log(f"[PROC] Preencheu: N={partes[0]} DD={partes[1]} AAAA={partes[2]} OOOO={partes[4]}")
        elif len(inputs) >= 5:
            for i, valor in enumerate(partes):
                await inputs[i].fill(valor)
        else:
            if inputs:
                await inputs[0].fill(numero_cnj)

        # Clica em Pesquisar
        for sel in [
            "button:has-text('Pesquisar')",
            "input[value='Pesquisar']",
            "button[type='submit']",
            "input[type='submit']",
        ]:
            try:
                await self._page.click(sel, timeout=2000)
                break
            except Exception:
                continue

        await self._page.wait_for_load_state("domcontentloaded", timeout=15000)

        # Clica no link do processo no resultado (o wait_for_selector ja
        # espera o resultado da busca renderizar - sem sleep fixo antes)
        try:
            link = await self._page.wait_for_selector(
                f"a:has-text('{numero_cnj}'), a:has-text('{partes[0]}')",
                timeout=8000
            )
        except Exception:
            link = None
        paginas_antes = set(self._context.pages)
        if link:
            await link.click()
        else:
            links = await self._page.query_selector_all("table a")
            if links:
                await links[0].click()
            else:
                raise Exception(f"Processo {numero_cnj} nao encontrado")

        # Autos normalmente abrem em NOVA aba; com singleton pode haver abas
        # residuais, entao NAO confiar em pages[-1] cegamente: espera surgir
        # uma aba nova OU a propria page navegar pra tela de detalhe.
        aba_autos = None
        for _ in range(30):  # ate ~15s
            novas = [p for p in self._context.pages if p not in paginas_antes]
            if novas:
                aba_autos = novas[-1]
                break
            if "Detalhe" in self._page.url or "listProcessoCompleto" in self._page.url:
                aba_autos = self._page
                break
            await asyncio.sleep(0.5)
        if aba_autos is None:
            aba_autos = self._context.pages[-1]
            _log("[PROC] AVISO: aba dos autos nao detectada; usando a ultima aba")

        await aba_autos.wait_for_load_state("domcontentloaded", timeout=15000)
        # Espera um elemento concreto da tela dos autos (timeline/arvore de docs)
        try:
            await aba_autos.wait_for_selector(
                "[onclick*='abrirLinkDocumento'], #divTimeLine, a.btn-menu-abas",
                timeout=10000,
            )
        except Exception:
            await asyncio.sleep(1)  # fallback conservador
        _log(f"[PROC] Autos abertos em: {aba_autos.url}")

        # Extrai processo_id e codigo de autenticacao da URL dos autos
        # URL real: .../listProcessoCompletoAdvogado.seam?id=1660665&ca=4e624ca28cbd...
        # (parametro 'id' e nao 'idProcesso'; 'ca' e codigo de autenticacao da sessao)
        m_pid = re.search(r"[?&]id=(\d+)", aba_autos.url)
        if m_pid:
            self._ultimo_processo_id = m_pid.group(1)
            self._ultimo_processo_cnj = so_digitos  # vincula o id ao CNJ aberto
            _log(f"[PROC] processo_id={self._ultimo_processo_id}")
        else:
            self._ultimo_processo_id = None
            self._ultimo_processo_cnj = None
            _log(f"[PROC] AVISO: nao consegui extrair id da URL: {aba_autos.url}")

        m_ca = re.search(r"[?&]ca=([0-9a-f]+)", aba_autos.url)
        if m_ca:
            self._ultimo_processo_ca = m_ca.group(1)
            _log(f"[PROC] ca={self._ultimo_processo_ca[:20]}...")
        else:
            self._ultimo_processo_ca = None

        return aba_autos

    async def _fechar_aba_autos(self, aba):
        """Fecha a aba dos autos se (e somente se) nao for a page principal.

        O criterio antigo (len(pages) > 1) podia fechar a page principal
        quando havia abas residuais acumuladas no singleton.
        """
        if aba is not None and aba is not self._page:
            try:
                await aba.close()
            except Exception:
                pass

    @staticmethod
    def _extrair_partes(texto):
        """Extrai polo ativo/passivo do cabecalho dos autos.

        O PJe exibe literalmente 'Não encontrado' quando um dos polos nao
        esta cadastrado (ex.: jurisdicao voluntaria sem reu) - nesse caso
        devolve None no polo em vez de propagar o texto da tela.
        """
        m = re.search(
            r"(?:[A-Z]{2,6}\s+\d{7}-\d{2}[\d.]+\s*)(.+?\s+X\s+.+?)(?=\s*\n|\s*Ícone)",
            texto, re.DOTALL
        )
        if not m:
            return None
        bruto = m.group(1).strip()
        partes = {"partes": bruto}
        pedacos = re.split(r"\s+X\s+", bruto, maxsplit=1)
        if len(pedacos) == 2:
            ativo, passivo = (p.strip() for p in pedacos)
            partes["polo_ativo"] = ativo
            if passivo.lower() in ("não encontrado", "nao encontrado"):
                partes["polo_passivo"] = None
                partes["partes"] = ativo
                partes["observacao_partes"] = (
                    "Polo passivo nao cadastrado no PJe (a tela exibe 'Não encontrado')."
                )
            else:
                partes["polo_passivo"] = passivo
        return partes

    @_serializa
    async def buscar_processo(self, numero_cnj):
        """Retorna dados basicos de um processo pelo CNJ."""
        aba = await self._abrir_autos_processo(numero_cnj)
        try:
            texto = await aba.inner_text("body")

            resultado = {
                "numero_cnj": numero_cnj,
                "url_autos": aba.url,
                "processo_de_terceiro": self._ultimo_processo_foi_terceiro,
            }
            if self._ultimo_processo_foi_terceiro:
                resultado["aviso"] = (
                    "AVISO: voce nao e advogado/parte neste processo. "
                    "O acesso foi registrado conforme Resolucao CNJ 121/2010."
                )

            # Cabecalho
            m = re.search(r"([A-Z]{2,6})\s+(\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4})", texto)
            if m:
                resultado["classe_sigla"] = m.group(1)
                resultado["numero"] = m.group(2)

            partes = self._extrair_partes(texto)
            if partes:
                resultado.update(partes)

            return resultado
        finally:
            await self._fechar_aba_autos(aba)

    @staticmethod
    def _extrair_movimentacoes_dom(html):
        """Extrai movimentacoes parseando o DOM da timeline (scrapling.Selector).

        Substitui o regex sobre inner_text, que tinha DOIS defeitos (descobertos
        em 12/07/2026, validados contra o DataJud):
        - so capturava o ULTIMO movimento de cada dia (o unico seguido da
          linha de data no texto renderizado);
        - atribuia a esse movimento a data do grupo SEGUINTE (mais antigo),
          porque o cabecalho de data vem ANTES do grupo do dia na timeline.

        Estrutura da timeline (form#divTimeLine):
          div.media.data > span.data-interna   -> cabecalho "23 mar 2026"
          div.media (demais) > div.media-body:
            span.texto-movimento               -> tipo do movimento
            div.anexos a span                  -> "92241811 - Despacho"
            small.text-muted                   -> hora "20:22"
          (div.media so de documento nao tem span.texto-movimento - ignorado)
        """
        def primeiro(el, sel):
            r = el.css(sel)
            return r[0] if r else None

        page = Selector(html)
        timeline = primeiro(page, "form#divTimeLine") or primeiro(page, "#divTimeLine")
        if timeline is None:
            return []

        movimentacoes = []
        data_atual = None
        for media in timeline.css("div.media"):
            classes = (media.attrib.get("class") or "").split()

            if "data" in classes:
                cabecalho = primeiro(media, "span.data-interna")
                if cabecalho:
                    data_atual = cabecalho.text.strip()
                continue

            tipo_el = primeiro(media, "span.texto-movimento")
            if tipo_el is None:
                continue

            mov = {"tipo": tipo_el.text.strip(), "data": data_atual}

            hora_el = primeiro(media, "small.text-muted")
            if hora_el:
                mov["hora"] = hora_el.text.strip()

            anexo = primeiro(media, "div.anexos a span")
            if anexo:
                m = re.match(r"(\d{6,9})\s*-\s*(.+)", anexo.text.strip())
                if m:
                    mov["id"] = m.group(1)
                    mov["descricao"] = m.group(2).strip()

            movimentacoes.append(mov)

        return movimentacoes

    @staticmethod
    def _extrair_movimentacoes(texto):
        """Extrai movimentacoes do texto da timeline dos autos.

        DEPRECATED como via principal: alem de perder movimentos, atribui
        datas ERRADAS (ver _extrair_movimentacoes_dom). Mantido apenas como
        fallback caso a estrutura da timeline mude e o parse DOM volte vazio.
        """
        movimentacoes = []
        for m in re.finditer(
            r"([A-ZÁÉÍÓÚÂÊÔÃÕÇ][A-ZÁÉÍÓÚÂÊÔÃÕÇ\s\(\)\-\./]{8,}?)\n"
            r"(?:(\d+)\s*-\s*([^\n]+)\n)?"
            r"(\d{2}:\d{2})\n"
            r"(\d{1,2}\s+\w{3}\s+\d{4})",
            texto,
        ):
            mov = {
                "tipo": m.group(1).strip().rstrip("."),
                "hora": m.group(4),
                "data": m.group(5),
            }
            if m.group(2):
                mov["id"] = m.group(2)
                mov["descricao"] = m.group(3).strip()
            movimentacoes.append(mov)
        return movimentacoes

    @_serializa
    async def ultimas_movimentacoes(self, numero_cnj, limite=5):
        """Retorna as ultimas N movimentacoes do processo."""
        aba = await self._abrir_autos_processo(numero_cnj)
        try:
            html = await aba.content()
            movimentacoes = self._extrair_movimentacoes_dom(html)
            fallback_regex = False
            if not movimentacoes:
                # Estrutura da timeline mudou? Regex antigo como rede de
                # seguranca (datas podem vir deslocadas - ver docstring).
                _log("[PROC] Parse DOM vazio - usando fallback regex")
                fallback_regex = True
                texto = await aba.inner_text("body")
                movimentacoes = self._extrair_movimentacoes(texto)
            resultado = {
                "numero_cnj": numero_cnj,
                "total_encontrado": len(movimentacoes),
                "movimentacoes": movimentacoes[:limite],
            }
            if fallback_regex:
                resultado["aviso"] = (
                    "Extraido pelo fallback regex (parse DOM da timeline "
                    "voltou vazio). As DATAS podem estar deslocadas - "
                    "confirme antes de usar em prazo."
                )
            return resultado
        finally:
            await self._fechar_aba_autos(aba)


    @staticmethod
    def _extrair_expedientes_dom(html):
        """Parseia a tabela da aba Expedientes dos autos (scrapling.Selector).

        Estrutura (table#processoParteExpedienteMenuGridList):
          tr.rich-table-row > td.rich-table-cell x4:
            [0] blob: "Despacho (16911904) - Prioridade: Normal - ID do
                documento (93044965) FULANO Diário Eletrônico (23/03/2026
                20:22:49) O sistema registrou ciência em 26/03/2026 00:00:00
                Prazo: 15 dias"
            [1] data limite: "22/04/2026 23:59:59 (para manifestação)"
            [2] acoes (ignorada)
            [3] fechado: "SIM"/"NÃO"
        """
        page = Selector(html)
        tabelas = page.css("table#processoParteExpedienteMenuGridList")
        if not tabelas:
            return []

        expedientes = []
        for tr in tabelas[0].css("tr.rich-table-row"):
            tds = tr.css("td.rich-table-cell")
            if len(tds) < 2:
                continue
            blob = re.sub(r"\s+", " ", tds[0].get_all_text(strip=True) or "").strip()
            exp = {}

            m = re.match(r"(.+?)\s*\((\d+)\)", blob)
            if m:
                exp["ato"] = m.group(1).strip()
                exp["id_expediente"] = m.group(2)
            m = re.search(r"Prioridade:\s*([\wÀ-ÿ]+)", blob)
            if m:
                exp["prioridade"] = m.group(1)
            m_id = re.search(r"ID do documento\s*\((\d+)\)", blob)
            if m_id:
                exp["id_documento"] = m_id.group(1)

            # regiao entre o id do documento e a data de expedicao contem
            # "DESTINATARIO [Representante: ...] VIA". A data de expedicao e'
            # a PRIMEIRA data entre parenteses apos o id (expedientes sem
            # ciencia registrada nao tem a frase "O sistema registrou").
            m_data = None
            if m_id:
                m_data = re.search(
                    r"\((\d{2}/\d{2}/\d{4}[ \d:]*)\)", blob[m_id.end():]
                )
            if m_id and m_data:
                exp["data_expedicao"] = m_data.group(1).strip()
                regiao = blob[m_id.end():m_id.end() + m_data.start()].strip(" -")
                m_via = re.search(
                    r"(Diário Eletrônico|Expedição eletrônica|Central de Mandados"
                    r"|Sistema|Correios|Edital|Carta precatória)\s*$",
                    regiao, re.I,
                )
                if m_via:
                    exp["via"] = m_via.group(1)
                    regiao = regiao[:m_via.start()]
                if "Representante:" in regiao:
                    regiao, rep = regiao.split("Representante:", 1)
                    exp["representante"] = rep.strip()
                exp["destinatario"] = regiao.strip()

            m = re.search(r"registrou ciência em\s*(\d{2}/\d{2}/\d{4}[ \d:]*)", blob)
            if m:
                exp["ciencia_em"] = m.group(1).strip()
            m = re.search(r"Prazo:\s*(.+)$", blob)
            if m:
                exp["prazo"] = m.group(1).strip()

            texto_limite = re.sub(r"\s+", " ", tds[1].get_all_text(strip=True) or "")
            m = re.search(r"(\d{2}/\d{2}/\d{4}[ \d:]*)", texto_limite)
            if m:
                exp["data_limite"] = m.group(1).strip()
            m = re.search(r"\(para ([^)]+)\)", texto_limite)
            if m:
                exp["finalidade"] = m.group(1).strip()

            if len(tds) >= 4:
                fechado = (tds[3].get_all_text(strip=True) or "").strip().upper()
                if fechado in ("SIM", "NÃO", "NAO"):
                    exp["fechado"] = fechado == "SIM"

            expedientes.append(exp)
        return expedientes

    @_serializa
    async def expedientes_do_processo(self, numero_cnj):
        """Le a aba 'Expedientes' dos autos: historico COMPLETO dos atos de
        comunicacao (expedicao, ciencia, prazo, data limite), incluindo os ja
        fechados/vencidos - que nao aparecem mais no painel de pendentes.

        Leitura passiva: a aba apenas lista; visualizar NAO registra ciencia.
        """
        aba = await self._abrir_autos_processo(numero_cnj)
        try:
            await aba.locator("a[id='navbar:linkAbaExpedientes1']").click(timeout=10000)
            try:
                await aba.wait_for_selector(
                    "table[id='processoParteExpedienteMenuGridList']", timeout=15000
                )
            except Exception:
                pass  # processo sem expedientes nao renderiza a tabela
            html = await aba.content()
            expedientes = self._extrair_expedientes_dom(html)
            return {
                "numero_cnj": numero_cnj,
                "total": len(expedientes),
                "expedientes": expedientes,
                "fonte": "aba Expedientes dos autos (inclui fechados/vencidos)",
            }
        finally:
            await self._fechar_aba_autos(aba)

    @_serializa
    async def relatorio_processo(self, numero_cnj):
        """Relatorio completo: dados + movimentacoes + documentos."""
        aba = await self._abrir_autos_processo(numero_cnj)
        try:
            texto = await aba.inner_text("body")
            html = await aba.content()

            relatorio = {
                "numero_cnj": numero_cnj,
                "url_autos": aba.url,
                "processo_de_terceiro": self._ultimo_processo_foi_terceiro,
            }

            m = re.search(r"([A-Z]{2,6})\s+(\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4})", texto)
            if m:
                relatorio["classe_sigla"] = m.group(1)

            partes = self._extrair_partes(texto)
            if partes:
                relatorio.update(partes)

            movs = self._extrair_movimentacoes_dom(html)
            if not movs:
                _log("[PROC] Parse DOM vazio - usando fallback regex")
                movs = self._extrair_movimentacoes(texto)
                relatorio["aviso_movimentacoes"] = (
                    "Movimentacoes extraidas pelo fallback regex - datas "
                    "podem estar deslocadas."
                )
            relatorio["ultimas_movimentacoes"] = movs[:10]
            relatorio["total_movimentacoes_encontradas"] = len(movs)

            # Documentos principais
            docs = []
            for m in re.finditer(
                r"(\d{7,})\s*-\s*(Petição Inicial|Documentos \([^)]+\)|"
                r"DOCUMENTO COMPROBATÓRIO[^\n]*|Procuração \([^)]+\)|"
                r"Petição \([^)]+\))",
                texto,
            ):
                docs.append({"id": m.group(1), "descricao": m.group(2).strip()})
            relatorio["documentos"] = docs[:20]

            return relatorio
        finally:
            await self._fechar_aba_autos(aba)

    # ========== BUSCA POR DIFERENTES CRITERIOS ==========

    @_serializa
    async def _buscar_por_campo(self, campo, valor, limite=20):
        """Busca processos preenchendo um campo especifico da consulta.

        campo: 'nome_parte', 'nome_advogado', 'cpf', 'cnpj', 'oab'
        valor: str (ou tupla (numero, uf) para OAB)
        """
        _log(f"[BUSCA] Preenchendo {campo}={valor}")
        await self._page.goto(
            f"{self.url_base}/Processo/ConsultaProcesso/listView.seam",
            wait_until="domcontentloaded"
        )
        await asyncio.sleep(2)

        mapa_seletores = {
            "nome_parte": [
                "input[id*='nomeParte']",
                "input[name*='nomeParte']",
            ],
            "nome_advogado": [
                "input[id*='nomeRepresentante']",
                "input[id*='nomeAdvogado']",
                "input[id*='representante']",
            ],
        }

        preencheu = False
        if campo in ("cpf", "cnpj"):
            # CPF e CNPJ dividem o mesmo campo: fPP:dpDec:documentoParte
            # O radio CPF ja vem marcado por padrao; CNPJ precisa ser clicado
            try:
                if campo == "cnpj":
                    for sel in [
                        "input#cnpj",
                        "input[type='radio'][id='cnpj']",
                    ]:
                        try:
                            await self._page.click(sel, timeout=2000)
                            _log(f"[BUSCA] Radio CNPJ marcado via {sel}")
                            break
                        except Exception:
                            continue
                    await asyncio.sleep(0.5)

                for sel in [
                    "input[id='fPP:dpDec:documentoParte']",
                    "input[id*='documentoParte']",
                    "input[name*='documentoParte']",
                ]:
                    try:
                        el = await self._page.wait_for_selector(sel, timeout=3000)
                        await el.fill(valor)
                        preencheu = True
                        _log(f"[BUSCA] Preencheu {campo} em {sel}")
                        break
                    except Exception:
                        continue
            except Exception as e:
                _log(f"[BUSCA] Erro CPF/CNPJ: {e}")
        elif campo in mapa_seletores:
            for sel in mapa_seletores[campo]:
                try:
                    el = await self._page.wait_for_selector(sel, timeout=3000)
                    await el.fill(valor)
                    preencheu = True
                    _log(f"[BUSCA] Preencheu {campo} em {sel}")
                    break
                except Exception:
                    continue
        elif campo == "oab":
            valor_numero, valor_uf = valor
            try:
                for sel in [
                    "input[id*='numeroOAB']",
                    "input[name*='numeroOAB']",
                ]:
                    try:
                        el = await self._page.wait_for_selector(sel, timeout=2000)
                        await el.fill(str(valor_numero))
                        preencheu = True
                        break
                    except Exception:
                        continue
                for sel in [
                    "select[id*='ufOAB']",
                    "select[id*='ufOABCombo']",
                ]:
                    try:
                        el = await self._page.wait_for_selector(sel, timeout=2000)
                        await el.select_option(value=valor_uf.upper())
                        break
                    except Exception:
                        continue
            except Exception as e:
                _log(f"[BUSCA] Erro OAB: {e}")

        if not preencheu:
            return {"erro": f"Nao consegui preencher campo {campo}", "campo": campo}

        # Pesquisar
        for sel in [
            "button:has-text('Pesquisar')",
            "input[value='Pesquisar']",
            "button[type='submit']",
        ]:
            try:
                await self._page.click(sel, timeout=2000)
                break
            except Exception:
                continue

        await self._page.wait_for_load_state("domcontentloaded", timeout=20000)
        await asyncio.sleep(3)

        # Extrai resultados - filtra so linhas que tem numero CNJ (evita calendario)
        resultados = await self._page.evaluate("""
        () => {
            const regexCnj = /\\d{7}-\\d{2}\\.\\d{4}\\.\\d\\.\\d{2}\\.\\d{4}/;
            const out = [];
            document.querySelectorAll('table tr').forEach(tr => {
                const textoLinha = tr.textContent || '';
                if (!regexCnj.test(textoLinha)) return;
                const celulas = tr.querySelectorAll('td');
                if (celulas.length < 3) return;
                const textos = Array.from(celulas).map(td =>
                    (td.textContent || '').trim().replace(/\\s\\s+/g, ' ')
                );
                out.push({ colunas: textos });
            });
            return out;
        }
        """)

        processados = []
        for r in resultados[:limite]:
            cols = r.get("colunas", [])
            item = {"raw": cols}
            for col in cols:
                m = re.search(r"\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}", col)
                if m:
                    item["numero_cnj"] = m.group(0)
                    break
            if len(cols) >= 6:
                item["orgao_julgador"] = cols[2] if len(cols) > 2 else ""
                item["autuado_em"] = cols[3] if len(cols) > 3 else ""
                item["classe"] = cols[4] if len(cols) > 4 else ""
                item["polo_ativo"] = cols[5] if len(cols) > 5 else ""
                item["polo_passivo"] = cols[6] if len(cols) > 6 else ""
                item["ultima_movimentacao"] = cols[7] if len(cols) > 7 else ""
            processados.append(item)

        # Total de resultados
        try:
            pagina_texto = await self._page.inner_text("body")
            m_total = re.search(r"(\d+)\s*resultados?\s*encontrados?", pagina_texto)
            total = int(m_total.group(1)) if m_total else len(processados)
        except Exception:
            total = len(processados)

        return {
            "campo_busca": campo,
            "valor_busca": valor if not isinstance(valor, tuple) else f"{valor[0]}/{valor[1]}",
            "total_encontrados": total,
            "retornados": len(processados),
            "limite_aplicado": limite,
            "resultados": processados,
        }

    async def buscar_por_nome_parte(self, nome, limite=20):
        """Busca processos pelo nome de uma parte (autor/reu)."""
        return await self._buscar_por_campo("nome_parte", nome, limite)

    async def buscar_por_nome_advogado(self, nome, limite=20):
        """Busca processos pelo nome do advogado."""
        return await self._buscar_por_campo("nome_advogado", nome, limite)

    async def buscar_por_cpf(self, cpf, limite=20):
        """Busca processos pelo CPF de uma parte."""
        cpf_limpo = "".join(c for c in cpf if c.isdigit())
        return await self._buscar_por_campo("cpf", cpf_limpo, limite)

    async def buscar_por_cnpj(self, cnpj, limite=20):
        """Busca processos pelo CNPJ de uma parte."""
        cnpj_limpo = "".join(c for c in cnpj if c.isdigit())
        return await self._buscar_por_campo("cnpj", cnpj_limpo, limite)

    async def buscar_por_oab(self, numero_oab, uf="PI", limite=20):
        """Busca processos pelo numero OAB do advogado."""
        return await self._buscar_por_campo("oab", (numero_oab, uf), limite)

    # ========== DOCUMENTOS ==========

    @_serializa
    async def listar_documentos(self, numero_cnj):
        """Lista todos os documentos do processo (id + tipo).

        IMPORTANTE: a arvore lateral do PJe usa lazy-loading. Forcamos scroll
        ate o fim pra carregar TODOS os documentos antes de extrair.
        """
        aba = await self._abrir_autos_processo(numero_cnj)
        try:
            docs = await self._extrair_documentos_da_aba(aba)
            return {
                "numero_cnj": numero_cnj,
                "total": len(docs),
                "documentos": docs,
            }
        finally:
            await self._fechar_aba_autos(aba)

    async def _extrair_documentos_da_aba(self, aba):
        """Forca o lazy-load da arvore e extrai [{id, tipo}, ...] da aba dos autos."""
        # O infinite-scroll da timeline e' disparado pelo evento 'scroll' no
        # container .eventos-timeline (handler carregaDataTimeLine) - so mexer
        # em scrollTop dos containers NAO dispara o handler, e a arvore travava
        # em ~30 docs. E' preciso scrollTop + dispatchEvent('scroll') (e o
        # trigger jQuery, ja que o PJe registra o handler via jQuery). Cada lote
        # chega via AJAX com latencia irregular, dai a exigencia de 6 leituras
        # estaveis seguidas antes de declarar o fim.
        _log("[DOC] Forcando lazy-load da arvore...")
        anterior = -1
        estaveis = 0
        for tentativa in range(120):
            atual = await aba.evaluate(
                "() => document.querySelectorAll('[onclick*=\"abrirLinkDocumento\"]').length"
            )
            if atual == anterior:
                estaveis += 1
                if estaveis >= 6:
                    _log(f"[DOC] Estabilizou em {atual} docs apos {tentativa} scrolls")
                    break
            else:
                estaveis = 0
            anterior = atual
            await aba.evaluate("""
                () => {
                    const tl = document.querySelector('.eventos-timeline');
                    if (tl) {
                        tl.scrollTop = tl.scrollHeight;
                        tl.dispatchEvent(new Event('scroll', {bubbles: true}));
                        for (const k of Object.keys(window)) {
                            if (k.startsWith('jQuery') && typeof window[k] === 'function'
                                && window[k].fn) {
                                try { window[k](tl).trigger('scroll'); } catch (e) {}
                            }
                        }
                    }
                    if (typeof carregaDataTimeLine === 'function') {
                        try { carregaDataTimeLine(); } catch (e) {}
                    }
                    const docs = document.querySelectorAll('[onclick*="abrirLinkDocumento"]');
                    if (docs.length) {
                        docs[docs.length - 1].scrollIntoView({block: 'end'});
                    }
                    const sels = ['#tabPanelDocs', '.scroll-y', '.documentos-panel',
                                  '#documentos', '#divTimeLine', 'aside',
                                  '.barra-de-tarefas'];
                    for (const s of sels) {
                        const el = document.querySelector(s);
                        if (el) { el.scrollTop = el.scrollHeight; }
                    }
                    window.scrollTo(0, document.body.scrollHeight);
                }
            """)
            await asyncio.sleep(1.2)

        js_code = """
        () => {
            const resultado = [];
            const vistos = new Set();
            const re = new RegExp('^(\\\\d{6,9})\\\\s*[-–]\\\\s*(.+)$');

            document.querySelectorAll('span.title, a span').forEach(span => {
                const t = (span.textContent || '').trim();
                const m = t.match(re);
                if (m && !vistos.has(m[1])) {
                    vistos.add(m[1]);
                    resultado.push({ id: m[1], tipo: m[2].trim() });
                }
            });

            document.querySelectorAll('[onclick]').forEach(el => {
                const oc = el.getAttribute('onclick') || '';
                // Regex via new RegExp pra nao brigar com o escape do literal
                // Python: o /.../ antigo chegava corrompido no JS e este ramo
                // NUNCA casava - mascarado pelo ramo dos spans acima, que
                // encontrava os documentos primeiro. Descoberto em 18/07/2026
                // ao portar o cliente pro TRF1.
                const m = oc.match(new RegExp("abrirLinkDocumento\\\\('?(\\\\d+)'?\\\\)"));
                if (m && !vistos.has(m[1])) {
                    vistos.add(m[1]);
                    let tipo = 'desconhecido';
                    const parent = el.closest('.media-body, div');
                    if (parent) {
                        const span = parent.querySelector('span.title, span');
                        if (span) tipo = span.textContent.trim().replace(/^\\\\d+\\\\s*[-–]\\\\s*/, '');
                    }
                    resultado.push({ id: m[1], tipo: tipo });
                }
            });

            return resultado;
        }
        """

        try:
            docs = await aba.evaluate(js_code)
        except Exception as e:
            _log(f"[DOC] Erro no JS: {e}")
            docs = []

        if not docs:
            _log(f"[DOC] JS vazio, tentando fallback com regex no HTML")
            html = await aba.content()
            vistos = set()
            for m in re.finditer(r"abrirLinkDocumento\(['\"](\d{6,9})['\"]\)", html):
                if m.group(1) not in vistos:
                    vistos.add(m.group(1))
                    docs.append({"id": m.group(1), "tipo": "(tipo nao extraido)"})

        return docs

    def _url_documento_rest(self, documento_id):
        """URL REST de download direto de um documento (mesma da arvore)."""
        return (
            f"{self.url_base}/seam/resource/rest/pje-legacy/documento/download/"
            f"TJPI/{self.grau}/{self._ultimo_processo_id}/{documento_id}"
        )

    async def _ler_documento_rest(self, numero_cnj, id_documento, max_paginas=30):
        """Le o teor de um documento via endpoint REST (sem abrir nova aba).

        Requer que os autos do processo ja tenham sido abertos nesta sessao
        (pra _ultimo_processo_id estar setado). E o mesmo endpoint que o
        abrirLinkDocumento da arvore abre - aqui baixamos direto via
        APIRequestContext, evitando nova aba + carga dupla da page.
        """
        url_doc = self._url_documento_rest(id_documento)
        _log(f"[DOC] GET {url_doc}")

        resultado = {
            "id_documento": str(id_documento),
            "numero_cnj": numero_cnj,
            "url": url_doc,
        }

        resp = await self._context.request.get(url_doc, timeout=60000)
        if not resp.ok:
            resultado["erro"] = f"Download falhou: HTTP {resp.status}"
            return resultado

        corpo = await resp.body()
        content_type = resp.headers.get("content-type", "")
        is_pdf = "pdf" in content_type.lower() or corpo[:5] == b"%PDF-"

        if is_pdf:
            resultado["formato"] = "pdf"
            try:
                with pdfplumber.open(io.BytesIO(corpo)) as pdf:
                    total_paginas = len(pdf.pages)
                    paginas = []
                    for page in pdf.pages[:max_paginas]:
                        paginas.append(page.extract_text() or "")
                    resultado["texto"] = "\n\n".join(paginas)
                    resultado["num_paginas"] = total_paginas
                    if total_paginas > max_paginas:
                        # Sinaliza truncamento EXPLICITAMENTE - analise juridica
                        # sobre teor incompleto sem aviso e' inaceitavel.
                        resultado["truncado"] = True
                        resultado["paginas_extraidas"] = max_paginas
                        resultado["aviso"] = (
                            f"ATENCAO: documento tem {total_paginas} paginas, mas "
                            f"apenas as {max_paginas} primeiras foram extraidas. "
                            f"Pra teor completo use baixar_documento e leia o PDF."
                        )
            except Exception as e:
                resultado["erro"] = f"Falhou ao extrair PDF: {e}"
        else:
            resultado["formato"] = "html"
            try:
                resultado["texto"] = _html_para_texto(
                    corpo.decode("utf-8", errors="replace")
                )
            except Exception as e:
                resultado["erro"] = f"Falhou ao extrair HTML: {e}"

        return resultado

    @_serializa
    async def ler_documento(self, numero_cnj, id_documento, max_paginas=30):
        """Le o teor de um documento especifico (HTML ou PDF)."""
        cnj_digitos = re.sub(r"\D", "", numero_cnj)
        aba = None
        # So reabre os autos se o processo_id em cache nao for DESTE processo
        if not self._ultimo_processo_id or self._ultimo_processo_cnj != cnj_digitos:
            aba = await self._abrir_autos_processo(numero_cnj)
        try:
            return await self._ler_documento_rest(numero_cnj, id_documento, max_paginas)
        finally:
            await self._fechar_aba_autos(aba)

    @_serializa
    async def ler_documento_filtrado(self, numero_cnj, padrao_tipo, max_paginas=30):
        """Abre os autos UMA vez, lista os docs, escolhe o de maior ID cujo
        tipo casa com padrao_tipo (regex case-insensitive) e le o teor.

        Substitui o fluxo antigo listar_documentos + ler_documento dos tools
        ultima_decisao/ultimo_despacho, que abria os autos DUAS vezes.
        """
        aba = await self._abrir_autos_processo(numero_cnj)
        try:
            docs = await self._extrair_documentos_da_aba(aba)
            regex = re.compile(padrao_tipo, re.IGNORECASE)
            filtrados = [d for d in docs if regex.search(d.get("tipo", ""))]
            if not filtrados:
                return {
                    "encontrado": False,
                    "numero_cnj": numero_cnj,
                    "total_documentos": len(docs),
                }
            alvo = max(filtrados, key=lambda d: int(d["id"]))
            teor = await self._ler_documento_rest(numero_cnj, alvo["id"], max_paginas)
            return {
                "encontrado": True,
                "tipo_documento": alvo["tipo"],
                "documento_id": alvo["id"],
                **teor,
            }
        finally:
            await self._fechar_aba_autos(aba)

    @_serializa
    async def garantir_processo_id(self, numero_cnj):
        """Garante que _ultimo_processo_id pertence a ESTE processo.

        Abre (e fecha) os autos se necessario. Usado pelo downloader antes
        de montar URLs REST - evita usar um processo_id que sobrou de outro
        processo consultado antes na mesma sessao do singleton.
        """
        cnj_digitos = re.sub(r"\D", "", numero_cnj)
        if self._ultimo_processo_id and self._ultimo_processo_cnj == cnj_digitos:
            return self._ultimo_processo_id
        aba = await self._abrir_autos_processo(numero_cnj)
        await self._fechar_aba_autos(aba)
        if not self._ultimo_processo_id:
            raise RuntimeError(
                f"Nao consegui extrair processo_id da URL dos autos de {numero_cnj}"
            )
        return self._ultimo_processo_id

    # ========== DOWNLOAD NATIVO DOS AUTOS COMPLETOS ==========

    @_serializa
    async def baixar_processo_nativo(
        self,
        numero_cnj,
        caminho_destino,
        tipo_documento="",
        id_inicial="",
        id_final="",
        periodo_inicio="",
        periodo_fim="",
        cronologia="decrescente",
        incluir_expediente=False,
        incluir_movimentos=False,
        timeout_download_ms=120000,
    ):
        """
        VERSAO NOVA com seletores reais capturados via DevTools/captura passiva.

        Fluxo:
        1. Abre autos do processo
        2. Clica no <a class='btn-menu-abas dropdown-toggle' title='Download autos
           do processo'> que abre o dropdown
        3. (Opcional) altera selects dentro do dialog
        4. Clica em <input value='Download'> que dispara A4J.AJAX.Submit
        5. expect_download captura o ZIP gerado em S3 (~19s)
        6. Extrai o PDF interno do ZIP e salva no caminho_destino
        """
        return await self._baixar_processo_nativo_v2(
            numero_cnj=numero_cnj,
            caminho_destino=caminho_destino,
            tipo_documento=tipo_documento,
            id_inicial=id_inicial,
            id_final=id_final,
            periodo_inicio=periodo_inicio,
            periodo_fim=periodo_fim,
            cronologia=cronologia,
            incluir_expediente=incluir_expediente,
            incluir_movimentos=incluir_movimentos,
            timeout_download_ms=timeout_download_ms,
        )

    # ---- Area de download (geracao assincrona, desde 08/2026) ----
    #
    # O PJe-TJPI deixou de abrir a aba com a URL S3 na hora: o clique em
    # Download agora enfileira a geracao no servidor e o resultado aparece em
    # Download > Area de download (iframe Angular em frontendpje.tjpi.jus.br).
    # O iframe consome uma API REST autenticada pelos MESMOS cookies da
    # sessao - o unico requisito nao-obvio e' sistemaOrigem preenchido
    # (vazio retorna lista vazia com HTTP 200, sem erro).

    _SISTEMA_ORIGEM = {"1g": "PRIMEIRA_INSTANCIA", "2g": "SEGUNDA_INSTANCIA"}

    async def _listar_area_download(self):
        """Lista os itens prontos na Area de download via REST pjedocs.

        Cada item: {nomeArquivo, hashDownload, dataExpiracao, sistemaOrigem,
        itens: [{numeroProcesso, ...}]}. Lista vazia se nada pronto.
        """
        base = f"{self.url_base}/seam/resource/rest/pje-legacy"
        if self._id_usuario is None:
            r = await self._context.request.get(f"{base}/usuario/currentUser")
            if not r.ok:
                raise RuntimeError(f"currentUser falhou: HTTP {r.status}")
            self._id_usuario = (await r.json())["idUsuario"]
        origem = self._SISTEMA_ORIGEM.get(self.grau, "")
        r = await self._context.request.get(
            f"{base}/pjedocs-api/v1/downloadService/recuperarDownloadsDisponiveis"
            f"?idUsuario={self._id_usuario}&sistemaOrigem={origem}"
        )
        if not r.ok:
            _log(f"[NATIVO] Area de download: HTTP {r.status}")
            return []
        corpo = await r.json()
        return corpo.get("downloadsDisponiveis") or []

    async def _gerar_url_download(self, hash_download):
        """Troca o hashDownload por uma URL S3 pre-assinada (validade ~120s)."""
        r = await self._context.request.get(
            f"{self.url_base}/seam/resource/rest/pje-legacy"
            f"/pjedocs-api/v2/repositorio/gerar-url-download"
            f"?hashDownload={hash_download}"
        )
        if not r.ok:
            raise RuntimeError(f"gerar-url-download falhou: HTTP {r.status}")
        corpo = (await r.text()).strip()
        # Formato observado incerto (texto puro ou JSON) - aceita os dois.
        if corpo.startswith("{"):
            j = json.loads(corpo)
            url = j.get("url") or j.get("urlDownload") or j.get("link")
            if not url:
                raise RuntimeError(f"gerar-url-download sem URL no JSON: {corpo[:200]}")
            return url
        return corpo.strip('"')

    async def _baixar_processo_nativo_v2(
        self,
        numero_cnj,
        caminho_destino,
        tipo_documento="",
        id_inicial="",
        id_final="",
        periodo_inicio="",
        periodo_fim="",
        cronologia="decrescente",
        incluir_expediente=False,
        incluir_movimentos=False,
        timeout_download_ms=120000,
    ):
        """Implementacao real - separada pra manter compat antiga em scripts.

        Duas rotas de entrega, corridas em paralelo apos o clique em Download:

        1. LEGADA: o PJe abre nova aba com URL pre-assinada do S3
           (storagepje.tjpi.jus.br/...processo.pdf?X-Amz-...&Expires=120).
           Capturada via listener de request.
        2. ASSINCRONA (padrao desde 08/2026): o PJe responde "sera
           disponibilizado no menu principal em: Download > Area de download"
           e gera o PDF em fila. Fazemos polling da API REST da Area de
           download ate surgir um item NOVO deste processo, trocamos o hash
           pela URL S3 e baixamos.

        ATENCAO: pra processo de TERCEIRO o PJe pode aceitar o pedido e nunca
        entregar o item (falha silenciosa) - nesse caso estoura o timeout com
        orientacao de usar metodo='doc_a_doc'.
        """
        from pathlib import Path

        caminho_destino = Path(caminho_destino)
        caminho_destino.parent.mkdir(parents=True, exist_ok=True)

        aba = await self._abrir_autos_processo(numero_cnj)

        # 1. Clica no trigger do dropdown (o proprio click espera o elemento)
        _log("[NATIVO] Clicando no trigger do dropdown...")
        try:
            await aba.click(
                "a.btn-menu-abas.dropdown-toggle[title='Download autos do processo']",
                timeout=5000,
            )
        except Exception:
            # Fallback
            await aba.click("li.filtros-download a.dropdown-toggle", timeout=3000)

        # 2. Espera o dropdown abrir (aria-expanded=true / class 'open')
        await aba.wait_for_selector("li.filtros-download.open", timeout=5000)
        _log("[NATIVO] Dropdown aberto")
        await asyncio.sleep(0.5)  # JS renderizar campos

        # 3. Cronologia (Select2 do PJe usa IDs especificos). Default do PJe = DESC.
        #    Os campos sao Select2: precisa setar .value E disparar 'change' via jQuery.
        if cronologia.lower().startswith("cres"):
            valor_cronologia = "ASC"
        else:
            valor_cronologia = "DESC"

        try:
            ok = await aba.evaluate(f"""
                () => {{
                    const sel = document.getElementById('navbar:cbCronologia');
                    if (!sel) return 'select-nao-encontrado';
                    sel.value = '{valor_cronologia}';
                    if (window.jQuery) {{
                        window.jQuery(sel).trigger('change');
                        return 'jquery-change';
                    }}
                    sel.dispatchEvent(new Event('change', {{bubbles: true}}));
                    return 'native-change';
                }}
            """)
            _log(f"[NATIVO] Cronologia={valor_cronologia} via {ok}")
        except Exception as e:
            _log(f"[NATIVO] Aviso ao setar cronologia: {e}")

        # 4. Tipo de documento (best effort - precisa saber o valor exato)
        if tipo_documento:
            try:
                await aba.evaluate(f"""
                    () => {{
                        const sel = document.getElementById('navbar:cbTipoDocumento');
                        if (!sel) return false;
                        for (const opt of sel.options) {{
                            if (opt.text.toLowerCase().includes('{tipo_documento.lower()}')) {{
                                sel.value = opt.value;
                                if (window.jQuery) window.jQuery(sel).trigger('change');
                                else sel.dispatchEvent(new Event('change', {{bubbles: true}}));
                                return true;
                            }}
                        }}
                        return false;
                    }}
                """)
                _log(f"[NATIVO] Tipo documento={tipo_documento} setado")
            except Exception as e:
                _log(f"[NATIVO] Aviso tipo documento: {e}")

        # 5. Incluir expediente / movimentos (Select2 com 'Sim'/'Não')
        if incluir_expediente:
            try:
                await aba.evaluate("""
                    () => {
                        const sel = document.getElementById('navbar:cbExpediente');
                        if (!sel) return false;
                        for (const opt of sel.options) {
                            if (opt.text.toLowerCase().trim() === 'sim') {
                                sel.value = opt.value;
                                if (window.jQuery) window.jQuery(sel).trigger('change');
                                return true;
                            }
                        }
                        return false;
                    }
                """)
            except Exception:
                pass

        if incluir_movimentos:
            try:
                await aba.evaluate("""
                    () => {
                        const sel = document.getElementById('navbar:cbMovimentos');
                        if (!sel) return false;
                        for (const opt of sel.options) {
                            if (opt.text.toLowerCase().trim() === 'sim') {
                                sel.value = opt.value;
                                if (window.jQuery) window.jQuery(sel).trigger('change');
                                return true;
                            }
                        }
                        return false;
                    }
                """)
            except Exception:
                pass

        # 6. Range de IDs e periodo (inputs simples, nao Select2)
        if id_inicial:
            try:
                await aba.fill("input[name*='idInicial'], input[id*='idInicial']", str(id_inicial), timeout=2000)
            except Exception:
                pass
        if id_final:
            try:
                await aba.fill("input[name*='idFinal'], input[id*='idFinal']", str(id_final), timeout=2000)
            except Exception:
                pass
        if periodo_inicio:
            try:
                await aba.fill("input[name*='periodoInicio']", periodo_inicio, timeout=2000)
            except Exception:
                pass
        if periodo_fim:
            try:
                await aba.fill("input[name*='periodoFim']", periodo_fim, timeout=2000)
            except Exception:
                pass

        # 7. Listener pra capturar a URL S3 assim que o PJe a gerar.
        #    O PJe abre o PDF numa nova aba apontando pra storagepje.tjpi.jus.br
        #    com URL pre-assinada (X-Amz-Expires=120s). Capturamos no on('request').
        loop = asyncio.get_event_loop()
        url_future = loop.create_future()
        aba_pdf_future = loop.create_future()

        def _on_request(request):
            url = request.url
            if (
                not url_future.done()
                and "storagepje.tjpi.jus.br" in url
                and "processo.pdf" in url
                and "X-Amz-Signature" in url
            ):
                url_future.set_result(url)

        def _on_page(page):
            if not aba_pdf_future.done():
                aba_pdf_future.set_result(page)

        self._context.on("request", _on_request)
        self._context.on("page", _on_page)

        # 7b. Snapshot dos itens JA existentes na Area de download pra este
        #     processo - o item gerado pelo NOSSO clique tem que ser um hash
        #     novo (rodadas anteriores deixam itens validos por ~24h).
        cnj_digitos = re.sub(r"\D", "", numero_cnj)
        try:
            hashes_antes = {
                item["hashDownload"]
                for item in await self._listar_area_download()
            }
        except Exception as e:
            _log(f"[NATIVO] Aviso: snapshot da Area de download falhou: {e}")
            hashes_antes = set()

        try:
            # 8. Clica DOWNLOAD - dispara AJAX, servidor gera PDF (~10-30s) e
            #    abre nova aba apontando pra URL S3.
            _log("[NATIVO] Clicando DOWNLOAD - servidor vai gerar PDF...")
            for sel in [
                "#navbar\\:botoesDownload input.btn-primary[value='Download']",
                "li.filtros-download .dropdown-menu input.btn-primary[value='Download']",
                "input.btn-primary[value='Download']",
                "input[value='Download'][type='button']",
            ]:
                try:
                    await aba.click(sel, timeout=3000)
                    _log(f"[NATIVO] DOWNLOAD clicado via {sel}")
                    break
                except Exception:
                    continue

            # 9. Corre as duas rotas de entrega ate o timeout:
            #    - legada: url_future resolve com a URL S3 direta
            #    - assincrona: item novo aparece na Area de download
            pdf_url = None
            msg_async = False
            prazo = time.time() + timeout_download_ms / 1000
            while time.time() < prazo:
                if url_future.done():
                    pdf_url = url_future.result()
                    _log(f"[NATIVO] URL S3 capturada (rota legada): {pdf_url[:120]}...")
                    break

                try:
                    itens = await self._listar_area_download()
                except Exception as e:
                    _log(f"[NATIVO] Polling da Area de download falhou: {e}")
                    itens = []
                novos = [
                    i for i in itens
                    if i.get("hashDownload") not in hashes_antes
                    and cnj_digitos in re.sub(r"\D", "", i.get("nomeArquivo", ""))
                ]
                if novos:
                    item = novos[0]
                    _log(
                        "[NATIVO] Item pronto na Area de download: "
                        f"{item.get('nomeArquivo')}"
                    )
                    pdf_url = await self._gerar_url_download(item["hashDownload"])
                    _log(f"[NATIVO] URL S3 gerada do hash: {pdf_url[:120]}...")
                    break

                if not msg_async:
                    try:
                        corpo_pagina = await aba.evaluate(
                            "() => document.body.innerText"
                        )
                        if "rea de download" in corpo_pagina.lower():
                            msg_async = True
                            _log(
                                "[NATIVO] PJe confirmou geracao ASSINCRONA - "
                                "aguardando item na Area de download..."
                            )
                    except Exception:
                        pass

                await asyncio.sleep(5)

            if pdf_url is None:
                if msg_async:
                    raise RuntimeError(
                        "O PJe aceitou o pedido (geracao assincrona), mas o item "
                        f"nao apareceu na Area de download em "
                        f"{timeout_download_ms/1000:.0f}s. Pra processo de "
                        "TERCEIRO isso e' uma falha silenciosa conhecida do "
                        "PJe-TJPI: o pedido e' enfileirado e nunca entregue. "
                        "Use baixar_processo com metodo='doc_a_doc', que baixa "
                        "documento a documento e nao depende dessa fila."
                    )
                raise RuntimeError(
                    "Timeout aguardando o PDF do PJe. Nem a URL S3 direta nem a "
                    f"entrega na Area de download ocorreram em "
                    f"{timeout_download_ms/1000:.0f}s - o servidor pode nao ter "
                    "gerado o PDF ou os seletores do modal mudaram (verificar "
                    "btn-primary[value='Download'])."
                )

            # 10. Baixa via APIRequestContext (mesmos cookies/proxy da sessao).
            #     A URL pre-assinada e' valida por ~120s, entao baixamos imediatamente.
            response = await self._context.request.get(pdf_url, timeout=60000)
            if response.status != 200:
                raise RuntimeError(
                    f"Download S3 falhou: HTTP {response.status} - {await response.text()}"
                )
            corpo = await response.body()
            caminho_destino.write_bytes(corpo)
            _log(
                f"[NATIVO] PDF salvo: {caminho_destino.name} "
                f"({len(corpo)/1024/1024:.2f} MB)"
            )

            # 11. Fecha aba do PDF (se abriu) pra nao acumular.
            if aba_pdf_future.done():
                try:
                    await aba_pdf_future.result().close()
                except Exception:
                    pass
        finally:
            try:
                self._context.remove_listener("request", _on_request)
                self._context.remove_listener("page", _on_page)
            except Exception:
                pass
            await self._fechar_aba_autos(aba)

        tamanho_pdf = caminho_destino.stat().st_size
        return {
            "caminho": str(caminho_destino),
            "tamanho_bytes": tamanho_pdf,
            "tamanho_mb": round(tamanho_pdf / 1024 / 1024, 2),
            "metodo": "nativo",
            "filtros_aplicados": {
                "tipo_documento": tipo_documento or None,
                "cronologia": cronologia,
                "incluir_expediente": incluir_expediente,
                "incluir_movimentos": incluir_movimentos,
            },
        }
