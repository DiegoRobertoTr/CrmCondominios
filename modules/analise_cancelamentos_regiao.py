"""
Módulo: Análise Detalhada de Cancelamentos por Região
=====================================================
Módulo independente que reutiliza a mesma planilha do módulo de Relatórios Condomínios
(abas 'Dados', 'Condominios' e 'Base Parcelas') e oferece análise detalhada de cancelamentos
por Região (Zona Oeste, Zona Norte, etc.) com filtro de período próprio.

Persistência:
- Planilha lida uma única vez (engine calamine quando disponível).
- Aba 'Base Parcelas' salva como Parquet no GridFS.
- Metadados e clientes/condomínios salvos no MongoDB (coleção própria do módulo).
- Registros sanitizados (NaT/NaN -> None, timestamps naive, numpy -> Python) antes do insert.
- Inserção em lotes de 5.000 registros (evita limite de 16 MB do MongoDB).
- Recarrega automaticamente em sessões futuras.

Acesso: exclusivo para perfil 'admin'.
"""
import streamlit as st
import pandas as pd
import numpy as np
import plotly.express as px
from datetime import datetime, timedelta
import io
import calendar
import warnings
from pymongo import MongoClient, ASCENDING, DESCENDING
from pymongo.errors import ServerSelectionTimeoutError, ConnectionFailure
from gridfs import GridFS
from urllib.parse import quote_plus

warnings.filterwarnings('ignore')

# ==================== CONFIGURAÇÃO DO MÓDULO ====================
MODULE_NAME = 'analise_cancelamentos_regiao'
COLECOES = {
    'clientes': f'{MODULE_NAME}_clientes',
    'condominios': f'{MODULE_NAME}_condominios',
    'meta': f'{MODULE_NAME}_meta',
}
PARCELAS_GRIDFS_MODULE = f'{MODULE_NAME}_parcelas'

# Nomes reais das abas usados no módulo de Relatórios Condomínios
ABAS_ESPERADAS = {
    'clientes': ['Dados', 'Clientes', 'Cliente'],
    'condominios': ['Condominios', 'Condomínios', 'Condominio', 'Condomínio'],
    'parcelas': ['Base Parcelas', 'Parcelas', 'Parcela'],
}

# Colunas obrigatórias (mesmas do relatorios_condominios.py)
COLUNAS_OBRIGATORIAS_CLIENTES = ['CONDOMANIO', 'STATUS ACESSO']
COLUNAS_OBRIGATORIAS_CONDOMINIOS = ['ID', 'Condomínio', 'Apartamentos', 'Região']

MESES_PT = {
    1: 'Janeiro', 2: 'Fevereiro', 3: 'Março', 4: 'Abril',
    5: 'Maio', 6: 'Junho', 7: 'Julho', 8: 'Agosto',
    9: 'Setembro', 10: 'Outubro', 11: 'Novembro', 12: 'Dezembro'
}

# ==================== CONEXÃO MONGODB ====================
@st.cache_resource
def _init_mongo():
    try:
        uri = st.secrets.get("MONGO_URI")
        if not uri:
            mongo_cfg = st.secrets.get("mongo", {})
            username = mongo_cfg.get("MONGO_USERNAME")
            password = mongo_cfg.get("MONGO_PASSWORD")
            cluster = mongo_cfg.get("MONGO_CLUSTER_URL")
            database = mongo_cfg.get("MONGO_DATABASE", "tracecom_crm")
            if not all([username, password, cluster]):
                st.error("🚨 Credenciais MongoDB incompletas nos Secrets.")
                st.stop()
            uri = f"mongodb+srv://{quote_plus(username)}:{quote_plus(password)}@{cluster}/{database}?retryWrites=true&w=majority"
        client = MongoClient(uri, serverSelectionTimeoutMS=5000, connectTimeoutMS=5000)
        client.admin.command('ping')
        database_name = st.secrets.get("mongo", {}).get("MONGO_DATABASE", "tracecom_crm")
        db = client[database_name]
        _criar_indices(db)
        return db
    except (ServerSelectionTimeoutError, ConnectionFailure) as e:
        st.error(f"❌ Falha ao conectar ao MongoDB: {e}")
        st.stop()
    except Exception as e:
        st.error(f"❌ Erro inesperado ao conectar: {e}")
        st.stop()


