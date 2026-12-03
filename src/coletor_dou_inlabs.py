from __future__ import annotations

from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import parse_qs, urljoin, urlparse
import hashlib
import re
import zipfile

import pandas as pd
import requests
from bs4 import BeautifulSoup
from lxml import etree

from config import INLABS_EMAIL, INLABS_SENHA
from coletor_dou_portal import (
    classificar_relevancia,
    identificar_prioridade,
    identificar_tipo_ato,
    limpar_texto,
)

URL_BASE = "https://inlabs.in.gov.br/"
SECOES = ("DO1", "DO2", "DO3", "DO1E", "DO2E", "DO3E")
TIMEOUT = (15, 90)


def _tag(element, nome: str):
    nome = nome.casefold()
    for child in element.iter():
        if child is not element and etree.QName(child).localname.casefold() == nome:
            return child
    return None


def _texto(element, nome: str) -> str:
    child = _tag(element, nome)
    return ("" if child is None else "".join(child.itertext())).strip()


def _data_dou(valor: str) -> str:
    for formato in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(valor.strip(), formato).strftime("%d/%m/%Y")
        except (ValueError, AttributeError):
            pass
    return valor.strip()


def _extrair_artigo(article, secao: str) -> dict | None:
    attrs = {str(k).casefold(): str(v or "").strip() for k, v in article.attrib.items()}
    identificador = attrs.get("id", "").strip()
    art_type = attrs.get("arttype", "").strip()
    titulo = _texto(article, "Identifica") or attrs.get("name", "").strip()
    if not titulo:
        titulo = f"{art_type} {identificador}".strip()

    html_texto = _texto(article, "Texto") or _texto(article, "Ementa")
    texto = BeautifulSoup(html_texto, "html.parser").get_text(" ", strip=True)
    texto = limpar_texto(texto)
    if not titulo and not texto:
        return None

    categoria = classificar_relevancia(titulo, texto)
    if categoria == "OUTRO":
        return None

    data_pub = _data_dou(attrs.get("pubdate", ""))
    link = attrs.get("pdfpage", "").strip()
    if link and link.startswith("//"):
        link = "https:" + link
    elif link and link.startswith("/"):
        link = "https://pesquisa.in.gov.br" + link

    chave = identificador or hashlib.sha256(
        f"{data_pub}|{secao}|{titulo}|{texto[:500]}".encode("utf-8")
    ).hexdigest()
    return {
        "id_inlabs": chave,
        "termo_busca": "INLABS — edição completa",
        "categoria": categoria,
        "prioridade": identificar_prioridade(titulo, texto, categoria),
        "tipo_ato": identificar_tipo_ato(titulo, texto),
        "publicado_hoje": "NAO",
        "titulo": titulo,
        "data_publicacao": data_pub,
        "edicao": attrs.get("editionnumber", ""),
        "secao": attrs.get("pubname", secao),
        "pagina": attrs.get("numberpage", ""),
        "orgao": attrs.get("artcategory", ""),
        "link": link,
        "trecho_texto": texto[:3000],
    }


def _parse_zip(conteudo: bytes, secao: str) -> list[dict]:
    registros: list[dict] = []
    with zipfile.ZipFile(BytesIO(conteudo)) as arquivo_zip:
        xmls = [n for n in arquivo_zip.namelist() if n.lower().endswith(".xml")]
        for nome in xmls:
            try:
                conteudo_xml = arquivo_zip.read(nome)
                context = etree.iterparse(
                    BytesIO(conteudo_xml), events=("end",), recover=True, huge_tree=True
                )
                for _, element in context:
                    if etree.QName(element).localname.casefold() == "article":
                        registro = _extrair_artigo(element, secao)
                        if registro:
                            registros.append(registro)
                        element.clear()
                        while element.getprevious() is not None:
                            del element.getparent()[0]
            except (etree.XMLSyntaxError, KeyError, ValueError) as exc:
                print(f"XML ignorado ({nome}): {exc}")
    return registros


