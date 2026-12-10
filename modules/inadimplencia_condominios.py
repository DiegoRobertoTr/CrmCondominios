"""
Módulo: Inadimplência Condomínios
==================================
Análise dedicada de inadimplência (atrasos financeiros) por condomínio e por zona/região.

Funcionalidades:
- Filtro inteligente: selecione a visão por Condomínio, Bairro ou Zona/Região
- Botão "🔄 Carregar Últimos Dados do Banco" na tela inicial para restaurar dados do MongoDB/GridFS.
- Filtro de período (presets + personalizado)
- Seleção dinâmica (todos pré-selecionados, ou subconjunto)
- Evolução mensal da inadimplência por condomínio (linhas, heatmap e tabela pivô)
- Evolução por zona/região no mesmo período
- KPIs, rankings e exportação Excel
"""
import streamlit as st
import pandas as pd
import numpy as np
import plotly.express as px
import plotly.graph_objects as go
from datetime import datetime, timedelta
from urllib.parse import quote_plus
import io
import calendar
import warnings
import importlib

warnings.filterwarnings('ignore')

# ==================== CONSTANTES ====================
MESES_PT = {
    1: 'Jan', 2: 'Fev', 3: 'Mar', 4: 'Abr', 5: 'Mai', 6: 'Jun',
    7: 'Jul', 8: 'Ago', 9: 'Set', 10: 'Out', 11: 'Nov', 12: 'Dez'
}
MESES_PT_LONGO = {
    1: 'Janeiro', 2: 'Fevereiro', 3: 'Março', 4: 'Abril',
    5: 'Maio', 6: 'Junho', 7: 'Julho', 8: 'Agosto',
    9: 'Setembro', 10: 'Outubro', 11: 'Novembro', 12: 'Dezembro'
}
STATUS_IGNORAR_SET = {
    'cancelado', 'cancelada', 'cancelados', 'canceladas',
    'isento', 'isenta', 'isentos', 'isentas',
    'estornado', 'estornada', 'estornados', 'estornadas'
}

PARCELAS_GRIDFS_MODULE = 'condominios_parcelas'
COLECAO_DADOS_PROCESSADOS = 'condominios_relatorios'
COLECAO_METADADOS = 'condominios_meta'


# ==================== HELPERS ====================

def _normalizar_status(serie: pd.Series) -> pd.Series:
    s = serie.fillna('').astype(str).str.lower().str.strip()
    s = s.str.normalize('NFKD').str.encode('ascii', errors='ignore').str.decode('utf-8')
    return s


def _identificar_coluna_data(df: pd.DataFrame):
    for col in df.columns:
        cl = col.lower()
        if 'data' in cl and 'cadastro' in cl:
            return col
    for col in df.columns:
        if 'data' in col.lower():
            return col
    return None


def _formatar_numero_br(n):
    try:
        return f"{int(n):,}".replace(",", ".")
    except Exception:
        return str(n)


def _formatar_moeda_br(v):
    try:
        return f"R$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    except Exception:
        return str(v)


def _dataframe_disponivel() -> bool:
    return (
        st.session_state.get('condominios_dados_clientes') is not None
        and st.session_state.get('condominios_dados_condominios') is not None
        and st.session_state.get('condominios_dados_parcelas') is not None
    )


# ==================== RESTAURAÇÃO DE DADOS ====================

def _mongo_client():
    from pymongo import MongoClient
    try:
        u = st.secrets["mongo"]["MONGO_USERNAME"]
        p = st.secrets["mongo"]["MONGO_PASSWORD"]
        c = st.secrets["mongo"]["MONGO_CLUSTER_URL"]
    except KeyError:
        u = st.secrets.get("MONGO_USERNAME", "")
        p = st.secrets.get("MONGO_PASSWORD", "")
        c = st.secrets.get("MONGO_CLUSTER_URL", "cluster0.6eywlbl.mongodb.net")
    uri = f"mongodb+srv://{quote_plus(u)}:{quote_plus(p)}@{c}/?retryWrites=true&w=majority&appName=Cluster0"
    return MongoClient(uri)