def _criar_indices(db):
    try:
        db[COLECOES['clientes']].create_index([("_import_batch", ASCENDING)])
        db[COLECOES['condominios']].create_index([("_import_batch", ASCENDING)])
        db[COLECOES['meta']].create_index([("timestamp", DESCENDING)])
        db[COLECOES['meta']].create_index([("batch_id", ASCENDING)])
    except Exception as e:
        print(f"⚠️ Aviso ao criar índices: {e}")


def _get_gridfs(db):
    return GridFS(db)


# ==================== HELPERS ====================
def _formatar_numero_br(valor):
    try:
        if pd.isna(valor):
            return "0"
        return f"{int(round(float(valor))):,}".replace(",", ".")
    except Exception:
        return str(valor)


def _identificar_coluna_data(df):
    for col in df.columns:
        cl = col.lower()
        if 'data' in cl and 'cadastro' in cl:
            return col
    for col in df.columns:
        if 'data' in col.lower():
            return col
    return None


def _identificar_coluna_cancelamento(df):
    possiveis = [
        'data cancelamento', 'data_cancelamento', 'dt_cancelamento',
        'cancelamento', 'data desativacao', 'data_desativacao',
        'data cancel', 'dt_cancel', 'data de cancelamento',
        'data cancelado', 'cancelado em'
    ]
    for col in df.columns:
        cl = col.lower().strip()
        for p in possiveis:
            if p in cl:
                return col
    return None


def _classificar_status_serie(serie):
    s = serie.fillna('').astype(str).str.lower().str.strip()
    s = s.str.normalize('NFKD').str.encode('ascii', errors='ignore').str.decode('utf-8')
    return np.where(
        s.str.contains('cancel|desativ|inativo|encerrado|churn', na=False),
        'Desativado',
        np.where(s.str.contains('ativo|ativado|em uso|normal|ok', na=False), 'Ativo', 'Outro')
    )


# ==================== SANITIZAÇÃO (MongoDB / Parquet) ====================
def _sanitizar_registro(registro: dict) -> dict:
    """
    Sanitiza um registro (dict) para ser compatível com o BSON do MongoDB:
      - NaT / NaN / inf -> None
      - Timestamps com timezone -> datetime naive (UTC removido)
      - numpy scalars -> tipos nativos do Python
      - Period / Interval / Categorical -> string
    """
    def _conv(v):
        if v is None:
            return None

        # pandas NaT / NaN
        try:
            if pd.isna(v):
                return None
        except (TypeError, ValueError):
            pass

        # datetime / Timestamp
        if isinstance(v, (pd.Timestamp, datetime)):
            try:
                if pd.isna(v):
                    return None
                # Remove timezone (converte para naive)
                if getattr(v, 'tzinfo', None) is not None:
                    v = v.tz_convert(None) if hasattr(v, 'tz_convert') else v.replace(tzinfo=None)
                if hasattr(v, 'to_pydatetime'):
                    v = v.to_pydatetime()
                return v.replace(tzinfo=None) if getattr(v, 'tzinfo', None) is not None else v
            except Exception:
                return None

        # numpy scalars
        if isinstance(v, np.generic):
            try:
                v = v.item()
            except Exception:
                return str(v)

        # float inf
        if isinstance(v, float):
            if np.isinf(v) or np.isnan(v):
                return None
            return v

        # Period / Interval
        if isinstance(v, (pd.Period, pd.Interval)):
            return str(v)

        # Tipos básicos
        if isinstance(v, (str, int, float, bool)):
            return v

        # Listas / tuplas / dicts (recursivo)
        if isinstance(v, (list, tuple)):
            return [_conv(x) for x in v]
        if isinstance(v, dict):
            return {k: _conv(val) for k, val in v.items()}

        # Fallback: string
        return str(v)

    return {k: _conv(v) for k, v in registro.items()}


def _inserir_em_lotes(colecao, df: pd.DataFrame, tamanho_lote: int = 5000):
    """
    Insere um DataFrame no MongoDB em lotes, sanitizando cada registro.
    Evita estourar o limite de 16 MB por documento e erros de serialização.
    """
    if df is None or df.empty:
        return 0

    total = 0
    registros = df.to_dict('records')
    for i in range(0, len(registros), tamanho_lote):
        lote = registros[i:i + tamanho_lote]
        lote_sanitizado = [_sanitizar_registro(r) for r in lote]
        if lote_sanitizado:
            colecao.insert_many(lote_sanitizado, ordered=False)
            total += len(lote_sanitizado)
    return total


