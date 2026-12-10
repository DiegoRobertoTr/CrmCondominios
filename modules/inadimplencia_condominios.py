"""
Módulo: Inadimplência Condomínios
==================================
Análise dedicada de inadimplência (atrasos financeiros) por condomínio e por zona/região.

Funcionalidades:
- Filtro de período (presets + personalizado)
- Seleção de condomínios (todos pré-selecionados, ou subconjunto)
- Evolução mensal da inadimplência por condomínio
- Evolução por zona/região no mesmo período
- KPIs, tabela pivô, heatmap e exportação Excel

Reaproveita toda a infraestrutura de dados do módulo relatorios_condominios:
- condominios_dados_clientes
- condominios_dados_condominios
- condominios_dados_parcelas (DataFrame já carregado do GridFS/Parquet)
"""
import streamlit as st
import pandas as pd
import numpy as np
import plotly.express as px
import plotly.graph_objects as go
from datetime import datetime, timedelta
import io
import calendar
import warnings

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

STATUS_PAGO_SET = {
    'pago', 'paga', 'pagos', 'pagas',
    'recebida', 'recebido', 'recebidas', 'recebidos',
    'quitado', 'quitada', 'quitados', 'quitadas',
    'liquidado', 'liquidada', 'liquidados', 'liquidadas',
    'baixado', 'baixada'
}
STATUS_IGNORAR_SET = {
    'cancelado', 'cancelada', 'cancelados', 'canceladas',
    'isento', 'isenta', 'isentos', 'isentas',
    'estornado', 'estornada', 'estornados', 'estornadas'
}


# ==================== HELPERS ====================

def _normalizar_status(serie: pd.Series) -> pd.Series:
    s = serie.fillna('').astype(str).str.lower().str.strip()
    s = s.str.normalize('NFKD').str.encode('ascii', errors='ignore').str.decode('utf-8')
    return s


def _identificar_coluna_data(df: pd.DataFrame):
    """Localiza a coluna de data de cadastro do cliente."""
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
    """Verifica se os dados base estão carregados."""
    return (
        st.session_state.get('condominios_dados_clientes') is not None
        and st.session_state.get('condominios_dados_condominios') is not None
        and st.session_state.get('condominios_dados_parcelas') is not None
    )


# ==================== CÁLCULO PRINCIPAL ====================

