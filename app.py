import base64
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import hashlib
import hmac
import json
import os
import re
import secrets
import smtplib
from google import genai
from google.genai import types
import pandas as pd
from pydantic import BaseModel, Field
from sqlalchemy import Column, DateTime, Integer, String, Text, create_engine, select
from sqlalchemy.orm import declarative_base, sessionmaker
import streamlit as st

# -------------------------------------------------------------
# ESTRUTURAÇÃO DE DIRETÓRIOS E BANCO SQL
# -------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PASTA_BASE = os.path.join(BASE_DIR, "dados_analise_critica")
SQLITE_LOCAL = os.path.join(PASTA_BASE, "deliberacoes_sgq.db")
os.makedirs(PASTA_BASE, exist_ok=True)

CANDIDATOS_LOGO = [
    os.path.join(BASE_DIR, "Meta lab .jpeg"),
    os.path.join(BASE_DIR, "Meta lab.jpeg"),
    os.path.join(BASE_DIR, "meta_lab.jpeg"),
    os.path.join(BASE_DIR, "logo_metalab.jpeg"),
    os.path.join(BASE_DIR, "logo_metalab.png"),
    os.path.join(os.path.dirname(BASE_DIR), "Meta lab .jpeg"),
]

CATEGORIAS_VAZIAS = {
    "necessidades_clientes": [],
    "planejamento_estrategico_2027": [],
    "auditorias": [],
    "conformidade_produtos_ensaios": [],
    "nao_conformidades_acoes": [],
    "metas_indicadores": [],
    "riscos_e_oportunidades": [],
    "fornecedores": [],
    "plano_manutencao": [],
    "recursos_investimentos": [],
    "alteracoes_documentais": [],
    "acoes_anteriores": [],
}

Base = declarative_base()


class EstadoSGQModel(Base):
    __tablename__ = "sgq_estado"

    id = Column(Integer, primary_key=True)
    dados_json = Column(Text, nullable=False)
    atualizado_em = Column(DateTime, nullable=False, default=datetime.utcnow)


class TarefaConcluidaModel(Base):
    __tablename__ = "sgq_concluidos"

    id = Column(Integer, primary_key=True, autoincrement=True)
    cliente = Column(String(200), nullable=False, default="Geral")
    data_conclusao = Column(String(64), nullable=False)
    concluido_por = Column(String(200), nullable=False, default="Desconhecido")
    payload_json = Column(Text, nullable=False)
    criado_em = Column(DateTime, nullable=False, default=datetime.utcnow)


def _ler_segredo(chave: str, padrao: str = "") -> str:
    val_env = os.environ.get(chave, "").strip()
    if val_env:
        return val_env
    try:
        val_sec = str(st.secrets.get(chave, padrao)).strip()
        return val_sec
    except Exception:
        return padrao


def obter_api_key() -> str:
    return _ler_segredo("GEMINI_API_KEY", "")


def obter_dominio_permitido() -> str:
    dom = _ler_segredo("DOMINIO_PERMITIDO", "@metalabne.com").lower()
    if not dom.startswith("@"):
        dom = f"@{dom}"
    return dom


def obter_database_url() -> str:
    url = _ler_segredo("DATABASE_URL", "")
    if url:
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql://", 1)
        return url
    return f"sqlite:///{SQLITE_LOCAL}"


@st.cache_resource
def obter_session_factory():
    db_url = obter_database_url()
    connect_args = {"check_same_thread": False} if db_url.startswith("sqlite") else {}
    engine = create_engine(db_url, pool_pre_ping=True, connect_args=connect_args)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


def obter_logo_base64() -> tuple[str | None, str]:
    for caminho in CANDIDATOS_LOGO:
        if os.path.exists(caminho) and os.path.isfile(caminho):
            ext = os.path.splitext(caminho)[1].lower()
            mime = "image/png" if ext == ".png" else "image/jpeg"
            with open(caminho, "rb") as img_file:
                encoded = base64.b64encode(img_file.read()).decode("utf-8")
            return f"data:{mime};base64,{encoded}", caminho
    return None, ""


# -------------------------------------------------------------
# CONTROLE DE ACESSO (LISTA DE E-MAILS AUTORIZADOS + OTP POR E-MAIL)
# -------------------------------------------------------------
EMAILS_PERMITIDOS_PADRAO = {
    "qualidade@metalabne.com",
    "tecnico.cpm@metalabne.com",
    "pedropedrosa@metalabne.com",
    "joaomorais@metalabne.com",
}


def obter_emails_autorizados() -> set[str]:
    permitidos = set(EMAILS_PERMITIDOS_PADRAO)
    extra = _ler_segredo("EMAILS_AUTORIZADOS", "")
    if extra:
        for item in re.split(r"[,;\n]+", extra):
            limpo = item.strip().lower()
            if limpo:
                permitidos.add(limpo)
    return permitidos


def _email_autorizado(email: str | None) -> bool:
    if not email:
        return False
    email_limpo = email.strip().lower()
    return email_limpo.endswith(obter_dominio_permitido()) and (
        email_limpo in obter_emails_autorizados()
    )


def _hash_codigo(codigo: str, sal: str) -> str:
    return hashlib.sha256(f"{sal}:{codigo}".encode("utf-8")).hexdigest()