def _sanitizar_dataframe_para_parquet(df: pd.DataFrame) -> pd.DataFrame:
    """
    Sanitiza um DataFrame para ser salvo em Parquet (pyarrow):
      - Colunas de data com NaT são mantidas como datetime (Parquet aceita null)
      - Colunas object com tipos mistos são convertidas para string
    """
    df = df.copy()
    df.columns = [str(c) for c in df.columns]

    for col in df.columns:
        s = df[col]
        if pd.api.types.is_datetime64_any_dtype(s) or s.dtype != object:
            continue
        tipo = pd.api.types.infer_dtype(s, skipna=True)
        if tipo in ("datetime", "datetime64", "date"):
            df[col] = pd.to_datetime(s, errors="coerce")
        elif tipo in ("integer", "floating", "mixed-integer-float", "string", "boolean", "empty"):
            continue
        else:
            df[col] = s.where(s.isna(), s.astype(str))

    return df


# ==================== LEITURA OTIMIZADA DO EXCEL ====================
def _abrir_excel(arquivo):
    """
    Abre a planilha UMA única vez (o pd.ExcelFile é reaproveitado para todas as abas).
    Usa o engine 'calamine' (bem mais rápido que openpyxl) quando disponível; caso contrário
    cai para o engine padrão.
    """
    try:
        arquivo.seek(0)
        return pd.ExcelFile(arquivo, engine="calamine")
    except Exception:
        arquivo.seek(0)
        return pd.ExcelFile(arquivo)


def _has_calamine():
    try:
        import python_calamine  # noqa: F401
        return True
    except Exception:
        return False


# ==================== PERSISTÊNCIA ====================
def _salvar_planilha(db, df_clientes, df_condominios, df_parcelas, nome_arquivo):
    """Salva os dados no MongoDB/GridFS e retorna o batch_id."""
    batch_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')

    # Limpa lotes anteriores do módulo
    db[COLECOES['clientes']].delete_many({"module": MODULE_NAME})
    db[COLECOES['condominios']].delete_many({"module": MODULE_NAME})
    db[COLECOES['meta']].delete_many({"module": MODULE_NAME})

    # Clientes
    df_cli = df_clientes.copy()
    df_cli['module'] = MODULE_NAME
    df_cli['_import_batch'] = batch_id
    _inserir_em_lotes(db[COLECOES['clientes']], df_cli)

    # Condomínios
    df_cond = df_condominios.copy()
    df_cond['module'] = MODULE_NAME
    df_cond['_import_batch'] = batch_id
    _inserir_em_lotes(db[COLECOES['condominios']], df_cond)

    # Parcelas -> Parquet no GridFS
    parcelas_file_id = None
    if df_parcelas is not None and not df_parcelas.empty:
        try:
            import pyarrow  # noqa: F401
            df_parc_sanitizado = _sanitizar_dataframe_para_parquet(df_parcelas)
            buffer = io.BytesIO()
            df_parc_sanitizado.to_parquet(buffer, index=False)
            buffer.seek(0)
            parcelas_file_id = _get_gridfs(db).put(
                buffer.getvalue(),
                filename=f"parcelas_{batch_id}.parquet",
                module=PARCELAS_GRIDFS_MODULE,
                batch_id=batch_id,
            )
        except Exception as e:
            st.warning(f"⚠️ Não foi possível salvar parcelas como Parquet: {e}")

    # Metadados
    db[COLECOES['meta']].insert_one({
        "module": MODULE_NAME,
        "batch_id": batch_id,
        "nome_arquivo": nome_arquivo,
        "timestamp": datetime.now(),
        "total_clientes": len(df_clientes),
        "total_condominios": len(df_condominios),
        "total_parcelas": len(df_parcelas) if df_parcelas is not None else 0,
        "parcelas_file_id": parcelas_file_id,
    })

    return batch_id