def coletar_materias_inlabs() -> pd.DataFrame:
    if not INLABS_EMAIL or not INLABS_SENHA:
        raise RuntimeError("Configure os Secrets INLABS_EMAIL e INLABS_SENHA.")

    agora_brasilia = datetime.now(ZoneInfo("America/Sao_Paulo"))
    data_inicial = agora_brasilia.date() if agora_brasilia.hour >= 10 else agora_brasilia.date() - timedelta(days=1)
    session = requests.Session()
    headers_login = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "User-Agent": "MonitorDOU/1.0 (GitHub Actions)",
    }
    resposta = session.post(
        URL_BASE + "logar.php",
        data={"email": INLABS_EMAIL, "password": INLABS_SENHA},
        headers=headers_login,
        timeout=TIMEOUT,
    )
    resposta.raise_for_status()
    cookie = session.cookies.get("inlabs_session_cookie")
    if not cookie:
        raise RuntimeError("O INLabs não autenticou; confira e-mail e senha nos Secrets.")

    headers_download = {
        "Cookie": f"inlabs_session_cookie={cookie}",
        "origem": "736372697074",
        "User-Agent": headers_login["User-Agent"],
    }
    data_ref = ""
    total_downloads = 0
    registros: list[dict] = []

    # Antes das 10h de Brasília, a edição do dia ainda pode não estar no INLabs.
    # Se não houver edição na data esperada (feriado/fim de semana/manutenção),
    # procura a edição mais recente dos últimos sete dias.
    for deslocamento in range(7):
        data_tentativa = (data_inicial - timedelta(days=deslocamento)).strftime("%Y-%m-%d")
        pagina = session.get(
            f"{URL_BASE}index.php?p={data_tentativa}",
            headers=headers_download,
            timeout=TIMEOUT,
        )
        pagina.raise_for_status()
        soup = BeautifulSoup(pagina.text, "html.parser")
        zips_disponiveis: list[tuple[str, str]] = []
        for ancora in soup.find_all("a", title="Baixar Arquivo", href=True):
            href = ancora["href"].strip()
            caminho = f"index.php{href}" if href.startswith("?") else href
            url_zip = urljoin(URL_BASE, caminho)
            parametros = parse_qs(urlparse(url_zip).query)
            nome_zip = parametros.get("dl", [""])[0]
            correspondencia = re.search(r"-(DO[123]E?)\.zip$", nome_zip, re.IGNORECASE)
            if correspondencia:
                secao = correspondencia.group(1).upper()
                if secao in SECOES:
                    zips_disponiveis.append((secao, url_zip))

        if not zips_disponiveis:
            print(f"Nenhum ZIP listado em {data_tentativa}; procurando a edição anterior.")
            continue

        downloads_da_data = 0
        registros_da_data: list[dict] = []
        for secao, url_zip in zips_disponiveis:
            r = session.get(url_zip, headers=headers_download, timeout=TIMEOUT)
            r.raise_for_status()
            if not zipfile.is_zipfile(BytesIO(r.content)):
                raise RuntimeError(
                    f"O INLabs listou {secao} em {data_tentativa}, mas a resposta não era um ZIP."
                )
            downloads_da_data += 1
            registros_da_data.extend(_parse_zip(r.content, secao))
            print(f"{data_tentativa} {secao}: ZIP listado e baixado")
        if downloads_da_data:
            data_ref = data_tentativa
            total_downloads = downloads_da_data
            registros = registros_da_data
            break

    if not total_downloads:
        raise RuntimeError("Nenhum arquivo de edição foi disponibilizado no INLabs nos últimos sete dias.")
    print(f"Data da edição examinada: {data_ref}; matérias CPNU/ATDS: {len(registros)}")
    if not registros:
        return pd.DataFrame(columns=[
            "id_inlabs", "termo_busca", "categoria", "prioridade", "tipo_ato",
            "publicado_hoje", "titulo", "data_publicacao", "edicao", "secao",
            "pagina", "orgao", "link", "trecho_texto",
        ])

    df = pd.DataFrame(registros)
    return df.drop_duplicates(subset=["id_inlabs"]).reset_index(drop=True)