def _restaurar_dados_do_mongodb():
    try:
        from bson import ObjectId
        from gridfs import GridFS
        import pyarrow.parquet as pq

        # TENTATIVA 1: Módulo de relatórios
        try:
            rel = importlib.import_module("modules.relatorios_condominios")
            funcoes_busca = ['carregar_dados_existentes', 'carregar_ultimo_batch', 'carregar_dados_processados', 'recarregar_dados']
            for fn_nome in funcoes_busca:
                if hasattr(rel, fn_nome):
                    fn = getattr(rel, fn_nome)
                    try:
                        fn()
                    except TypeError:
                        pass
                    if st.session_state.get('condominios_dados_clientes') is not None:
                        return True, "✅ Dados restaurados via rotina interna de Relatórios Condomínios."
        except Exception:
            pass

        # TENTATIVA 2: Acesso direto
        client = _mongo_client()
        db = client.crm_db
        
        meta = None
        for col_meta in ['condominios_meta', 'meta', 'relatorios_meta', 'condominios_metadados']:
            meta = db[col_meta].find_one(sort=[("timestamp", -1)])
            if meta: break
        
        df_clientes = pd.DataFrame()
        for col_dados in ['condominios_relatorios', 'clientes_condominios', 'condominios_clientes']:
            cursor = db[col_dados].find({}, {"_id": 0}).limit(200000)
            df_temp = pd.DataFrame(list(cursor))
            if not df_temp.empty and 'CONDOMANIO' in df_temp.columns:
                df_clientes = df_temp[df_temp['CONDOMANIO'].notna()].copy()
                if not df_clientes.empty: break

        df_condominios = pd.DataFrame()
        for col_dados in ['condominios_relatorios', 'condominios_base', 'condominios_info']:
            cursor = db[col_dados].find({}, {"_id": 0}).limit(200000)
            df_temp = pd.DataFrame(list(cursor))
            if not df_temp.empty and 'Condomínio' in df_temp.columns:
                df_condominios = df_temp[df_temp['Condomínio'].notna()].copy()
                if not df_condominios.empty: break

        fs = GridFS(db)
        parquet_files = list(db['fs.files'].find().sort("uploadDate", -1))
        df_parcelas = pd.DataFrame()
        file_id = None
        for pf in parquet_files:
            nome = pf.get('filename', '')
            if 'parcela' in nome.lower() or pf.get('metadata', {}).get('module') == 'condominios_parcelas':
                file_id = pf['_id']
                break
        if not file_id and parquet_files:
            file_id = parquet_files[0]['_id']

        if file_id:
            grid_out = fs.get(file_id)
            df_parcelas = pq.read_table(grid_out).to_pandas()

        if df_clientes.empty and df_condominios.empty:
            return False, "❌ Dados de Clientes e Condomínios não encontrados no MongoDB."
        if df_parcelas.empty:
            return False, "❌ Arquivo Parquet (Base Parcelas) não encontrado no GridFS."

        st.session_state['condominios_dados_clientes'] = df_clientes
        st.session_state['condominios_dados_condominios'] = df_condominios
        st.session_state['condominios_dados_parcelas'] = df_parcelas
        st.session_state['condominios_file_id'] = file_id
        st.session_state['condominios_meta'] = meta
        st.session_state['condominios_processado'] = True

        return True, (
            f"✅ Dados carregados direto do MongoDB! "
            f"Clientes: {len(df_clientes):,} · Condomínios: {len(df_condominios):,} · "
            f"Parcelas: {len(df_parcelas):,}".replace(",", ".")
        )

    except Exception as e:
        return False, f"❌ Erro ao restaurar dados: {str(e)}"


# ==================== CÁLCULO PRINCIPAL ====================