def _carregar_planilha(db):
    """Carrega os dados do MongoDB/GridFS. Retorna (clientes, condominios, parcelas, meta) ou None."""
    meta = db[COLECOES['meta']].find_one(sort=[("timestamp", -1)])
    if not meta:
        return None

    batch_id = meta.get("batch_id")

    cli_docs = list(db[COLECOES['clientes']].find(
        {"_import_batch": batch_id}, {"_id": 0}
    ).batch_size(5000))
    cond_docs = list(db[COLECOES['condominios']].find(
        {"_import_batch": batch_id}, {"_id": 0}
    ).batch_size(5000))

    df_clientes = pd.DataFrame(cli_docs)
    df_condominios = pd.DataFrame(cond_docs)

    # Parcelas do GridFS
    df_parcelas = pd.DataFrame()
    parcelas_file_id = meta.get("parcelas_file_id")
    if parcelas_file_id:
        try:
            grid_out = _get_gridfs(db).get(parcelas_file_id)
            df_parcelas = pd.read_parquet(io.BytesIO(grid_out.read()))
        except Exception as e:
            st.warning(f"⚠️ Não foi possível ler as parcelas: {e}")

    # Remove colunas de controle
    for df in (df_clientes, df_condominios):
        for c in ['module', '_import_batch']:
            if c in df.columns:
                df.drop(columns=[c], inplace=True)

    return df_clientes, df_condominios, df_parcelas, meta


def _processar_upload(arquivo):
    """
    Lê a planilha enviada e retorna (df_clientes, df_condominios, df_parcelas).
    Reconhece os nomes reais das abas usados no módulo de Relatórios Condomínios:
      - 'Dados'         -> clientes
      - 'Condominios'   -> condomínios
      - 'Base Parcelas' -> parcelas
    Com fallback para variações de nome (Clientes, Condomínio, Parcelas, etc.).
    """
    # Abre a planilha uma única vez (calamine quando disponível)
    xls = _abrir_excel(arquivo)
    sheet_names = xls.sheet_names

    def _find_sheet(candidatos_exatos, palavras_chave):
        # 1) Tenta match exato (case-insensitive)
        for s in sheet_names:
            if s.strip().lower() in [c.lower() for c in candidatos_exatos]:
                return s
        # 2) Tenta match por palavra-chave
        for s in sheet_names:
            sl = s.strip().lower()
            if any(k in sl for k in palavras_chave):
                return s
        return None

    sheet_cli = _find_sheet(
        ABAS_ESPERADAS['clientes'],
        ["dados", "clientes", "cliente"]
    )
    sheet_cond = _find_sheet(
        ABAS_ESPERADAS['condominios'],
        ["condominio", "condomínio", "condominios"]
    )
    sheet_parc = _find_sheet(
        ABAS_ESPERADAS['parcelas'],
        ["parcela", "parcelas", "base parcelas"]
    )

    df_clientes = xls.parse(sheet_cli) if sheet_cli else pd.DataFrame()
    df_condominios = xls.parse(sheet_cond) if sheet_cond else pd.DataFrame()
    df_parcelas = xls.parse(sheet_parc) if sheet_parc else pd.DataFrame()

    return df_clientes, df_condominios, df_parcelas


def _validar_colunas_obrigatorias(df_clientes, df_condominios):
    """
    Valida as colunas obrigatórias nas abas de clientes e condomínios.
    Retorna (ok: bool, mensagem: str).
    """
    faltando_cli = [c for c in COLUNAS_OBRIGATORIAS_CLIENTES if c not in df_clientes.columns]
    faltando_cond = [c for c in COLUNAS_OBRIGATORIAS_CONDOMINIOS if c not in df_condominios.columns]

    if faltando_cli or faltando_cond:
        partes = []
        if faltando_cli:
            partes.append(f"- Aba 'Dados' (clientes): faltando {faltando_cli}")
        if faltando_cond:
            partes.append(f"- Aba 'Condominios': faltando {faltando_cond}")
        return False, "❌ Colunas obrigatórias ausentes:\n" + "\n".join(partes)

    return True, ""