def _enviar_codigo_por_email(destinatario: str, codigo: str) -> tuple[bool, str]:
    host = _ler_segredo("SMTP_HOST", "")
    porta_str = _ler_segredo("SMTP_PORT", "587")
    usuario = _ler_segredo("SMTP_USER", "")
    senha = _ler_segredo("SMTP_PASSWORD", "")
    remetente = _ler_segredo("SMTP_FROM", usuario)

    if not all([host, usuario, senha, destinatario]):
        return (
            False,
            "Configuração SMTP incompleta nos Secrets (SMTP_HOST, SMTP_USER, SMTP_PASSWORD).",
        )

    try:
        porta = int(porta_str)
    except ValueError:
        porta = 587

    msg = EmailMessage()
    msg["Subject"] = "Código de Acesso — METALAB SGQ"
    msg["From"] = remetente or usuario
    msg["To"] = destinatario
    msg.set_content(
        f"Seu código de acesso ao sistema METALAB SGQ é: {codigo}\n"
        "Este código é válido por 10 minutos."
    )

    try:
        with smtplib.SMTP(host, porta, timeout=15) as servidor:
            servidor.ehlo()
            if porta != 465:
                servidor.starttls()
                servidor.ehlo()
            servidor.login(usuario, senha)
            servidor.send_message(msg)
        return (
            True,
            f"Código enviado para {destinatario}. Verifique a caixa de entrada ou a pasta de spam.",
        )
    except Exception as erro:
        return False, f"Falha ao enviar e-mail: {erro}"