@st.cache_data(ttl=300, show_spinner=False)
def _calcular_inadimplencia_evolutiva(
    _clientes_hash, _condominios_hash, _parcelas_hash,
    data_inicio_iso: str, data_fim_iso: str,
    condominios_ids: tuple, dias_atraso_minimo: int,
):
    df_clientes = st.session_state.get('condominios_dados_clientes')
    df_condominios = st.session_state.get('condominios_dados_condominios')
    df_parcelas = st.session_state.get('condominios_dados_parcelas')

    if df_clientes is None or df_parcelas is None or df_condominios is None:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    data_inicio = datetime.fromisoformat(data_inicio_iso)
    data_fim = datetime.fromisoformat(data_fim_iso)

    cli = df_clientes.copy()
    cond = df_condominios.copy()
    parc = df_parcelas.copy()

    if 'CONDOMANIO' not in cli.columns:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    cli['CONDOMANIO'] = pd.to_numeric(cli['CONDOMANIO'], errors='coerce').fillna(0).astype(int)
    cli['ID'] = pd.to_numeric(cli['ID'], errors='coerce').fillna(0).astype(int)
    cond['ID'] = pd.to_numeric(cond['ID'], errors='coerce').fillna(0).astype(int)

    if condominios_ids:
        cond = cond[cond['ID'].isin(list(condominios_ids))]
        cli = cli[cli['CONDOMANIO'].isin(list(condominios_ids))]

    if cond.empty or cli.empty:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    status_cli = _normalizar_status(cli.get('STATUS ACESSO', pd.Series()))
    cli['_is_ativo'] = status_cli.str.contains(
        'ativo|ativado|em uso|normal|ok', na=False
    ) & ~status_cli.str.contains('cancel|desativ|inativo|bloq|suspens', na=False)

    col_id_p = 'ID' if 'ID' in parc.columns else None
    col_venc = 'DATA DO VENCIMENTO' if 'DATA DO VENCIMENTO' in parc.columns else None
    col_status_p = 'STATUS' if 'STATUS' in parc.columns else None
    col_valor = 'VALOR' if 'VALOR' in parc.columns else None

    if not all([col_id_p, col_venc, col_status_p, col_valor]):
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    parc[col_id_p] = pd.to_numeric(parc[col_id_p], errors='coerce').fillna(0).astype(int)
    parc[col_venc] = pd.to_datetime(parc[col_venc], errors='coerce')
    parc[col_valor] = pd.to_numeric(parc[col_valor], errors='coerce').fillna(0.0)
    parc['_status_norm'] = _normalizar_status(parc[col_status_p])
    parc['_is_a_receber'] = parc['_status_norm'].str.contains('a receber|areceber', na=False)
    parc['_is_ignorar'] = parc['_status_norm'].isin(STATUS_IGNORAR_SET)
    parc = parc[~parc['_is_ignorar'] & parc[col_venc].notna()].copy()

    if parc.empty:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    mapa_cli_cond = cli[['ID', 'CONDOMANIO', '_is_ativo']].drop_duplicates('ID')
    total_ativos_por_cond = (
        mapa_cli_cond[mapa_cli_cond['_is_ativo']]
        .groupby('CONDOMANIO').size().rename('clientes_ativos')
    )

    mapa_cond_nome = dict(zip(cond['ID'], cond['Condomínio'])) if 'Condomínio' in cond.columns else {}
    mapa_cond_regiao = dict(zip(cond['ID'], cond['Região'])) if 'Região' in cond.columns else {}

    parcelas_areceber = parc[parc['_is_a_receber']].copy()
    parcelas_areceber = parcelas_areceber.merge(
        mapa_cli_cond[['ID', 'CONDOMANIO']], on='ID', how='inner'
    )

    resultados = []
    cursor = data_inicio.replace(day=1)
    while cursor <= data_fim:
        ultimo_dia = calendar.monthrange(cursor.year, cursor.month)[1]
        fim_mes = datetime(cursor.year, cursor.month, ultimo_dia)
        data_limite_venc = fim_mes - timedelta(days=dias_atraso_minimo)

        mask_venc = (
            (parcelas_areceber[col_venc] <= data_limite_venc)
            & (parcelas_areceber[col_venc] <= fim_mes)
        )
        pv = parcelas_areceber[mask_venc]

        if not pv.empty:
            agg = pv.groupby('CONDOMANIO').agg(
                clientes_inadimplentes=('ID', 'nunique'),
                parcelas_vencidas=(col_valor, 'size'),
                valor_em_atraso=(col_valor, 'sum'),
            ).reset_index()
        else:
            agg = pd.DataFrame(columns=[
                'CONDOMANIO', 'clientes_inadimplentes', 'parcelas_vencidas', 'valor_em_atraso'
            ])

        todos = pd.DataFrame({'CONDOMANIO': cond['ID'].tolist()})
        agg = todos.merge(agg, on='CONDOMANIO', how='left').fillna({
            'clientes_inadimplentes': 0, 'parcelas_vencidas': 0, 'valor_em_atraso': 0.0,
        })
        agg['clientes_ativos'] = agg['CONDOMANIO'].map(total_ativos_por_cond).fillna(0).astype(int)
        agg['taxa_inadimplencia'] = np.where(
            agg['clientes_ativos'] > 0,
            agg['clientes_inadimplentes'] / agg['clientes_ativos'] * 100, 0.0
        ).round(2)
        agg['Condomínio'] = agg['CONDOMANIO'].map(mapa_cond_nome).fillna(agg['CONDOMANIO'].astype(str))
        agg['Região'] = agg['CONDOMANIO'].map(mapa_cond_regiao).fillna('N/A')
        agg['ano'] = cursor.year
        agg['mes'] = cursor.month
        agg['mes_label'] = f"{MESES_PT[cursor.month]}/{cursor.year}"
        agg['periodo'] = cursor.strftime('%Y-%m')

        resultados.append(agg)
        cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)

    if not resultados:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    df_evolutivo = pd.concat(resultados, ignore_index=True)

    df_consolidado = df_evolutivo.groupby(['CONDOMANIO', 'Condomínio', 'Região'], as_index=False).agg(
        clientes_ativos=('clientes_ativos', 'last'),
        media_clientes_inadimplentes=('clientes_inadimplentes', 'mean'),
        media_taxa_inadimplencia=('taxa_inadimplencia', 'mean'),
        max_taxa_inadimplencia=('taxa_inadimplencia', 'max'),
        valor_total_acumulado=('valor_em_atraso', 'sum'),
        meses_analisados=('periodo', 'nunique'),
    ).round({
        'media_clientes_inadimplentes': 1,
        'media_taxa_inadimplencia': 2,
        'max_taxa_inadimplencia': 2,
        'valor_total_acumulado': 2,
    }).sort_values('media_taxa_inadimplencia', ascending=False).reset_index(drop=True)

    df_regiao = df_evolutivo.groupby(['periodo', 'mes_label', 'Região'], as_index=False).agg(
        clientes_ativos=('clientes_ativos', 'sum'),
        clientes_inadimplentes=('clientes_inadimplentes', 'sum'),
        valor_em_atraso=('valor_em_atraso', 'sum'),
        num_condominios=('CONDOMANIO', 'nunique'),
    )
    df_regiao['taxa_inadimplencia'] = np.where(
        df_regiao['clientes_ativos'] > 0,
        df_regiao['clientes_inadimplentes'] / df_regiao['clientes_ativos'] * 100, 0.0
    ).round(2)

    return df_evolutivo, df_consolidado, df_regiao