# ==================== ANÁLISE ====================
def _analisar_cancelamentos_por_regiao(df_clientes, df_condominios, data_inicio, data_fim, regioes_filtro=None):
    if df_clientes is None or df_clientes.empty or df_condominios is None or df_condominios.empty:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    cli = df_clientes.copy()
    cond = df_condominios.copy()

    if 'CONDOMANIO' in cli.columns:
        cli['CONDOMANIO'] = pd.to_numeric(cli['CONDOMANIO'], errors='coerce').fillna(0).astype(int)
    if 'ID' in cond.columns:
        cond['ID'] = pd.to_numeric(cond['ID'], errors='coerce').fillna(0).astype(int)

    if regioes_filtro and 'Região' in cond.columns:
        cond = cond[cond['Região'].isin(regioes_filtro)].copy()
        if cond.empty:
            return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    data_cancel_col = _identificar_coluna_cancelamento(cli)
    if data_cancel_col is None:
        data_cancel_col = _identificar_coluna_data(cli)
        if data_cancel_col is None:
            return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    cli[data_cancel_col] = pd.to_datetime(cli[data_cancel_col], errors='coerce')
    cli['status_classificacao'] = _classificar_status_serie(cli.get('STATUS ACESSO', pd.Series()))

    df_cancelados = cli[cli['status_classificacao'] == 'Desativado'].copy()
    if df_cancelados.empty:
        s = cli['STATUS ACESSO'].fillna('').astype(str).str.lower()
        df_cancelados = cli[s.str.contains('cancelado|cancelamento|desativado|inativo|encerrado|churn', na=False)].copy()

    if df_cancelados.empty:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    df_cancelados = df_cancelados.dropna(subset=[data_cancel_col])
    df_cancelados = df_cancelados[
        (df_cancelados[data_cancel_col] >= data_inicio) &
        (df_cancelados[data_cancel_col] <= data_fim)
    ].copy()

    if df_cancelados.empty:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    df_cancelados['ano_mes'] = df_cancelados[data_cancel_col].dt.to_period('M')
    df_cancelados['mes_num'] = df_cancelados[data_cancel_col].dt.month
    df_cancelados['ano'] = df_cancelados[data_cancel_col].dt.year
    df_cancelados['mes_nome_pt'] = df_cancelados['mes_num'].map(MESES_PT)

    df_cancelados = df_cancelados.merge(
        cond[['ID', 'Condomínio', 'Região']].drop_duplicates(),
        left_on='CONDOMANIO', right_on='ID', how='left', suffixes=('', '_cond')
    )
    df_cancelados['Condomínio'] = df_cancelados['Condomínio'].fillna(df_cancelados['CONDOMANIO'].astype(str))
    df_cancelados['Região'] = df_cancelados['Região'].fillna('N/A')

    df_cancelados['mes_label'] = df_cancelados.apply(
        lambda r: f"{r['mes_nome_pt']}/{r['ano']}" if pd.notna(r['mes_nome_pt']) else f"Mês {r['mes_num']}",
        axis=1
    )

    # Pivô por Região x Mês
    pivot = df_cancelados.pivot_table(
        index='Região', columns='mes_label', values='CONDOMANIO', aggfunc='count', fill_value=0
    )
    colunas_ordenadas = []
    for ano in sorted(df_cancelados['ano'].unique()):
        for mes in range(1, 13):
            label = f"{MESES_PT[mes]}/{ano}"
            if label in pivot.columns:
                colunas_ordenadas.append(label)
    for col in pivot.columns:
        if col not in colunas_ordenadas:
            colunas_ordenadas.append(col)
    pivot = pivot[colunas_ordenadas]
    pivot['Total Período'] = pivot.sum(axis=1)
    pivot = pivot.sort_values('Total Período', ascending=False).reset_index()

    # Resumo por região
    df_resumo_regiao = df_cancelados.groupby('Região').agg(
        total_cancelamentos=('CONDOMANIO', 'count'),
        total_condominios=('Condomínio', 'nunique'),
        media_mensal=('ano_mes', lambda x: x.value_counts().mean())
    ).reset_index().sort_values('total_cancelamentos', ascending=False)

    mes_mais = df_cancelados.groupby(['Região', 'mes_label']).size().reset_index(name='count')
    if not mes_mais.empty:
        idx = mes_mais.groupby('Região')['count'].idxmax()
        mes_mais = mes_mais.loc[idx][['Região', 'mes_label']].rename(columns={'mes_label': 'mes_mais_cancelamentos'})
        df_resumo_regiao = df_resumo_regiao.merge(mes_mais, on='Região', how='left')

    return pivot, df_cancelados, df_resumo_regiao