@st.cache_data(ttl=300, show_spinner=False)
def _calcular_inadimplencia_evolutiva(
    _clientes_hash,
    _condominios_hash,
    _parcelas_hash,
    data_inicio_iso: str,
    data_fim_iso: str,
    condominios_ids: tuple,
    dias_atraso_minimo: int,
):
    """
    Calcula, mês a mês, a inadimplência agregada por condomínio.

    Conceitos:
    - Para cada mês de referência no período, considera-se "inadimplente"
      toda parcela A RECEBER cuja data de vencimento seja <= (fim do mês - dias_atraso_minimo).
    - Percentual de inadimplência do condomínio no mês =
      (clientes com >=1 parcela vencida) / (clientes ativos do condomínio) * 100
    - Valor em atraso = soma dos valores das parcelas vencidas.
    """
    df_clientes = st.session_state.get('condominios_dados_clientes')
    df_condominios = st.session_state.get('condominios_dados_condominios')
    df_parcelas = st.session_state.get('condominios_dados_parcelas')

    if df_clientes is None or df_parcelas is None or df_condominios is None:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    data_inicio = datetime.fromisoformat(data_inicio_iso)
    data_fim = datetime.fromisoformat(data_fim_iso)

    # ---- 1. Normalizar bases ----
    cli = df_clientes.copy()
    cond = df_condominios.copy()
    parc = df_parcelas.copy()

    if 'CONDOMANIO' not in cli.columns:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    cli['CONDOMANIO'] = pd.to_numeric(cli['CONDOMANIO'], errors='coerce').fillna(0).astype(int)
    cli['ID'] = pd.to_numeric(cli['ID'], errors='coerce').fillna(0).astype(int)
    cond['ID'] = pd.to_numeric(cond['ID'], errors='coerce').fillna(0).astype(int)

    # Apenas condomínios selecionados
    if condominios_ids:
        cond = cond[cond['ID'].isin(list(condominios_ids))]
        cli = cli[cli['CONDOMANIO'].isin(list(condominios_ids))]

    if cond.empty or cli.empty:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    # Normalizar status dos clientes
    status_cli = _normalizar_status(cli.get('STATUS ACESSO', pd.Series()))
    cli['_is_ativo'] = status_cli.str.contains(
        'ativo|ativado|em uso|normal|ok', na=False
    ) & ~status_cli.str.contains('cancel|desativ|inativo|bloq|suspens', na=False)

    # Normalizar parcelas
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

    # Mapa condomínio -> clientes
    mapa_cli_cond = cli[['ID', 'CONDOMANIO', '_is_ativo']].drop_duplicates('ID')
    total_ativos_por_cond = (
        mapa_cli_cond[mapa_cli_cond['_is_ativo']]
        .groupby('CONDOMANIO').size().rename('clientes_ativos')
    )

    # Mapa condomínio -> nome / região
    mapa_cond_nome = dict(zip(cond['ID'], cond['Condomínio'])) if 'Condomínio' in cond.columns else {}
    mapa_cond_regiao = dict(zip(cond['ID'], cond['Região'])) if 'Região' in cond.columns else {}

    # ---- 2. Iterar mês a mês no período ----
    parcelas_areceber = parc[parc['_is_a_receber']].copy()
    parcelas_areceber = parcelas_areceber.merge(
        mapa_cli_cond[['ID', 'CONDOMANIO']], on='ID', how='inner'
    )

    resultados = []
    cursor = data_inicio.replace(day=1)
    while cursor <= data_fim:
        ultimo_dia = calendar.monthrange(cursor.year, cursor.month)[1]
        fim_mes = datetime(cursor.year, cursor.month, ultimo_dia)
        # Data limite: parcela é considerada inadimplente se vencida há >= dias_atraso_minimo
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

        # Garantir todos os condomínios no mês
        todos = pd.DataFrame({'CONDOMANIO': cond['ID'].tolist()})
        agg = todos.merge(agg, on='CONDOMANIO', how='left').fillna({
            'clientes_inadimplentes': 0,
            'parcelas_vencidas': 0,
            'valor_em_atraso': 0.0,
        })

        agg['clientes_ativos'] = agg['CONDOMANIO'].map(total_ativos_por_cond).fillna(0).astype(int)
        agg['taxa_inadimplencia'] = np.where(
            agg['clientes_ativos'] > 0,
            agg['clientes_inadimplentes'] / agg['clientes_ativos'] * 100,
            0.0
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

    # ---- 3. Consolidado por condomínio (média do período) ----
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

    # ---- 4. Consolidado por região ----
    df_regiao = df_evolutivo.groupby(['periodo', 'mes_label', 'Região'], as_index=False).agg(
        clientes_ativos=('clientes_ativos', 'sum'),
        clientes_inadimplentes=('clientes_inadimplentes', 'sum'),
        valor_em_atraso=('valor_em_atraso', 'sum'),
        num_condominios=('CONDOMANIO', 'nunique'),
    )
    df_regiao['taxa_inadimplencia'] = np.where(
        df_regiao['clientes_ativos'] > 0,
        df_regiao['clientes_inadimplentes'] / df_regiao['clientes_ativos'] * 100,
        0.0
    ).round(2)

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

    if not _dataframe_disponivel():
        st.warning(
            "⚠️ **Base de dados não carregada.**\n\n"
            "Acesse primeiro o módulo **Relatórios Condomínios** e importe a planilha "
            "(abas de Clientes, Condomínios e Parcelas). Este módulo reutiliza esses dados."
        )
        return

    df_clientes = st.session_state['condominios_dados_clientes']
    df_condominios = st.session_state['condominios_dados_condominios']

    if df_condominios is None or df_condominios.empty or 'ID' not in df_condominios.columns:
        st.error("❌ Base de condomínios inválida ou vazia.")
        return

    # ---------- FILTROS DE PERÍODO ----------
    st.markdown("### 🎛️ Filtros")

    col_p1, col_p2 = st.columns([2, 2])
    with col_p1:
        periodo_preset = st.selectbox(
            "📅 Período de análise:",
            options=[
                "Último trimestre",
                "Último semestre",
                "Último ano",
                "Últimos 2 anos",
                "Ano atual",
                "Personalizado",
            ],
            index=1,
            key="inad_periodo_preset",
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
            d_ini = st.date_input(
                "Data inicial:",
                value=(hoje - timedelta(days=180)).date(),
                key="inad_data_ini",
            )
        with col_d2:
            d_fim = st.date_input("Data final:", value=hoje.date(), key="inad_data_fim")
        data_inicio = datetime.combine(d_ini, datetime.min.time())
        data_fim = datetime.combine(d_fim, datetime.max.time())
    else:
        data_fim = hoje
        mapa_dias = {
            "Último trimestre": 90,
            "Último semestre": 180,
            "Último ano": 365,
            "Últimos 2 anos": 730,
        }
        if periodo_preset == "Ano atual":
            data_inicio = datetime(hoje.year, 1, 1)
        else:
            data_inicio = data_fim - timedelta(days=mapa_dias[periodo_preset])

    st.info(
        f"📅 Período: **{data_inicio.strftime('%d/%m/%Y')}** até "
        f"**{data_fim.strftime('%d/%m/%Y')}** · "
        f"⏱️ Atraso mínimo: **{dias_atraso_minimo} dias**"
    )

    # ---------- SELEÇÃO DE CONDOMÍNIOS ----------
    st.markdown("### 🏢 Condomínios")

    cond_sorted = df_condominios.sort_values('Condomínio')
    mapa_nome_id = dict(zip(cond_sorted['Condomínio'].astype(str), cond_sorted['ID'].astype(int)))
    todos_nomes = list(mapa_nome_id.keys())

    col_s1, col_s2, col_s3 = st.columns([3, 1, 1])
    with col_s1:
        nomes_selecionados = st.multiselect(
            "Selecione os condomínios (todos vêm pré-selecionados):",
            options=todos_nomes,
            default=todos_nomes,
            key="inad_condominios_selecionados",
            help="Remova itens para focar em condomínios específicos."
        )
    with col_s2:
        st.markdown("<br>", unsafe_allow_html=True)
        if st.button("✅ Todos", key="inad_btn_todos", use_container_width=True):
            st.session_state["inad_condominios_selecionados"] = todos_nomes
            st.rerun()
    with col_s3:
        st.markdown("<br>", unsafe_allow_html=True)
        if st.button("🗑️ Limpar", key="inad_btn_limpar", use_container_width=True):
            st.session_state["inad_condominios_selecionados"] = []
            st.rerun()

    if not nomes_selecionados:
        st.warning("⚠️ Selecione ao menos um condomínio.")
        return

    ids_selecionados = tuple(sorted({mapa_nome_id[n] for n in nomes_selecionados}))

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

    # ---------- KPIs GERAIS ----------
    st.markdown("---")
    st.markdown("### 📌 Visão Geral do Período")

    ultimo_mes = df_evolutivo[df_evolutivo['periodo'] == df_evolutivo['periodo'].max()]
    total_inad_ultimo = int(ultimo_mes['clientes_inadimplentes'].sum())
    total_ativos_ultimo = int(ultimo_mes['clientes_ativos'].sum())
    taxa_ultimo = (total_inad_ultimo / total_ativos_ultimo * 100) if total_ativos_ultimo > 0 else 0.0
    valor_total = df_evolutivo['valor_em_atraso'].sum()

    # Variação vs primeiro mês do período
    primeiro_mes = df_evolutivo[df_evolutivo['periodo'] == df_evolutivo['periodo'].min()]
    tax_ini = primeiro_mes['taxa_inadimplencia'].mean() if not primeiro_mes.empty else 0
    tax_fim = ultimo_mes['taxa_inadimplencia'].mean() if not ultimo_mes.empty else 0
    delta_taxa = tax_fim - tax_ini

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("🏢 Condomínios analisados", len(df_consolidado))
    c2.metric(
        "📉 Taxa média inadimplência (últ. mês)",
        f"{taxa_ultimo:.1f}%",
        delta=f"{delta_taxa:+.1f} p.p. vs início",
    )
    c3.metric("👥 Clientes inadimplentes (últ. mês)", _formatar_numero_br(total_inad_ultimo))
    c4.metric("💰 Valor acumulado em atraso", _formatar_moeda_br(valor_total))

    # ---------- EVOLUÇÃO POR CONDOMÍNIO ----------
    st.markdown("---")
    st.markdown("### 📈 Evolução da Inadimplência por Condomínio")

    visualizacao = st.radio(
        "Visualização:",
        options=["📊 Linhas (taxa %)", "🔥 Heatmap (taxa %)", "📋 Tabela Pivô"],
        horizontal=True,
        key="inad_visualizacao_cond",
    )

    # Pivô de taxa
    pivot_taxa = df_evolutivo.pivot_table(
        index='Condomínio',
        columns='mes_label',
        values='taxa_inadimplencia',
        aggfunc='mean',
        fill_value=0,
    )
    # Ordenar colunas cronologicamente
    ordem_meses = (
        df_evolutivo[['periodo', 'mes_label']]
        .drop_duplicates()
        .sort_values('periodo')['mes_label']
        .tolist()
    )
    pivot_taxa = pivot_taxa.reindex(columns=[c for c in ordem_meses if c in pivot_taxa.columns])
    pivot_taxa['Média Período'] = pivot_taxa.mean(axis=1).round(2)
    pivot_taxa = pivot_taxa.sort_values('Média Período', ascending=False).reset_index()

    if visualizacao == "📊 Linhas (taxa %)":
        df_plot = df_evolutivo.copy()
        fig = px.line(
            df_plot,
            x='mes_label',
            y='taxa_inadimplencia',
            color='Condomínio',
            markers=True,
            title='📈 Taxa de Inadimplência (%) por Condomínio ao longo do tempo',
            labels={'taxa_inadimplencia': 'Taxa (%)', 'mes_label': 'Mês'},
        )
        fig.update_layout(
            height=520,
            xaxis_tickangle=-45,
            hovermode='x unified',
            legend=dict(orientation='v', yanchor='top', y=1, xanchor='left', x=1.02),
        )
        st.plotly_chart(fig, use_container_width=True, config={'displayModeBar': False})

    elif visualizacao == "🔥 Heatmap (taxa %)":
        df_hm = pivot_taxa.set_index('Condomínio').drop(columns=['Média Período'], errors='ignore')
        fig = px.imshow(
            df_hm,
            labels=dict(x='Mês', y='Condomínio', color='Taxa %'),
            color_continuous_scale='Reds',
            aspect='auto',
            text_auto='.1f',
            title='🔥 Heatmap de Inadimplência (%)',
        )
        fig.update_layout(
            height=max(400, len(df_hm) * 25),
            xaxis_tickangle=-45,
        )
        st.plotly_chart(fig, use_container_width=True, config={'displayModeBar': False})

    else:
        st.markdown("**Tabela Pivô — Taxa de Inadimplência (%) por mês**")
        st.dataframe(
            pivot_taxa,
            use_container_width=True,
            height=min(600, 40 + 35 * len(pivot_taxa)),
            column_config={
                col: st.column_config.NumberColumn(col, format='%.2f%%', width='small')
                for col in pivot_taxa.columns if col != 'Condomínio'
            },
        )

    # ---------- VALORES EM ATRASO ----------
    with st.expander("💰 Ver valores em atraso (R$) por condomínio/mês"):
        pivot_valor = df_evolutivo.pivot_table(
            index='Condomínio',
            columns='mes_label',
            values='valor_em_atraso',
            aggfunc='sum',
            fill_value=0,
        ).reindex(columns=[c for c in ordem_meses if c in df_evolutivo['mes_label'].unique()])
        pivot_valor['Total Período'] = pivot_valor.sum(axis=1).round(2)
        pivot_valor = pivot_valor.sort_values('Total Período', ascending=False).reset_index()
        st.dataframe(
            pivot_valor,
            use_container_width=True,
            height=min(600, 40 + 35 * len(pivot_valor)),
            column_config={
                col: st.column_config.NumberColumn(col, format='R$ %.2f', width='small')
                for col in pivot_valor.columns if col != 'Condomínio'
            },
        )

    # ---------- EVOLUÇÃO POR ZONA / REGIÃO ----------
    st.markdown("---")
    st.markdown("### 🗺️ Evolução por Zona / Região")

    if df_regiao.empty or 'Região' not in df_regiao.columns:
        st.info("ℹ️ Coluna 'Região' não encontrada na base de condomínios.")
    else:
        # Pivô taxa por região
        pivot_regiao = df_regiao.pivot_table(
            index='Região',
            columns='mes_label',
            values='taxa_inadimplencia',
            aggfunc='mean',
            fill_value=0,
        ).reindex(columns=[c for c in ordem_meses if c in df_regiao['mes_label'].unique()])
        pivot_regiao['Média Período'] = pivot_regiao.mean(axis=1).round(2)
        pivot_regiao = pivot_regiao.sort_values('Média Período', ascending=False).reset_index()

        vis_reg = st.radio(
            "Visualização por região:",
            options=["📊 Linhas (taxa %)", "📊 Barras (média do período)", "📋 Tabela Pivô"],
            horizontal=True,
            key="inad_visualizacao_regiao",
        )

        if vis_reg == "📊 Linhas (taxa %)":
            fig = px.line(
                df_regiao,
                x='mes_label',
                y='taxa_inadimplencia',
                color='Região',
                markers=True,
                title='📈 Taxa de Inadimplência (%) por Região',
                labels={'taxa_inadimplencia': 'Taxa (%)', 'mes_label': 'Mês'},
            )
            fig.update_layout(height=480, xaxis_tickangle=-45, hovermode='x unified')
            st.plotly_chart(fig, use_container_width=True, config={'displayModeBar': False})

        elif vis_reg == "📊 Barras (média do período)":
            df_plot = pivot_regiao.sort_values('Média Período', ascending=True)
            fig = px.bar(
                df_plot,
                x='Média Período',
                y='Região',
                orientation='h',
                color='Média Período',
                color_continuous_scale='Reds',
                title='📊 Média de Inadimplência (%) por Região no período',
                text='Média Período',
            )
            fig.update_traces(texttemplate='%{text:.2f}%', textposition='outside')
            fig.update_layout(height=420, coloraxis_showscale=False)
            st.plotly_chart(fig, use_container_width=True, config={'displayModeBar': False})

        else:
            st.markdown("**Tabela Pivô — Taxa de Inadimplência (%) por região**")
            st.dataframe(
                pivot_regiao,
                use_container_width=True,
                height=min(500, 40 + 35 * len(pivot_regiao)),
                column_config={
                    col: st.column_config.NumberColumn(col, format='%.2f%%', width='small')
                    for col in pivot_regiao.columns if col != 'Região'
                },
            )

        # Consolidado por região (cards)
        st.markdown("#### 🏆 Ranking de Regiões (média do período)")
        st.dataframe(
            df_regiao_consolidado,
            use_container_width=True,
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

    # ---------- RANKING CONSOLIDADO DE CONDOMÍNIOS ----------
    st.markdown("---")
    st.markdown("### 🏆 Ranking de Condomínios no Período")
    st.dataframe(
        df_consolidado,
        use_container_width=True,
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

    # ---------- EXPORTAÇÃO ----------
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