# ==================== UI ====================

def render_inadimplencia_condominios():
    st.markdown(
        "<h1 style='font-size:28px;font-weight:bold;color:#2c3e50;'>"
        "💸 Inadimplência Condomínios</h1>",
        unsafe_allow_html=True,
    )
    st.caption(
        "Análise de atrasos financeiros por condomínio e por zona/região. "
        "Utiliza a base de parcelas já importada no módulo de Relatórios Condomínios."
    )

    # ---------- TELA DE CARREGAMENTO ----------
    if not _dataframe_disponivel():
        st.warning(
            "⚠️ **Base de dados não carregada nesta sessão.**\n\n"
            "Se você já importou a planilha no módulo **Relatórios Condomínios**, "
            "clique no botão abaixo para restaurar os dados do banco de dados (MongoDB/GridFS) "
            "sem precisar reenviar o arquivo."
        )

        col_b1, col_b2 = st.columns([2, 3])
        with col_b1:
            if st.button("🔄 Carregar Últimos Dados do Banco", type="primary", use_container_width=True):
                with st.spinner("🔍 Buscando dados no MongoDB/GridFS..."):
                    ok, msg = _restaurar_dados_do_mongodb()
                if ok:
                    st.success(msg)
                    st.rerun()
                else:
                    st.error(msg)
        with col_b2:
            st.info(
                "💡 **Prefere reenviar o arquivo?** "
                "Vá em **Relatórios Condomínios** → Importar planilha. "
                "Depois volte aqui — os dados serão lidos automaticamente."
            )
        return

    # ---------- DADOS DISPONÍVEIS ----------
    df_clientes = st.session_state['condominios_dados_clientes']
    df_condominios = st.session_state['condominios_dados_condominios']

    if df_condominios is None or df_condominios.empty or 'ID' not in df_condominios.columns:
        st.error("❌ Base de condomínios inválida ou vazia.")
        return

    st.markdown("### 🎛️ Filtros")
    col_p1, col_p2 = st.columns([2, 2])
    with col_p1:
        periodo_preset = st.selectbox(
            "📅 Período de análise:",
            options=["Último trimestre", "Último semestre", "Último ano",
                     "Últimos 2 anos", "Ano atual", "Personalizado"],
            index=1, key="inad_periodo_preset",
        )
    with col_p2:
        dias_atraso_minimo = st.slider(
            "⏱️ Dias mínimos de atraso para considerar inadimplente",
            min_value=1, max_value=120, value=30, step=5,
            key="inad_dias_atraso",
            help="Uma parcela 'A Receber' só conta como inadimplente se estiver vencida há pelo menos N dias."
        )

    hoje = datetime.now().replace(tzinfo=None)
    if periodo_preset == "Personalizado":
        col_d1, col_d2 = st.columns(2)
        with col_d1:
            d_ini = st.date_input("Data inicial:", value=(hoje - timedelta(days=180)).date(), key="inad_data_ini")
        with col_d2:
            d_fim = st.date_input("Data final:", value=hoje.date(), key="inad_data_fim")
        data_inicio = datetime.combine(d_ini, datetime.min.time())
        data_fim = datetime.combine(d_fim, datetime.max.time())
    else:
        data_fim = hoje
        mapa_dias = {"Último trimestre": 90, "Último semestre": 180, "Último ano": 365, "Últimos 2 anos": 730}
        if periodo_preset == "Ano atual":
            data_inicio = datetime(hoje.year, 1, 1)
        else:
            data_inicio = data_fim - timedelta(days=mapa_dias[periodo_preset])

    st.info(
        f"📅 Período: **{data_inicio.strftime('%d/%m/%Y')}** até "
        f"**{data_fim.strftime('%d/%m/%Y')}** · "
        f"⏱️ Atraso mínimo: **{dias_atraso_minimo} dias**"
    )

    # ==========================================
    # FILTRO INTELIGENTE (Condomínio / Bairro / Zona)
    # ==========================================
    st.markdown("### 🏢 Seleção de Escopo")
    
    col_v1, col_v2 = st.columns([1, 2])
    with col_v1:
        tipo_filtro = st.radio(
            "Filtrar por:",
            options=["Condomínio", "Bairro", "Zona/Região"],
            horizontal=True,
            key="inad_tipo_filtro"
        )
    
    # Verifica se as colunas existem na base, se não, usa fallback
    col_bairro = 'Bairro' if 'Bairro' in df_condominios.columns else ('BAIRRO' if 'BAIRRO' in df_condominios.columns else None)
    col_regiao = 'Região' if 'Região' in df_condominios.columns else ('Zona' if 'Zona' in df_condominios.columns else None)

    with col_v2:
        if tipo_filtro == "Condomínio":
            cond_sorted = df_condominios.sort_values('Condomínio')
            todos_escopos = list(cond_sorted['Condomínio'].astype(str).unique())
            label_multiselect = "Selecione os condomínios (todos pré-selecionados):"
        elif tipo_filtro == "Bairro" and col_bairro:
            todos_escopos = sorted(df_condominios[col_bairro].dropna().astype(str).unique().tolist())
            label_multiselect = "Selecione os bairros (todos pré-selecionados):"
        elif tipo_filtro == "Zona/Região" and col_regiao:
            todos_escopos = sorted(df_condominios[col_regiao].dropna().astype(str).unique().tolist())
            label_multiselect = "Selecione as zonas/regiões (todas pré-selecionadas):"
        else:
            st.warning(f"⚠️ A coluna de {tipo_filtro} não foi encontrada na base de condomínios.")
            todos_escopos = []
            label_multiselect = "Nenhuma opção disponível"

        # Se mudou o tipo de filtro, reseta a seleção anterior
        chave_multiselect = f"inad_escopo_{tipo_filtro.lower().replace('/', '_')}"
        if chave_multiselect not in st.session_state:
            st.session_state[chave_multiselect] = todos_escopos

        # Garante que se os dados mudarem, os selecionados não fiquem "órfãos"
        selecionados = [s for s in st.session_state[chave_multiselect] if s in todos_escopos]
        
        escopos_selecionados = st.multiselect(
            label_multiselect,
            options=todos_escopos, 
            default=selecionados,
            key=chave_multiselect
        )
        
        # Atualiza o session_state para persistir a escolha
        st.session_state[chave_multiselect] = escopos_selecionados

    col_btn1, col_btn2 = st.columns(2)
    with col_btn1:
        if st.button("✅ Selecionar Todos", use_container_width=True):
            st.session_state[chave_multiselect] = todos_escopos
            st.rerun()
    with col_btn2:
        if st.button("🗑️ Limpar Seleção", use_container_width=True):
            st.session_state[chave_multiselect] = []
            st.rerun()

    if not escopos_selecionados:
        st.warning(f"⚠️ Selecione ao menos um item em {tipo_filtro}.")
        return

    # Converte os selecionados para lista de IDs de condomínios
    if tipo_filtro == "Condomínio":
        mapa_nome_id = dict(zip(df_condominios['Condomínio'].astype(str), df_condominios['ID'].astype(int)))
        ids_selecionados = tuple(sorted({mapa_nome_id[n] for n in escopos_selecionados}))
    elif tipo_filtro == "Bairro" and col_bairro:
        df_sel = df_condominios[df_condominios[col_bairro].astype(str).isin(escopos_selecionados)]
        ids_selecionados = tuple(sorted(df_sel['ID'].astype(int).unique()))
    elif tipo_filtro == "Zona/Região" and col_regiao:
        df_sel = df_condominios[df_condominios[col_regiao].astype(str).isin(escopos_selecionados)]
        ids_selecionados = tuple(sorted(df_sel['ID'].astype(int).unique()))
    else:
        ids_selecionados = tuple()

    if not ids_selecionados:
        st.warning("⚠️ Nenhum condomínio encontrado com os filtros selecionados.")
        return

    # ---------- CÁLCULO ----------
    with st.spinner("🔄 Calculando evolução da inadimplência..."):
        df_evolutivo, df_consolidado, df_regiao = _calcular_inadimplencia_evolutiva(
            _clientes_hash=id(df_clientes),
            _condominios_hash=id(df_condominios),
            _parcelas_hash=id(st.session_state['condominios_dados_parcelas']),
            data_inicio_iso=data_inicio.isoformat(),
            data_fim_iso=data_fim.isoformat(),
            condominios_ids=ids_selecionados,
            dias_atraso_minimo=dias_atraso_minimo,
        )

    if df_evolutivo.empty:
        st.warning(
            "⚠️ Nenhum dado de inadimplência encontrado no período selecionado. "
            "Verifique se há parcelas 'A Receber' na base."
        )
        return

    st.markdown("---")
    st.markdown("### 📌 Visão Geral do Período")
    ultimo_mes = df_evolutivo[df_evolutivo['periodo'] == df_evolutivo['periodo'].max()]
    total_inad_ultimo = int(ultimo_mes['clientes_inadimplentes'].sum())
    total_ativos_ultimo = int(ultimo_mes['clientes_ativos'].sum())
    taxa_ultimo = (total_inad_ultimo / total_ativos_ultimo * 100) if total_ativos_ultimo > 0 else 0.0
    valor_total = df_evolutivo['valor_em_atraso'].sum()

    primeiro_mes = df_evolutivo[df_evolutivo['periodo'] == df_evolutivo['periodo'].min()]
    tax_ini = primeiro_mes['taxa_inadimplencia'].mean() if not primeiro_mes.empty else 0
    tax_fim = ultimo_mes['taxa_inadimplencia'].mean() if not ultimo_mes.empty else 0
    delta_taxa = tax_fim - tax_ini

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("🏢 Condomínios analisados", len(df_consolidado))
    c2.metric("📉 Taxa média inadimplência (últ. mês)", f"{taxa_ultimo:.1f}%",
              delta=f"{delta_taxa:+.1f} p.p. vs início")
    c3.metric("👥 Clientes inadimplentes (últ. mês)", _formatar_numero_br(total_inad_ultimo))
    c4.metric("💰 Valor acumulado em atraso", _formatar_moeda_br(valor_total))

    st.markdown("---")
    st.markdown("### 📈 Evolução da Inadimplência por Condomínio")
    visualizacao = st.radio(
        "Visualização:",
        options=["📊 Linhas (taxa %)", "🔥 Heatmap (taxa %)", "📋 Tabela Pivô"],
        horizontal=True, key="inad_visualizacao_cond",
    )

    pivot_taxa = df_evolutivo.pivot_table(
        index='Condomínio', columns='mes_label', values='taxa_inadimplencia',
        aggfunc='mean', fill_value=0,
    )
    ordem_meses = (
        df_evolutivo[['periodo', 'mes_label']].drop_duplicates()
        .sort_values('periodo')['mes_label'].tolist()
    )
    pivot_taxa = pivot_taxa.reindex(columns=[c for c in ordem_meses if c in pivot_taxa.columns])
    pivot_taxa['Média Período'] = pivot_taxa.mean(axis=1).round(2)
    pivot_taxa = pivot_taxa.sort_values('Média Período', ascending=False).reset_index()

    if visualizacao == "📊 Linhas (taxa %)":
        fig = px.line(
            df_evolutivo, x='mes_label', y='taxa_inadimplencia',
            color='Condomínio', markers=True,
            title='📈 Taxa de Inadimplência (%) por Condomínio ao longo do tempo',
            labels={'taxa_inadimplencia': 'Taxa (%)', 'mes_label': 'Mês'},
        )
        fig.update_layout(
            height=520, xaxis_tickangle=-45, hovermode='x unified',
            legend=dict(orientation='v', yanchor='top', y=1, xanchor='left', x=1.02),
        )
        st.plotly_chart(fig, use_container_width=True, config={'displayModeBar': False})

    elif visualizacao == "🔥 Heatmap (taxa %)":
        df_hm = pivot_taxa.set_index('Condomínio').drop(columns=['Média Período'], errors='ignore')
        fig = px.imshow(
            df_hm, labels=dict(x='Mês', y='Condomínio', color='Taxa %'),
            color_continuous_scale='Reds', aspect='auto', text_auto='.1f',
            title='🔥 Heatmap de Inadimplência (%)',
        )
        fig.update_layout(height=max(400, len(df_hm) * 25), xaxis_tickangle=-45)
        st.plotly_chart(fig, use_container_width=True, config={'displayModeBar': False})

    else:
        st.markdown("**Tabela Pivô — Taxa de Inadimplência (%) por mês**")
        st.dataframe(
            pivot_taxa, use_container_width=True,
            height=min(600, 40 + 35 * len(pivot_taxa)),
            column_config={
                col: st.column_config.NumberColumn(col, format='%.2f%%', width='small')
                for col in pivot_taxa.columns if col != 'Condomínio'
            },
        )

    with st.expander("💰 Ver valores em atraso (R$) por condomínio/mês"):
        pivot_valor = df_evolutivo.pivot_table(
            index='Condomínio', columns='mes_label', values='valor_em_atraso',
            aggfunc='sum', fill_value=0,
        ).reindex(columns=[c for c in ordem_meses if c in df_evolutivo['mes_label'].unique()])
        pivot_valor['Total Período'] = pivot_valor.sum(axis=1).round(2)
        pivot_valor = pivot_valor.sort_values('Total Período', ascending=False).reset_index()
        st.dataframe(
            pivot_valor, use_container_width=True,
            height=min(600, 40 + 35 * len(pivot_valor)),
            column_config={
                col: st.column_config.NumberColumn(col, format='R$ %.2f', width='small')
                for col in pivot_valor.columns if col != 'Condomínio'
            },
        )

    st.markdown("---")
    st.markdown("### 🗺️ Evolução por Zona / Região")

    if df_regiao.empty or 'Região' not in df_regiao.columns:
        st.info("ℹ️ Coluna 'Região' não encontrada na base de condomínios.")
    else:
        pivot_regiao = df_regiao.pivot_table(
            index='Região', columns='mes_label', values='taxa_inadimplencia',
            aggfunc='mean', fill_value=0,
        ).reindex(columns=[c for c in ordem_meses if c in df_regiao['mes_label'].unique()])
        pivot_regiao['Média Período'] = pivot_regiao.mean(axis=1).round(2)
        pivot_regiao = pivot_regiao.sort_values('Média Período', ascending=False).reset_index()

        df_regiao_consolidado = df_regiao.groupby('Região', as_index=False).agg(
            clientes_ativos=('clientes_ativos', 'last'),
            media_taxa_inadimplencia=('taxa_inadimplencia', 'mean'),
            max_taxa_inadimplencia=('taxa_inadimplencia', 'max'),
            valor_total_acumulado=('valor_em_atraso', 'sum'),
            num_condominios=('num_condominios', 'max'),
        ).round({
            'media_taxa_inadimplencia': 2,
            'max_taxa_inadimplencia': 2,
            'valor_total_acumulado': 2,
        }).sort_values('media_taxa_inadimplencia', ascending=False).reset_index(drop=True)

        vis_reg = st.radio(
            "Visualização por região:",
            options=["📊 Linhas (taxa %)", "📊 Barras (média do período)", "📋 Tabela Pivô"],
            horizontal=True, key="inad_visualizacao_regiao",
        )

        if vis_reg == "📊 Linhas (taxa %)":
            fig = px.line(
                df_regiao, x='mes_label', y='taxa_inadimplencia',
                color='Região', markers=True,
                title='📈 Taxa de Inadimplência (%) por Região',
                labels={'taxa_inadimplencia': 'Taxa (%)', 'mes_label': 'Mês'},
            )
            fig.update_layout(height=480, xaxis_tickangle=-45, hovermode='x unified')
            st.plotly_chart(fig, use_container_width=True, config={'displayModeBar': False})
        elif vis_reg == "📊 Barras (média do período)":
            df_plot = pivot_regiao.sort_values('Média Período', ascending=True)
            fig = px.bar(
                df_plot, x='Média Período', y='Região', orientation='h',
                color='Média Período', color_continuous_scale='Reds',
                title='📊 Média de Inadimplência (%) por Região no período',
                text='Média Período',
            )
            fig.update_traces(texttemplate='%{text:.2f}%', textposition='outside')
            fig.update_layout(height=420, coloraxis_showscale=False)
            st.plotly_chart(fig, use_container_width=True, config={'displayModeBar': False})
        else:
            st.markdown("**Tabela Pivô — Taxa de Inadimplência (%) por região**")
            st.dataframe(
                pivot_regiao, use_container_width=True,
                height=min(500, 40 + 35 * len(pivot_regiao)),
                column_config={
                    col: st.column_config.NumberColumn(col, format='%.2f%%', width='small')
                    for col in pivot_regiao.columns if col != 'Região'
                },
            )

        st.markdown("#### 🏆 Ranking de Regiões (média do período)")
        st.dataframe(
            df_regiao_consolidado, use_container_width=True,
            column_config={
                'Região': st.column_config.TextColumn('Região'),
                'clientes_ativos': st.column_config.NumberColumn('Clientes Ativos', format='%d'),
                'media_taxa_inadimplencia': st.column_config.ProgressColumn(
                    'Média Inadimplência', format='%.2f%%', min_value=0, max_value=100
                ),
                'max_taxa_inadimplencia': st.column_config.NumberColumn('Pico', format='%.2f%%'),
                'valor_total_acumulado': st.column_config.NumberColumn('Valor Acumulado', format='R$ %.2f'),
                'num_condominios': st.column_config.NumberColumn('Condomínios', format='%d'),
            },
        )

    st.markdown("---")
    st.markdown("### 🏆 Ranking de Condomínios no Período")
    st.dataframe(
        df_consolidado, use_container_width=True,
        column_config={
            'CONDOMANIO': st.column_config.NumberColumn('ID', format='%d'),
            'Condomínio': st.column_config.TextColumn('Condomínio'),
            'Região': st.column_config.TextColumn('Região'),
            'clientes_ativos': st.column_config.NumberColumn('Clientes Ativos', format='%d'),
            'media_clientes_inadimplentes': st.column_config.NumberColumn('Média Inadimplentes', format='%.1f'),
            'media_taxa_inadimplencia': st.column_config.ProgressColumn(
                'Média Taxa', format='%.2f%%', min_value=0, max_value=100
            ),
            'max_taxa_inadimplencia': st.column_config.NumberColumn('Pico', format='%.2f%%'),
            'valor_total_acumulado': st.column_config.NumberColumn('Valor Acumulado', format='R$ %.2f'),
            'meses_analisados': st.column_config.NumberColumn('Meses', format='%d'),
        },
    )

    st.markdown("---")
    st.markdown("### 📎 Exportar")
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df_consolidado.to_excel(writer, sheet_name='Consolidado_Condominio', index=False)
        pivot_taxa.to_excel(writer, sheet_name='Taxa_Por_Mes_Condominio', index=False)
        if not df_regiao.empty and 'Região' in df_regiao.columns:
            pivot_regiao.to_excel(writer, sheet_name='Taxa_Por_Mes_Regiao', index=False)
            df_regiao_consolidado.to_excel(writer, sheet_name='Consolidado_Regiao', index=False)
        df_evolutivo.to_excel(writer, sheet_name='Base_Evolutiva', index=False)
    output.seek(0)

    st.download_button(
        "📥 Exportar Análise de Inadimplência (Excel)",
        output,
        f"inadimplencia_condominios_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True,
    )