# ==================== UI ====================
def render_analise_cancelamentos_regiao():
    # 🔒 Verificação de perfil (redundante, mas garante acesso só admin)
    perfil = st.session_state.get("perfil", "")
    if perfil != "admin":
        st.error("🚫 Acesso restrito ao administrador.")
        return

    st.markdown(
        "<h1 style='font-size:28px;font-weight:bold;color:#2c3e50;'>"
        "🗺️ Análise Detalhada de Cancelamentos por Região</h1>",
        unsafe_allow_html=True,
    )
    st.caption("Análise de cancelamentos por Região (Zona Oeste, Zona Norte, etc.) com filtro de período próprio.")

    db = _init_mongo()

    # ---------- CARREGAR DADOS PERSISTIDOS ----------
    if 'acr_dados_carregados' not in st.session_state:
        st.session_state.acr_dados_carregados = False
        st.session_state.acr_clientes = None
        st.session_state.acr_condominios = None
        st.session_state.acr_parcelas = None
        st.session_state.acr_meta = None

    if not st.session_state.acr_dados_carregados:
        with st.spinner("🔄 Carregando dados salvos..."):
            carregado = _carregar_planilha(db)
        if carregado:
            cli, cond, parc, meta = carregado
            st.session_state.acr_clientes = cli
            st.session_state.acr_condominios = cond
            st.session_state.acr_parcelas = parc
            st.session_state.acr_meta = meta
            st.session_state.acr_dados_carregados = True

    # ---------- UPLOAD ----------
    with st.expander("📤 Importar / Atualizar Planilha", expanded=not st.session_state.acr_dados_carregados):
        st.markdown(
            "Envie a **mesma planilha** usada no módulo de Relatórios Condomínios "
            "(abas **Dados**, **Condominios** e **Base Parcelas**)."
        )
        arquivo = st.file_uploader(
            "Selecione a planilha (.xlsx)",
            type=["xlsx", "xls"],
            key="acr_upload"
        )
        if arquivo is not None:
            if st.button("✅ Processar e Salvar", key="acr_btn_processar", type="primary"):
                with st.spinner("🔄 Lendo e salvando planilha..."):
                    try:
                        df_cli, df_cond, df_parc = _processar_upload(arquivo)

                        if df_cli.empty or df_cond.empty:
                            st.error(
                                "❌ A planilha precisa conter as abas **'Dados'** (clientes) e "
                                "**'Condominios'** (condomínios), conforme o padrão do módulo de "
                                "Relatórios Condomínios."
                            )
                        else:
                            ok, msg = _validar_colunas_obrigatorias(df_cli, df_cond)
                            if not ok:
                                st.error(msg)
                            else:
                                batch_id = _salvar_planilha(db, df_cli, df_cond, df_parc, arquivo.name)
                                st.success(f"✅ Planilha salva com sucesso! (batch {batch_id})")
                                st.session_state.acr_dados_carregados = False
                                st.rerun()
                    except Exception as e:
                        st.error(f"❌ Erro ao processar planilha: {e}")
                        st.exception(e)

        if st.session_state.acr_meta:
            meta = st.session_state.acr_meta
            st.info(
                f"📦 **Último lote:** {meta.get('nome_arquivo', 'N/A')} · "
                f"👥 {_formatar_numero_br(meta.get('total_clientes', 0))} clientes · "
                f"🏢 {_formatar_numero_br(meta.get('total_condominios', 0))} condomínios · "
                f"💳 {_formatar_numero_br(meta.get('total_parcelas', 0))} parcelas"
            )

    if not st.session_state.acr_dados_carregados:
        st.warning("⚠️ Nenhum dado carregado. Faça o upload da planilha acima.")
        return

    df_clientes = st.session_state.acr_clientes
    df_condominios = st.session_state.acr_condominios

    if df_condominios is None or df_condominios.empty or 'Região' not in df_condominios.columns:
        st.error("❌ Base de condomínios inválida ou sem coluna 'Região'.")
        return

    # ---------- FILTROS ----------
    st.markdown("### 🎛️ Filtros")
    col_f1, col_f2 = st.columns([2, 2])

    with col_f1:
        periodo_preset = st.selectbox(
            "📅 Período:",
            options=[
                "Último trimestre",
                "Último semestre",
                "Último ano",
                "Últimos 2 anos",
                "Ano atual",
                "Personalizado",
                "Todos os dados"
            ],
            index=1,
            key="acr_periodo_preset"
        )

    with col_f2:
        regioes_disponiveis = sorted(df_condominios['Região'].dropna().unique().tolist())
        regioes_selecionadas = st.multiselect(
            "📍 Filtrar por Região (opcional):",
            options=regioes_disponiveis,
            default=[],
            key="acr_regioes_filtro",
            help="Deixe vazio para incluir todas as regiões."
        )

    hoje = datetime.now().replace(tzinfo=None)
    if periodo_preset == "Personalizado":
        col_d1, col_d2 = st.columns(2)
        with col_d1:
            d_ini = st.date_input("Data inicial:", value=(hoje - timedelta(days=180)).date(), key="acr_data_ini")
        with col_d2:
            d_fim = st.date_input("Data final:", value=hoje.date(), key="acr_data_fim")
        data_inicio = datetime.combine(d_ini, datetime.min.time())
        data_fim = datetime.combine(d_fim, datetime.max.time())
    else:
        data_fim = hoje
        if periodo_preset == "Último trimestre":
            data_inicio = data_fim - timedelta(days=90)
        elif periodo_preset == "Último semestre":
            data_inicio = data_fim - timedelta(days=180)
        elif periodo_preset == "Último ano":
            data_inicio = data_fim - timedelta(days=365)
        elif periodo_preset == "Últimos 2 anos":
            data_inicio = data_fim - timedelta(days=730)
        elif periodo_preset == "Ano atual":
            data_inicio = datetime(data_fim.year, 1, 1)
        else:
            data_inicio = datetime(2020, 1, 1)

    st.info(f"📅 Período: **{data_inicio.strftime('%d/%m/%Y')}** até **{data_fim.strftime('%d/%m/%Y')}**")
    if regioes_selecionadas:
        st.info(f"📍 Regiões filtradas: **{', '.join(regioes_selecionadas)}**")

    # ---------- ANÁLISE ----------
    with st.spinner("🔄 Analisando cancelamentos por região..."):
        pivot, df_detalhado, df_resumo = _analisar_cancelamentos_por_regiao(
            df_clientes, df_condominios, data_inicio, data_fim,
            regioes_filtro=regioes_selecionadas if regioes_selecionadas else None
        )

    if df_detalhado.empty:
        st.warning("⚠️ Nenhum cancelamento encontrado no período selecionado.")
        return

    colunas_meses = [c for c in pivot.columns if c not in ('Região', 'Total Período')]

    # ---------- KPIs GERAIS ----------
    total_cancel = df_resumo['total_cancelamentos'].sum()
    total_regioes = len(df_resumo)
    media_por_regiao = total_cancel / total_regioes if total_regioes > 0 else 0

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("🚫 Total Cancelamentos", _formatar_numero_br(total_cancel))
    c2.metric("🗺️ Regiões Afetadas", _formatar_numero_br(total_regioes))
    c3.metric("📊 Média por Região", f"{media_por_regiao:.1f}")
    c4.metric("🏢 Condomínios Afetados", _formatar_numero_br(df_detalhado['Condomínio'].nunique()))

    st.markdown("---")

    # ---------- RANKING DE REGIÕES ----------
    st.markdown("### 📊 Ranking de Regiões por Cancelamento")
    fig_rank = px.bar(
        df_resumo.sort_values('total_cancelamentos', ascending=True),
        x='total_cancelamentos', y='Região', orientation='h',
        color='total_cancelamentos', color_continuous_scale='Reds',
        title='Total de Cancelamentos por Região', text='total_cancelamentos'
    )
    fig_rank.update_traces(texttemplate='%{text}', textposition='outside')
    fig_rank.update_layout(height=420, coloraxis_showscale=False)
    st.plotly_chart(fig_rank, use_container_width=True, config={'displayModeBar': False})

    st.dataframe(
        df_resumo,
        use_container_width=True,
        column_config={
            'total_cancelamentos': st.column_config.NumberColumn('Total Cancelamentos', format='%d'),
            'total_condominios': st.column_config.NumberColumn('Condomínios', format='%d'),
            'media_mensal': st.column_config.NumberColumn('Média Mensal', format='%.1f'),
            'mes_mais_cancelamentos': st.column_config.TextColumn('Mês com Mais Cancel.'),
        }
    )

    st.markdown("---")

    # ---------- ANÁLISE DETALHADA POR REGIÃO ----------
    st.markdown("### 🔍 Análise Detalhada por Região")

    regiao_select = st.selectbox(
        "Selecione uma região para análise detalhada:",
        options=df_resumo['Região'].tolist(),
        key="acr_regiao_select"
    )

    if regiao_select:
        reg_data = df_resumo[df_resumo['Região'] == regiao_select].iloc[0]
        col_d1, col_d2, col_d3, col_d4 = st.columns(4)
        col_d1.metric("🚫 Total Cancelamentos", _formatar_numero_br(reg_data['total_cancelamentos']))
        col_d2.metric("📊 Média Mensal", f"{reg_data.get('media_mensal', 0):.1f}")
        col_d3.metric("📅 Mês com Mais Cancel.", reg_data.get('mes_mais_cancelamentos', 'N/A'))
        col_d4.metric("🏢 Condomínios Afetados", _formatar_numero_br(reg_data.get('total_condominios', 0)))

        df_reg_evol = df_detalhado[df_detalhado['Região'] == regiao_select].copy()
        if not df_reg_evol.empty:
            evol = df_reg_evol.groupby('mes_label').size().reset_index(name='cancelamentos')
            evol['ordem'] = evol['mes_label'].apply(lambda x: colunas_meses.index(x) if x in colunas_meses else 999)
            evol = evol.sort_values('ordem')

            fig_reg = px.bar(
                evol, x='mes_label', y='cancelamentos',
                title=f'📊 Cancelamentos Mensais - {regiao_select}',
                labels={'mes_label': 'Mês', 'cancelamentos': 'Cancelamentos'},
                color='cancelamentos', color_continuous_scale='Reds', text='cancelamentos'
            )
            fig_reg.update_traces(texttemplate='%{text}', textposition='outside')
            fig_reg.update_layout(height=350, coloraxis_showscale=False, xaxis_tickangle=-45)
            st.plotly_chart(fig_reg, use_container_width=True, config={'displayModeBar': False})

            with st.expander(f"📋 Detalhamento por Condomínio da região {regiao_select}"):
                detalhe = df_reg_evol.groupby('Condomínio').agg(
                    total=('CONDOMANIO', 'count'),
                    meses_ativos=('mes_label', 'nunique')
                ).reset_index().sort_values('total', ascending=False)
                st.dataframe(
                    detalhe,
                    use_container_width=True,
                    column_config={
                        'Condomínio': st.column_config.TextColumn('Condomínio'),
                        'total': st.column_config.NumberColumn('Total Cancelamentos', format='%d'),
                        'meses_ativos': st.column_config.NumberColumn('Meses com Cancel.', format='%d'),
                    }
                )

    st.markdown("---")

    # ---------- TABELA PIVÔ + HEATMAP ----------
    st.markdown("### 📋 Tabela Pivô e Heatmap por Região")
    vis = st.radio("Visualização:", ["📋 Tabela Pivô", "🔥 Heatmap"], horizontal=True, key="acr_vis")

    if vis == "📋 Tabela Pivô":
        st.dataframe(
            pivot,
            use_container_width=True,
            height=min(600, 40 + 35 * len(pivot)),
            column_config={c: st.column_config.NumberColumn(c, format='%d', width='small')
                           for c in pivot.columns if c != 'Região'}
        )
    else:
        df_hm = pivot.set_index('Região')[colunas_meses]
        fig_hm = px.imshow(
            df_hm,
            labels=dict(x='Mês', y='Região', color='Cancelamentos'),
            color_continuous_scale='Reds', aspect='auto', text_auto=True,
            title='🔥 Heatmap de Cancelamentos por Região'
        )
        fig_hm.update_layout(height=max(400, len(df_hm) * 40), xaxis_tickangle=-45)
        st.plotly_chart(fig_hm, use_container_width=True, config={'displayModeBar': False})

    # ---------- EXPORTAÇÃO ----------
    st.markdown("---")
    st.markdown("### 📎 Exportar")
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        pivot.to_excel(writer, sheet_name='Pivot_Regiao_Mes', index=False)
        df_resumo.to_excel(writer, sheet_name='Resumo_Regiao', index=False)
        df_detalhado.to_excel(writer, sheet_name='Detalhamento', index=False)
    output.seek(0)
    st.download_button(
        "📥 Exportar Análise por Região (Excel)",
        output,
        f"cancelamentos_regiao_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True
    )
