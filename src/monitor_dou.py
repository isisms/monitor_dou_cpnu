from __future__ import annotations

from pathlib import Path
from datetime import datetime
import pandas as pd

from coletor_dou_inlabs import coletar_materias_inlabs
from coletor_dou_portal import coletar_materias_dou, TERMOS_BUSCA
from alerta_telegram import enviar_mensagem_telegram


BASE_DIR = Path(__file__).resolve().parent.parent
CAMINHO_HISTORICO = BASE_DIR / "storage" / "historico_monitoramento_dou.csv"
CAMINHO_NOVIDADES = BASE_DIR / "storage" / "novidades_dou.csv"


def carregar_historico() -> pd.DataFrame:
    if CAMINHO_HISTORICO.exists():
        return pd.read_csv(CAMINHO_HISTORICO)
    return pd.DataFrame()


def preparar_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df.copy()
    df = df.copy()
    agora = datetime.now()
    df["data_coleta"] = agora.strftime("%d/%m/%Y")
    df["hora_coleta"] = agora.strftime("%H:%M:%S")
    df["alerta_enviado"] = "NAO"
    return df


def _chaves_registros(df: pd.DataFrame) -> pd.Series:
    ids = df.get("id_inlabs", pd.Series(index=df.index, dtype="object"))
    links = df.get("link", pd.Series(index=df.index, dtype="object"))
    ids = ids.fillna("").astype(str).str.strip()
    # CSVs antigos podem ter inferido IDs numéricos como floats (ex.: 52476420.0).
    ids = ids.str.replace(r"\.0$", "", regex=True)
    links = links.fillna("").astype(str).str.strip()
    return ids.where(ids.ne(""), "link:" + links).astype(str)


def identificar_novidades(df_novo: pd.DataFrame, df_historico: pd.DataFrame) -> pd.DataFrame:
    if df_novo.empty:
        return df_novo.copy()
    if df_historico.empty:
        return df_novo.copy()
    chaves_historico = set(_chaves_registros(df_historico))
    return df_novo[~_chaves_registros(df_novo).isin(chaves_historico)].copy()


def salvar_historico(df_historico: pd.DataFrame, df_novidades: pd.DataFrame) -> pd.DataFrame:
    if df_historico.empty:
        df_final = df_novidades.copy()
    else:
        df_final = pd.concat([df_historico, df_novidades], ignore_index=True, sort=False)
    if not df_final.empty:
        df_final = df_final.assign(_chave_dedup=_chaves_registros(df_final))
        df_final = df_final.drop_duplicates(subset=["_chave_dedup"]).drop(columns=["_chave_dedup"])
        df_final = df_final.reset_index(drop=True)
    CAMINHO_HISTORICO.parent.mkdir(parents=True, exist_ok=True)
    df_final.to_csv(CAMINHO_HISTORICO, index=False, encoding="utf-8-sig")
    return df_final


def salvar_novidades(df_novidades: pd.DataFrame) -> None:
    CAMINHO_NOVIDADES.parent.mkdir(parents=True, exist_ok=True)
    df_novidades.to_csv(CAMINHO_NOVIDADES, index=False, encoding="utf-8-sig")


def montar_resumo_telegram(df_novidades: pd.DataFrame) -> str:
    if df_novidades.empty:
        return "Monitor DOU: nenhuma novidade encontrada."
    total = len(df_novidades)
    altas = (df_novidades["prioridade"] == "ALTA").sum() if "prioridade" in df_novidades.columns else 0
    medias = (df_novidades["prioridade"] == "MEDIA").sum() if "prioridade" in df_novidades.columns else 0
    baixas = (df_novidades["prioridade"] == "BAIXA").sum() if "prioridade" in df_novidades.columns else 0
    linhas = [
        "Monitor DOU", f"Novidades enviadas no alerta: {total}",
        f"Alta prioridade: {altas}", f"Média prioridade: {medias}",
        f"Baixa prioridade: {baixas}", "",
    ]
    mapa_prioridade = {"ALTA": 1, "MEDIA": 2, "BAIXA": 3}
    df_tmp = df_novidades.copy()
    df_tmp["ordem_prioridade"] = df_tmp["prioridade"].map(mapa_prioridade).fillna(99)
    top = df_tmp.sort_values(
        by=["ordem_prioridade", "data_publicacao", "titulo"],
        ascending=[True, False, True],
    ).head(5)
    for i, (_, row) in enumerate(top.iterrows(), start=1):
        linhas.append(f"{i}. [{row.get('prioridade', '')}] [{row.get('categoria', '')}] [{row.get('tipo_ato', '')}] {row.get('data_publicacao', '')}")
        linhas.append(str(row.get("titulo", ""))[:180])
        link = str(row.get("link", "") or "")
        linhas.append(link if link and link.lower() != "nan" else "Link da edição não disponível")
        linhas.append("")
    return "\n".join(linhas).strip()


def marcar_alerta_enviado(df_novidades: pd.DataFrame) -> pd.DataFrame:
    if df_novidades.empty:
        return df_novidades.copy()
    df_novidades = df_novidades.copy()
    df_novidades["alerta_enviado"] = "SIM"
    return df_novidades


if __name__ == "__main__":
    print("Iniciando monitoramento do DOU...")
    try:
        df_coleta = coletar_materias_dou(TERMOS_BUSCA)
        fonte = "Busca do portal (fonte principal)"
    except Exception as erro_portal:
        print(f"Busca do portal indisponível: {erro_portal}")
        print("Usando INLabs como contingência...")
        try:
            df_coleta = coletar_materias_inlabs()
            fonte = "INLabs — contingência"
        except Exception as erro_inlabs:
            raise RuntimeError(
                f"Falha na busca do portal ({erro_portal}) e no INLabs ({erro_inlabs})."
            ) from erro_inlabs

    print(f"Fonte da coleta: {fonte}")
    df_historico = carregar_historico()
    if not df_coleta.empty:
        df_coleta = df_coleta[df_coleta["categoria"] != "OUTRO"].copy()
        df_coleta = preparar_dataframe(df_coleta)
    df_novidades = identificar_novidades(df_coleta, df_historico)
    print(f"Total relevante coletado nesta rodada: {len(df_coleta)}")
    print(f"Novidades encontradas: {len(df_novidades)}")

    if not df_novidades.empty:
        df_alerta = df_novidades[df_novidades["prioridade"].isin(["ALTA", "MEDIA"])].copy()
        print(f"Novidades que entram no alerta: {len(df_alerta)}")
        if not df_alerta.empty:
            enviar_mensagem_telegram(montar_resumo_telegram(df_alerta))
            print("Mensagem enviada no Telegram.")
        df_novidades = marcar_alerta_enviado(df_novidades)

    salvar_novidades(df_novidades)
    df_final = salvar_historico(df_historico, df_novidades)
    print(f"Histórico total após atualização: {len(df_final)}")
    print(f"Arquivo de histórico: {CAMINHO_HISTORICO}")
    print(f"Arquivo de novidades: {CAMINHO_NOVIDADES}")