def exigir_acesso_corporativo() -> str:
    dominio = obter_dominio_permitido()

    # 1) Integração nativa OIDC (ex.: Google Workspace / Auth0) quando configurada em st.secrets
    try:
        if hasattr(st, "user") and getattr(st.user, "is_logged_in", False):
            email_oidc = str(getattr(st.user, "email", "") or "").strip().lower()
            if _email_autorizado(email_oidc):
                return email_oidc
            st.error("Acesso negado: o teu e-mail não consta na lista de utilizadores autorizados.")
            if hasattr(st, "logout") and st.button("Sair"):
                st.logout()
            st.stop()
    except Exception:
        pass

    # 2) Sessão autenticada via verificação por código enviado por e-mail
    usuario_sessao = str(st.session_state.get("usuario_metalab_email", "")).strip().lower()
    expiracao = st.session_state.get("usuario_metalab_expira")
    if usuario_sessao and _email_autorizado(usuario_sessao):
        if isinstance(expiracao, datetime) and datetime.now(timezone.utc) < expiracao:
            return usuario_sessao
        st.session_state.pop("usuario_metalab_email", None)
        st.session_state.pop("usuario_metalab_expira", None)

    st.markdown(
        f"""
        <div style="max-width:520px;margin:48px auto;padding:28px;border-radius:14px;
                    background:rgba(22,34,69,0.95);border:1px solid rgba(196,209,238,0.35);">
            <h2 style="margin:0 0 8px 0;color:#FFF;">Acesso Restrito — METALAB SGQ</h2>
            <p style="margin:0;color:#C8D4EB;font-size:0.92rem;">
                Introduz um e-mail corporativo autorizado (<strong>{dominio}</strong>) para receber o código de acesso.
            </p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    col_login, _ = st.columns([1.2, 0.8])
    with col_login:
        if hasattr(st, "login"):
            try:
                if "auth" in st.secrets and st.button(
                    "Entrar com Conta Corporativa", type="primary", use_container_width=True
                ):
                    st.login()
            except Exception:
                pass

        email_input = (
            st.text_input(
                f"E-mail institucional ({dominio})",
                placeholder=f"nome{dominio}",
                key="login_email_input",
            )
            .strip()
            .lower()
        )

        if st.button("Gerar Código de Acesso", type="primary"):
            if not _email_autorizado(email_input):
                st.error("Acesso negado: e-mail não autorizado para o sistema SGQ.")
            else:
                codigo = f"{secrets.randbelow(900000) + 100000}"
                sal = secrets.token_hex(16)
                enviado, mensagem_smtp = _enviar_codigo_por_email(email_input, codigo)
                if enviado:
                    st.session_state["otp_email"] = email_input
                    st.session_state["otp_sal"] = sal
                    st.session_state["otp_hash"] = _hash_codigo(codigo, sal)
                    st.session_state["otp_expira"] = datetime.now(timezone.utc) + timedelta(minutes=10)
                    st.success(mensagem_smtp)
                else:
                    st.error(mensagem_smtp)

        if "otp_hash" in st.session_state:
            if not _email_autorizado(st.session_state.get("otp_email")):
                for k in ("otp_email", "otp_sal", "otp_hash", "otp_expira"):
                    st.session_state.pop(k, None)
            else:
                codigo_digitado = st.text_input(
                    "Introduz o código de 6 dígitos enviado para o teu e-mail",
                    max_chars=6,
                    key="otp_codigo_input",
                ).strip()
                if st.button("Validar e Entrar"):
                    exp_otp = st.session_state.get("otp_expira")
                    if not isinstance(exp_otp, datetime) or datetime.now(timezone.utc) > exp_otp:
                        st.error("Código expirado. Gera um novo código.")
                    else:
                        esperado = st.session_state.get("otp_hash", "")
                        sal = st.session_state.get("otp_sal", "")
                        atual = _hash_codigo(codigo_digitado, sal)
                        if hmac.compare_digest(esperado, atual):
                            st.session_state["usuario_metalab_email"] = st.session_state["otp_email"]
                            st.session_state["usuario_metalab_expira"] = datetime.now(timezone.utc) + timedelta(hours=12)
                            for k in ("otp_email", "otp_sal", "otp_hash", "otp_expira"):
                                st.session_state.pop(k, None)
                            st.rerun()
                        else:
                            st.error("Código inválido.")

    st.stop()


# -------------------------------------------------------------
# MODELOS PYDANTIC ESTRUTURADOS COM BASE NO F.PQ.11.01
# -------------------------------------------------------------
class DemandaCliente(BaseModel):
    cliente: str = Field(
        description="Cliente ou parceiro (ex.: Adaplas, Acquaforte, Lifeplast)"
    )
    necessidade: str = Field(
        description="O que o cliente precisa, reclamação ou solicitação de ensaio/documento"
    )
    prioridade: str = Field(description="Alta, Média ou Baixa")
    prazo: str = Field(description="Data limite ou prazo mencionado")


class ItemGenericoSGQ(BaseModel):
    titulo: str = Field(description="Resumo do apontamento ou ideia")
    detalhes: str = Field(description="Detalhamento da discussão e decisões tomadas")
    responsavel: str = Field(
        default="A definir", description="Pessoa responsável pela ação, se citada"
    )


class AtaAnaliseCritica(BaseModel):
    titulo_reuniao: str = Field(
        description="Assunto principal ou identificação da reunião"
    )
    data_reuniao: str = Field(description="Data identificada da reunião")
    necessidades_clientes: list[DemandaCliente] = Field(
        description="Item 2.3: SAC, clientes e partes interessadas"
    )
    planejamento_estrategico_2027: list[ItemGenericoSGQ] = Field(
        description="Item 2.2: Mudanças de contexto e metas 2027"
    )
    auditorias: list[ItemGenericoSGQ] = Field(
        description="Item 2.8: Apontamentos de auditorias internas e externas/OCP"
    )
    conformidade_produtos_ensaios: list[ItemGenericoSGQ] = Field(
        description="Item 2.5: Ensaios, laudos de cadeiras e conformidade"
    )
    nao_conformidades_acoes: list[ItemGenericoSGQ] = Field(
        description="Item 2.6: RNCs, falhas de processo e ações corretivas"
    )
    metas_indicadores: list[ItemGenericoSGQ] = Field(
        description="Item 2.4 e 2.7: Objetivos da qualidade e indicadores"
    )
    riscos_e_oportunidades: list[ItemGenericoSGQ] = Field(
        description="Item 2.11 e 2.12: Riscos operacionais e melhorias"
    )
    fornecedores: list[ItemGenericoSGQ] = Field(
        description="Item 2.9: Qualificação e desempenho de fornecedores"
    )
    plano_manutencao: list[ItemGenericoSGQ] = Field(
        description="Item 3.1: Manutenção periódica de moldes e máquinas"
    )
    recursos_investimentos: list[ItemGenericoSGQ] = Field(
        description="Item 2.10 e 3.3: Verbas, pessoal e investimentos"
    )
    alteracoes_documentais: list[ItemGenericoSGQ] = Field(
        description="Item 3.2: Atualização de procedimentos e documentos SGQ"
    )
    acoes_anteriores: list[ItemGenericoSGQ] = Field(
        description="Item 2.1: Status das ações da análise crítica anterior"
    )


# -------------------------------------------------------------
# FUNÇÕES DE BANCO SQL E ARQUIVAMENTO
# -------------------------------------------------------------
def _normalizar_dados(bruto: dict) -> dict:
    base = {k: list(v) for k, v in CATEGORIAS_VAZIAS.items()}
    if isinstance(bruto, dict):
        for chave in base:
            if isinstance(bruto.get(chave), list):
                base[chave] = bruto[chave]
    return base


def carregar_dados() -> dict:
    SessionLocal = obter_session_factory()
    with SessionLocal() as session:
        registro = session.execute(
            select(EstadoSGQModel).where(EstadoSGQModel.id == 1)
        ).scalar_one_or_none()
        if registro is None:
            inicial = _normalizar_dados({})
            novo = EstadoSGQModel(
                id=1,
                dados_json=json.dumps(inicial, ensure_ascii=False),
                atualizado_em=datetime.utcnow(),
            )
            session.add(novo)
            session.commit()
            return inicial
        try:
            return _normalizar_dados(json.loads(registro.dados_json))
        except Exception:
            return _normalizar_dados({})


def salvar_dados(dados: dict) -> None:
    normalizado = _normalizar_dados(dados)
    SessionLocal = obter_session_factory()
    with SessionLocal() as session:
        registro = session.execute(
            select(EstadoSGQModel).where(EstadoSGQModel.id == 1)
        ).scalar_one_or_none()
        payload = json.dumps(normalizado, ensure_ascii=False)
        if registro is None:
            session.add(
                EstadoSGQModel(
                    id=1,
                    dados_json=payload,
                    atualizado_em=datetime.utcnow(),
                )
            )
        else:
            registro.dados_json = payload
            registro.atualizado_em = datetime.utcnow()
        session.commit()


def arquivar_tarefa(tarefa: dict, usuario_email: str = "Desconhecido") -> int:
    data_conclusao = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
    cliente = str(tarefa.get("cliente", "Geral")).strip() or "Geral"
    copia = dict(tarefa)
    copia["data_conclusao"] = data_conclusao
    copia["concluido_por"] = usuario_email

    SessionLocal = obter_session_factory()
    with SessionLocal() as session:
        registro = TarefaConcluidaModel(
            cliente=cliente,
            data_conclusao=data_conclusao,
            concluido_por=usuario_email,
            payload_json=json.dumps(copia, ensure_ascii=False),
            criado_em=datetime.utcnow(),
        )
        session.add(registro)
        session.commit()
        return int(registro.id)


def listar_concluidos() -> list[dict]:
    SessionLocal = obter_session_factory()
    with SessionLocal() as session:
        registros = session.execute(
            select(TarefaConcluidaModel).order_by(TarefaConcluidaModel.id.desc())
        ).scalars().all()
        itens = []
        for r in registros:
            try:
                conteudo = json.loads(r.payload_json)
            except Exception:
                conteudo = {"cliente": r.cliente}
            conteudo.setdefault("cliente", r.cliente)
            conteudo.setdefault("data_conclusao", r.data_conclusao)
            conteudo.setdefault("concluido_por", r.concluido_por)
            conteudo["_sql_id"] = r.id
            itens.append(conteudo)
        return itens


def contar_concluidos() -> int:
    SessionLocal = obter_session_factory()
    with SessionLocal() as session:
        return len(session.execute(select(TarefaConcluidaModel.id)).all())


def limpar_banco_sgq(incluir_concluidos: bool = True) -> None:
    vazio = _normalizar_dados({})
    salvar_dados(vazio)
    if incluir_concluidos:
        SessionLocal = obter_session_factory()
        with SessionLocal() as session:
            session.query(TarefaConcluidaModel).delete()
            session.commit()


# -------------------------------------------------------------
# EXTRAÇÃO MANUAL LOCAL (FALLBACK QUANDO OS MODELOS ESTÃO SOBRECARREGADOS)
# -------------------------------------------------------------
def processar_manualmente(texto_transcricao: str) -> dict:
    resultado = {
        "titulo_reuniao": "Análise Crítica (Processamento Manual Local)",
        "data_reuniao": datetime.now().strftime("%d/%m/%Y"),
        **{k: [] for k in CATEGORIAS_VAZIAS},
    }

    linhas = [
        linha.strip(" -•\t")
        for linha in texto_transcricao.splitlines()
        if linha.strip()
    ]
    clientes_conhecidos = ["Adaplas", "Acquaforte", "Lifeplast"]

    for linha in linhas:
        low = linha.lower()

        match_resp = re.search(
            r"\b(?:com|por)\s+([A-ZÁÉÍÓÚÂÊÔÃÕÇ][a-záéíóúâêôãõç]+)", linha
        )
        responsavel = match_resp.group(1) if match_resp else "A definir"

        match_data = re.search(r"\b\d{2}/\d{2}/\d{4}\b", linha)
        prazo = match_data.group(0) if match_data else "A definir"

        if "alta" in low or "urgên" in low or "urgenc" in low:
            prioridade = "Alta"
        elif "baixa" in low:
            prioridade = "Baixa"
        else:
            prioridade = "Média"

        cliente_encontrado = next(
            (c for c in clientes_conhecidos if c.lower() in low), None
        )
        if cliente_encontrado or "cliente" in low:
            nome_cli = cliente_encontrado or "Cliente"
            resultado["necessidades_clientes"].append({
                "cliente": nome_cli,
                "necessidade": linha,
                "prioridade": prioridade,
                "prazo": prazo,
            })
            continue

        item = {
            "titulo": linha[:80] + ("..." if len(linha) > 80 else ""),
            "detalhes": linha,
            "responsavel": responsavel,
        }

        if "2027" in low or "planejamento" in low:
            resultado["planejamento_estrategico_2027"].append(item)
        elif "auditoria" in low or "ocp" in low:
            resultado["auditorias"].append(item)
        elif (
            "ensaio" in low
            or "laudo" in low
            or "conformidade" in low
            or "estabilidade" in low
        ):
            resultado["conformidade_produtos_ensaios"].append(item)
        elif "rnc" in low or "não conformidade" in low or "rebarba" in low:
            resultado["nao_conformidades_acoes"].append(item)
        elif (
            "manutenção" in low
            or "manutencao" in low
            or "injetora" in low
            or "molde" in low
        ):
            resultado["plano_manutencao"].append(item)
        elif "fornecedor" in low or "resina" in low or "embalagem" in low:
            resultado["fornecedores"].append(item)
        elif (
            "recurso" in low
            or "orçamento" in low
            or "orcamento" in low
            or "verba" in low
            or "contratação" in low
            or "contratacao" in low
            or "paquímetro" in low
            or "paquimetro" in low
        ):
            resultado["recursos_investimentos"].append(item)
        elif "risco" in low:
            resultado["riscos_e_oportunidades"].append(item)
        elif "indicador" in low or "meta" in low:
            resultado["metas_indicadores"].append(item)
        elif "procedimento" in low or "instrução" in low or "etiqueta" in low:
            resultado["alteracoes_documentais"].append(item)
        elif "reunião passada" in low or "anterior" in low:
            resultado["acoes_anteriores"].append(item)
        else:
            resultado["riscos_e_oportunidades"].append(item)

    return resultado


# -------------------------------------------------------------
# PROCESSAMENTO INTELIGENTE COM VÁRIOS MODELOS + FALLBACK MANUAL
# -------------------------------------------------------------
def analisar_transcricao_com_gemini(
    texto_transcricao: str, status_placeholder=None
) -> tuple[dict, str]:
    api_key = obter_api_key()
    if not api_key:
        return (
            processar_manualmente(texto_transcricao),
            "Modo manual ativado (GEMINI_API_KEY não configurada).",
        )

    try:
        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=15000),
        )
    except Exception:
        client = genai.Client(api_key=api_key)

    prompt = f"""
Você é o Auditor Líder e Analista do Sistema de Gestão da Qualidade (SGQ).
Analise a conversa da Reunião de Análise Crítica da Direção e classifique as ideias conforme as categorias do formulário F.PQ.11.01 (requisitos 9.3.2 e 9.3.3 da ISO 9001).
Certifique-se de:
- Extrair todas as necessidades dos clientes para a lista de tarefas/ações imediatas.
- Classificar todas as ideias de longo prazo na pasta de planejamento 2027.
- Distribuir todos os outros tópicos discutidos (ensaios, auditorias, fornecedores, manutenção, recursos, etc.).

CONVERSA/TRANSCRIÇÃO DA REUNIÃO:
---
{texto_transcricao}
---
"""

    modelos_candidatos = [
        "gemini-3.8-flash",
        "gemini-2.5-flash",
    ]

    for modelo in modelos_candidatos:
        if status_placeholder:
            status_placeholder.info(
                f"Tentando modelo `{modelo}` (limite de 15s)..."
            )
        try:
            response = client.models.generate_content(
                model=modelo,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=AtaAnaliseCritica,
                    temperature=0.1,
                ),
            )
            if response and response.text:
                return (
                    json.loads(response.text),
                    f"Processado com o modelo `{modelo}`.",
                )
        except Exception:
            continue

    return (
        processar_manualmente(texto_transcricao),
        "Modelos indisponíveis, sobrecarregados ou sem resposta no tempo limite; distribuição feita manualmente por regras locais.",
    )


# -------------------------------------------------------------
# ESTILO VISUAL METALAB (AZUL-MARINHO TÉCNICO + TABELAS LIMPAS)
# -------------------------------------------------------------
def aplicar_estilo_metalab(logo_uri: str | None) -> None:
    if logo_uri:
        watermark_layer = f"""
        .ml-bg-watermark {{
            position: fixed;
            inset: 0;
            background-image: url("{logo_uri}");
            background-repeat: no-repeat;
            background-position: right 36px bottom 28px;
            background-size: 320px auto;
            opacity: 0.14;
            pointer-events: none;
            z-index: 0;
        }}
        """
    else:
        svg_fallback = (
            "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 240 240'>"
            "<rect x='36' y='28' width='168' height='184' rx='36' fill='none' "
            "stroke='%239FB0D9' stroke-width='14'/>"
            "<circle cx='120' cy='142' r='26' fill='%239FB0D9'/>"
            "<path d='M84 64 L120 96 L156 64' fill='none' stroke='%239FB0D9' "
            "stroke-width='14' stroke-linecap='round' stroke-linejoin='round'/>"
            "</svg>"
        )
        watermark_layer = f"""
        .ml-bg-watermark {{
            position: fixed;
            inset: 0;
            background-image: url("data:image/svg+xml,{svg_fallback}");
            background-repeat: no-repeat;
            background-position: right 40px bottom 32px;
            background-size: 270px 270px;
            opacity: 0.14;
            pointer-events: none;
            z-index: 0;
        }}
        """

    st.markdown(
        f"""
        <style>
            {watermark_layer}

            .stApp {{
                background: radial-gradient(circle at top right, #273B73 0%, #162142 48%, #0F172E 100%);
                color: #F1F5FB;
            }}

            [data-testid="stHeader"] {{
                background: rgba(15, 23, 46, 0.75);
                backdrop-filter: blur(8px);
            }}

            .block-container {{
                position: relative;
                z-index: 1;
                padding-top: 1.4rem;
                padding-bottom: 3rem;
            }}

            [data-testid="stSidebar"] {{
                background: linear-gradient(180deg, #111A36 0%, #1A2852 100%);
                border-right: 1px solid rgba(184, 198, 230, 0.22);
                z-index: 2;
            }}

            [data-testid="stSidebar"] * {{
                color: #E9EEF8;
            }}

            .ml-hero {{
                background: linear-gradient(115deg, rgba(22, 34, 69, 0.94) 0%, rgba(42, 62, 120, 0.92) 60%, rgba(63, 86, 152, 0.88) 100%);
                border: 1px solid rgba(196, 209, 238, 0.32);
                border-radius: 16px;
                padding: 20px 24px;
                margin-bottom: 18px;
                display: flex;
                align-items: center;
                justify-content: space-between;
                gap: 16px;
                box-shadow: 0 12px 30px rgba(6, 11, 26, 0.45);
            }}

            .ml-hero-left {{
                display: flex;
                align-items: center;
                gap: 18px;
            }}

            .ml-logo-badge {{
                width: 76px;
                height: 76px;
                border-radius: 14px;
                border: 1.5px solid rgba(208, 218, 240, 0.55);
                background: #1C2B56;
                display: flex;
                align-items: center;
                justify-content: center;
                overflow: hidden;
                flex-shrink: 0;
            }}

            .ml-logo-badge img {{
                width: 100%;
                height: 100%;
                object-fit: cover;
            }}

            .ml-hero-title {{
                margin: 0;
                font-size: 1.5rem;
                font-weight: 700;
                color: #FFFFFF;
            }}

            .ml-hero-sub {{
                margin: 4px 0 0 0;
                font-size: 0.9rem;
                color: #C8D4EB;
            }}

            .ml-pill {{
                background: rgba(18, 28, 58, 0.75);
                border: 1px solid rgba(196, 209, 238, 0.4);
                color: #E7EEF9;
                padding: 6px 14px;
                border-radius: 999px;
                font-size: 0.8rem;
                font-weight: 600;
                white-space: nowrap;
            }}

            .ml-metric-box {{
                background: rgba(23, 35, 70, 0.86);
                border: 1px solid rgba(176, 192, 228, 0.25);
                border-top: 3px solid #8FA8E0;
                border-radius: 12px;
                padding: 14px 16px;
                margin-bottom: 14px;
                box-shadow: 0 6px 18px rgba(7, 12, 28, 0.3);
            }}

            .ml-metric-title {{
                font-size: 0.74rem;
                letter-spacing: 0.6px;
                text-transform: uppercase;
                color: #AFC0E3;
                font-weight: 700;
            }}

            .ml-metric-num {{
                font-size: 1.55rem;
                font-weight: 800;
                color: #FFFFFF;
                margin-top: 3px;
            }}

            .ml-section-bar {{
                background: rgba(24, 37, 75, 0.88);
                border: 1px solid rgba(176, 192, 228, 0.24);
                border-left: 5px solid #8FA8E0;
                border-radius: 10px;
                padding: 12px 16px;
                margin-bottom: 14px;
            }}

            .ml-section-bar h3 {{
                margin: 0;
                font-size: 1.15rem;
                color: #FFFFFF;
            }}

            .ml-section-bar p {{
                margin: 3px 0 0 0;
                font-size: 0.85rem;
                color: #C3D0EA;
            }}

            div.stButton > button[kind="primary"] {{
                background: linear-gradient(135deg, #3B59A8 0%, #243870 100%);
                color: #FFFFFF;
                border: 1px solid rgba(196, 209, 238, 0.45);
                border-radius: 10px;
                font-weight: 600;
                padding: 0.55rem 1.25rem;
            }}

            div.stButton > button[kind="primary"]:hover {{
                background: linear-gradient(135deg, #4B6CC4 0%, #2E468A 100%);
                color: #FFFFFF;
            }}
        </style>
        <div class="ml-bg-watermark"></div>
        """,
        unsafe_allow_html=True,
    )


def render_tabela_assuntos(
    itens: list[dict],
    vazio_msg: str,
    resp_padrao: str = "A definir",
    filtro_texto: str = "",
) -> None:
    if not itens:
        st.info(vazio_msg)
        return

    filtrados = []
    termo = filtro_texto.strip().lower()
    for item in itens:
        titulo = str(item.get("titulo", "Apontamento SGQ"))
        detalhes = str(item.get("detalhes", ""))
        responsavel = str(item.get("responsavel", resp_padrao))
        if termo and termo not in f"{titulo} {detalhes} {responsavel}".lower():
            continue
        filtrados.append({
            "Assunto": titulo,
            "Responsável": responsavel,
            "Detalhamento": detalhes,
        })

    if not filtrados:
        st.warning("Nenhum assunto corresponde ao filtro digitado.")
        return

    df = pd.DataFrame(filtrados)
    st.dataframe(
        df,
        use_container_width=True,
        hide_index=True,
        column_config={
            "Assunto": st.column_config.TextColumn("Assunto", width="medium"),
            "Responsável": st.column_config.TextColumn("Responsável", width="small"),
            "Detalhamento": st.column_config.TextColumn("Detalhamento", width="large"),
        },
    )


# -------------------------------------------------------------
# INTERFACE DO USUÁRIO STREAMLIT
# -------------------------------------------------------------
logo_uri, caminho_logo_usado = obter_logo_base64()

st.set_page_config(
    page_title="METALAB | Análise Crítica do SGQ (F.PQ.11.01)",
    page_icon=caminho_logo_usado if caminho_logo_usado else "📑",
    layout="wide",
)

aplicar_estilo_metalab(logo_uri)
usuario_ativo = exigir_acesso_corporativo()

banco = carregar_dados()

PASTAS_SGQ = [
    ("📌 Necessidades dos Clientes", "necessidades_clientes"),
    ("🗓️ Planejamento 2027", "planejamento_estrategico_2027"),
    ("🔍 Auditorias (Internas / OCP)", "auditorias"),
    ("🧪 Ensaios & Conformidade", "conformidade_produtos_ensaios"),
    ("⚠️ Não Conformidades (RNC)", "nao_conformidades_acoes"),
    ("🔧 Manutenção de Moldes & Máquinas", "plano_manutencao"),
    ("🚚 Fornecedores", "fornecedores"),
    ("💰 Recursos & Investimentos", "recursos_investimentos"),
    ("📄 SGQ & Outras Pastas", "sgq_outros"),
    ("📥 Inserir Reunião", "inserir_reuniao"),
    ("📁 Arquivos Concluídos", "arquivos_concluidos"),
]


def contar_itens_pasta(chave: str) -> int:
    if chave == "sgq_outros":
        return (
            len(banco.get("alteracoes_documentais", []))
            + len(banco.get("metas_indicadores", []))
            + len(banco.get("riscos_e_oportunidades", []))
            + len(banco.get("acoes_anteriores", []))
        )
    if chave == "arquivos_concluidos":
        return contar_concluidos()
    if chave == "inserir_reuniao":
        return 0
    return len(banco.get(chave, []))


with st.sidebar:
    if logo_uri:
        st.image(logo_uri, use_container_width=True)
    else:
        st.markdown("### METALAB")
        st.caption("LABORATÓRIO DE ENSAIOS")

    st.caption(f"Utilizador: `{usuario_ativo}`")
    if st.button("Sair / Trocar conta"):
        st.session_state.pop("usuario_metalab_email", None)
        st.session_state.pop("usuario_metalab_expira", None)
        if hasattr(st, "logout"):
            try:
                st.logout()
            except Exception:
                pass
        st.rerun()

    st.divider()
    st.markdown("**Navegação SGQ — F.PQ.11.01**")

    opcoes_menu = [
        f"{rotulo} ({contar_itens_pasta(chave)})"
        if chave not in ("inserir_reuniao",)
        else rotulo
        for rotulo, chave in PASTAS_SGQ
    ]
    escolha_menu = st.radio(
        "Selecione a pasta ou ação:",
        options=opcoes_menu,
        index=0,
        label_visibility="collapsed",
    )
    indice_pasta = opcoes_menu.index(escolha_menu)
    _, pasta_ativa = PASTAS_SGQ[indice_pasta]

    st.divider()
    filtro_busca = st.text_input(
        "Filtrar assuntos por palavra/nome:",
        placeholder="Ex.: Marcos, ensaio, 2027...",
    )
    if caminho_logo_usado:
        st.caption(f"Imagem ativa: `{os.path.basename(caminho_logo_usado)}`")
    else:
        st.caption("Coloque `Meta lab .jpeg` na pasta do `app.py` para usar a foto.")

qtd_clientes = len(banco.get("necessidades_clientes", []))
qtd_2027 = len(banco.get("planejamento_estrategico_2027", []))
qtd_rnc_aud = len(banco.get("nao_conformidades_acoes", [])) + len(
    banco.get("auditorias", [])
)
qtd_concluidos = contar_concluidos()

logo_html = (
    f'<div class="ml-logo-badge"><img src="{logo_uri}" alt="Logo Metalab"/></div>'
    if logo_uri
    else '<div class="ml-logo-badge"><span style="font-weight:800;font-size:1.15rem;color:#E5ECF8;">ML</span></div>'
)

st.markdown(
    f"""
    <div class="ml-hero">
        <div class="ml-hero-left">
            {logo_html}
            <div>
                <h1 class="ml-hero-title">METALAB — Análise Crítica do SGQ</h1>
                <p class="ml-hero-sub">Laboratório de Ensaios • Gestão de atas e deliberações • Formulário F.PQ.11.01 (ISO 9001)</p>
            </div>
        </div>
        <div class="ml-pill">METALAB • SGQ</div>
    </div>
    """,
    unsafe_allow_html=True,
)

k1, k2, k3, k4 = st.columns(4)
with k1:
    st.markdown(
        f'<div class="ml-metric-box"><div class="ml-metric-title">Clientes Pendentes</div><div class="ml-metric-num">{qtd_clientes}</div></div>',
        unsafe_allow_html=True,
    )
with k2:
    st.markdown(
        f'<div class="ml-metric-box"><div class="ml-metric-title">Metas Planejamento 2027</div><div class="ml-metric-num">{qtd_2027}</div></div>',
        unsafe_allow_html=True,
    )
with k3:
    st.markdown(
        f'<div class="ml-metric-box"><div class="ml-metric-title">RNCs & Auditorias</div><div class="ml-metric-num">{qtd_rnc_aud}</div></div>',
        unsafe_allow_html=True,
    )
with k4:
    st.markdown(
        f'<div class="ml-metric-box"><div class="ml-metric-title">Arquivos Concluídos</div><div class="ml-metric-num">{qtd_concluidos}</div></div>',
        unsafe_allow_html=True,
    )

# 0. NECESSIDADES DOS CLIENTES
if pasta_ativa == "necessidades_clientes":
    st.markdown(
        """
        <div class="ml-section-bar">
            <h3>📌 Necessidades dos Clientes</h3>
            <p>Marque o checkbox da linha para concluir e arquivar automaticamente no banco de concluídos.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    demandas = banco.get("necessidades_clientes", [])
    if not demandas:
        st.info("Nenhuma demanda pendente de clientes no momento.")
    else:
        termo = filtro_busca.strip().lower()
        linhas_visiveis = []
        for idx, d in enumerate(demandas):
            texto_busca = f"{d.get('cliente', '')} {d.get('necessidade', '')} {d.get('prioridade', '')} {d.get('prazo', '')}".lower()
            if termo and termo not in texto_busca:
                continue
            linhas_visiveis.append((idx, d))

        if not linhas_visiveis:
            st.warning("Nenhuma demanda de cliente corresponde ao filtro.")
        else:
            indices_concluidos = []
            for idx, d in linhas_visiveis:
                c_check, c_cli, c_nec, c_prio, c_prazo = st.columns([0.55, 1.8, 4.3, 1.15, 1.3])
                with c_check:
                    marcado = st.checkbox("", key=f"cli_{idx}_{d.get('cliente', 'cli')}")
                with c_cli:
                    st.markdown(f"**{d.get('cliente', 'Não informado')}**")
                with c_nec:
                    st.write(d.get("necessidade", ""))
                with c_prio:
                    prioridade = d.get("prioridade", "Média")
                    cor = (
                        "red"
                        if prioridade == "Alta"
                        else "orange" if prioridade == "Média" else "green"
                    )
                    st.markdown(f":{cor}[**{prioridade}**]")
                with c_prazo:
                    st.caption(d.get("prazo", "A definir"))
                st.divider()
                if marcado:
                    indices_concluidos.append(idx)

            if indices_concluidos:
                for i in sorted(indices_concluidos, reverse=True):
                    item_resolvido = banco["necessidades_clientes"].pop(i)
                    reg_id = arquivar_tarefa(item_resolvido, usuario_email=usuario_ativo)
                    st.success(
                        f"Demanda de {item_resolvido.get('cliente', 'Cliente')} arquivada no banco SQL (ID #{reg_id})."
                    )
                salvar_dados(banco)
                st.rerun()

# 1. PLANEJAMENTO 2027
elif pasta_ativa == "planejamento_estrategico_2027":
    st.markdown(
        """
        <div class="ml-section-bar">
            <h3>🗓️ Planejamento Estratégico 2027</h3>
            <p>Metas de longo prazo, expansão e iniciativas estratégicas identificadas nas reuniões.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    render_tabela_assuntos(
        banco.get("planejamento_estrategico_2027", []),
        "Nenhuma meta cadastrada.",
        "Equipe / Diretoria",
        filtro_busca,
    )

# 2. AUDITORIAS
elif pasta_ativa == "auditorias":
    st.markdown(
        """
        <div class="ml-section-bar">
            <h3>🔍 Auditorias (Internas e Externas / OCP)</h3>
            <p>Apontamentos, constatações e planos de acompanhamento de auditorias.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    render_tabela_assuntos(
        banco.get("auditorias", []),
        "Nenhum apontamento de auditoria registrado.",
        "Qualidade",
        filtro_busca,
    )

# 3. ENSAIOS & CONFORMIDADE
elif pasta_ativa == "conformidade_produtos_ensaios":
    st.markdown(
        """
        <div class="ml-section-bar">
            <h3>🧪 Conformidade de Produto e Relatórios de Ensaio</h3>
            <p>Resultados de ensaios laboratoriais, laudos técnicos e conformidade de lotes.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    render_tabela_assuntos(
        banco.get("conformidade_produtos_ensaios", []),
        "Nenhum item de ensaio ou conformidade registrado.",
        "Laboratório",
        filtro_busca,
    )

# 4. NÃO CONFORMIDADES
elif pasta_ativa == "nao_conformidades_acoes":
    st.markdown(
        """
        <div class="ml-section-bar">
            <h3>⚠️ Não Conformidades e Ações Corretivas (RNC)</h3>
            <p>Registros de não conformidade, causas e ações corretivas/preventivas.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    render_tabela_assuntos(
        banco.get("nao_conformidades_acoes", []),
        "Nenhuma não conformidade registrada.",
        "SGQ",
        filtro_busca,
    )

# 5. MANUTENÇÃO
elif pasta_ativa == "plano_manutencao":
    st.markdown(
        """
        <div class="ml-section-bar">
            <h3>🔧 Plano de Manutenção de Moldes e Máquinas</h3>
            <p>Manutenções preventivas, corretivas e intervenções em moldes e equipamentos.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    render_tabela_assuntos(
        banco.get("plano_manutencao", []),
        "Nenhum item de manutenção registrado.",
        "Manutenção",
        filtro_busca,
    )

# 6. FORNECEDORES
elif pasta_ativa == "fornecedores":
    st.markdown(
        """
        <div class="ml-section-bar">
            <h3>🚚 Desempenho e Avaliação de Fornecedores</h3>
            <p>Prazos de entrega, qualidade de insumos e avaliações de fornecedores.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    render_tabela_assuntos(
        banco.get("fornecedores", []),
        "Nenhum apontamento de fornecedores registrado.",
        "Compras / Qualidade",
        filtro_busca,
    )

# 7. RECURSOS & INVESTIMENTOS
elif pasta_ativa == "recursos_investimentos":
    st.markdown(
        """
        <div class="ml-section-bar">
            <h3>💰 Recursos, Pessoal e Infraestrutura</h3>
            <p>Orçamentos, compras de instrumentos, calibrações, contratações e estrutura.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    render_tabela_assuntos(
        banco.get("recursos_investimentos", []),
        "Nenhum recurso ou investimento registrado.",
        "Diretoria",
        filtro_busca,
    )

# 8. SGQ & OUTRAS PASTAS
elif pasta_ativa == "sgq_outros":
    st.markdown(
        """
        <div class="ml-section-bar">
            <h3>📄 SGQ — Documentos, Metas, Riscos e Ações Anteriores</h3>
            <p>Visão consolidada dos demais itens de gestão do formulário F.PQ.11.01.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    st.markdown("#### Documentos e Procedimentos")
    render_tabela_assuntos(
        banco.get("alteracoes_documentais", []),
        "Nenhuma alteração documental registrada.",
        "SGQ",
        filtro_busca,
    )
    st.markdown("#### Metas e Indicadores")
    render_tabela_assuntos(
        banco.get("metas_indicadores", []),
        "Nenhuma meta ou indicador registrado.",
        "SGQ",
        filtro_busca,
    )
    st.markdown("#### Riscos e Oportunidades")
    render_tabela_assuntos(
        banco.get("riscos_e_oportunidades", []),
        "Nenhum risco ou oportunidade registrado.",
        "SGQ",
        filtro_busca,
    )
    st.markdown("#### Acompanhamento de Ações Anteriores")
    render_tabela_assuntos(
        banco.get("acoes_anteriores", []),
        "Nenhuma ação anterior registrada.",
        "Qualidade",
        filtro_busca,
    )

# 9. INSERIR REUNIÃO
elif pasta_ativa == "inserir_reuniao":
    st.markdown(
        """
        <div class="ml-section-bar">
            <h3>📥 Processar Nova Ata ou Transcrição de Reunião</h3>
            <p>Cole a transcrição ou ata para classificar automaticamente nas pastas do SGQ.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    if "ultimo_aviso_reuniao" in st.session_state:
        st.success(st.session_state.pop("ultimo_aviso_reuniao"))

    texto_transcricao = st.text_area(
        "Cole aqui a transcrição completa da reunião:", height=250
    )
    if st.button("🚀 Distribuir Assuntos pelas Pastas", type="primary"):
        if not texto_transcricao.strip():
            st.warning("Insira o texto da reunião.")
        else:
            status_box = st.empty()
            try:
                with st.spinner("Processando reunião..."):
                    resultado, origem = analisar_transcricao_com_gemini(
                        texto_transcricao, status_placeholder=status_box
                    )
                status_box.empty()
                for chave, lista_itens in resultado.items():
                    if chave in banco and isinstance(lista_itens, list):
                        banco[chave].extend(lista_itens)
                salvar_dados(banco)
                st.session_state["ultimo_aviso_reuniao"] = (
                    f"Reunião distribuída e salva no banco SQL com sucesso! ({origem})"
                )
                st.rerun()
            except Exception as e:
                status_box.empty()
                st.error(f"Erro ao processar reunião: {e}")

    st.divider()
    st.markdown("#### Limpar Dados do Sistema")
    st.caption(
        "Remove os itens distribuídos nas pastas do SGQ. Marque a confirmação para habilitar o botão."
    )
    apagar_concluidos = st.checkbox(
        "Também apagar o histórico em Arquivos Concluídos",
        value=True,
        key="chk_apagar_concluidos",
    )
    confirmar_limpeza = st.checkbox(
        "Confirmo que desejo limpar os dados de teste do SGQ",
        key="chk_confirmar_limpeza",
    )

    if st.button(
        "🗑️ Limpar Tudo Agora",
        disabled=not confirmar_limpeza,
    ):
        try:
            limpar_banco_sgq(incluir_concluidos=apagar_concluidos)
            st.session_state.pop("chk_confirmar_limpeza", None)
            st.session_state["ultimo_aviso_reuniao"] = (
                "Base do SGQ limpa com sucesso! Todos os contadores voltaram a zero."
            )
            st.rerun()
        except Exception as e:
            st.error(f"Erro ao limpar dados: {e}")

# 10. PASTA DE CONCLUÍDOS
elif pasta_ativa == "arquivos_concluidos":
    st.markdown(
        """
        <div class="ml-section-bar">
            <h3>📁 Arquivos de Tarefas Concluídas</h3>
            <p>Histórico de demandas de clientes concluídas e arquivadas no banco SQL.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    concluidos = listar_concluidos()
    if not concluidos:
        st.info("Nenhuma demanda arquivada ainda.")
    else:
        for conteudo in concluidos:
            with st.expander(
                f"✅ {conteudo.get('cliente', 'Geral')} — Finalizado em {conteudo.get('data_conclusao', '')} por {conteudo.get('concluido_por', '')}"
            ):
                st.json(conteudo)