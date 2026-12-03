import os
import smtplib
import json
import time
from datetime import datetime, timezone
import hashlib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from urllib.parse import urljoin
import feedparser
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import errors as genai_errors

HISTORICO_ARQUIVO = "historico.json"

# Modelos de TEXTO, em ordem de preferência. Se um falhar (fora do ar, cota, desativado),
# o script tenta o próximo. NÃO escolher modelo automaticamente pela lista do Google:
# foi isso que quebrou em 02/12/2026 (pegou um modelo que só gera áudio).
# Para trocar sem mexer no código, crie o secret GEMINI_MODEL no GitHub.
MODELOS_GEMINI = [
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
]

# 1. Feeds RSS de Notícias
# (Folha Dirigida não tem mais RSS: é lida direto da página inicial, ver coletar_folha_dirigida)
FEEDS_NOTICIAS = [
    {"nome": "Gran Cursos Online", "url": "https://blog.grancursosonline.com.br/feed/", "prioridade": False},
    {"nome": "Estratégia Concursos", "url": "https://www.estrategiaconcursos.com.br/blog/feed/", "prioridade": False},
]

# Página inicial da Folha Dirigida (fonte prioritária)
FOLHA_DIRIGIDA_URL = "https://folha.qconcursos.com/"
FOLHA_DIRIGIDA_MAX_LINKS = 40
FOLHA_DIRIGIDA_MAX_RESUMOS = 15  # quantas matérias novas abrir por rodada para pegar o resumo

# 2. Feeds RSS do YouTube (IDs conferidos em 03/12/2026)
FEEDS_YOUTUBE = [
    {"nome": "Qconcursos", "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCgaX4BKBIfLtPiHallJNdwQ", "prioridade": False},
    {"nome": "Gran Cursos Online", "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UC74icFVsxTFr2BW3Vm8n_iw", "prioridade": False},
    {"nome": "Estratégia Concursos", "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UChvwkhC3eHxJsVxW_ItDjdA", "prioridade": False},
    {"nome": "Direção Concursos", "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCaKcls8S67BP8E-XKBSKZQg", "prioridade": False}
]

# 3. Canais do Telegram (só entram mensagens das últimas 48h)
CANAIS_TELEGRAM = [
    {"nome": "folhadirigidanoticias", "prioridade": True},
    {"nome": "GranCursosNoticias", "prioridade": False},
    {"nome": "GranCursosFiscais", "prioridade": False},
    {"nome": "GranCursosGestaoeControle", "prioridade": False},
    {"nome": "GranCursosTribunais", "prioridade": False},
    {"nome": "CaminhoCertoTCESC", "prioridade": False},
    {"nome": "JornadaDoEscrevente", "prioridade": False},
    {"nome": "bancodobrasilec", "prioridade": False}
]

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def carregar_historico():
    if os.path.exists(HISTORICO_ARQUIVO):
        try:
            with open(HISTORICO_ARQUIVO, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def salvar_historico(historico):
    agora = time.time()
    historico_limpo = {k: v for k, v in historico.items() if agora - v < 4 * 86400}
    with open(HISTORICO_ARQUIVO, "w", encoding="utf-8") as f:
        json.dump(historico_limpo, f, indent=2, ensure_ascii=False)

def eh_recente(entry, max_horas=48):
    parsed_time = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed_time:
        pub_dt = datetime(*parsed_time[:6], tzinfo=timezone.utc)
        agora_dt = datetime.now(timezone.utc)
        if (agora_dt - pub_dt).total_seconds() > max_horas * 3600:
            return False
    return True

def formatar_data(entry):
    parsed_time = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed_time:
        return time.strftime("%d/%m/%Y %H:%M", parsed_time)
    return "Recente"

def coletar_folha_dirigida(historico, novos_hashes, agora):
    """A Folha Dirigida tirou o RSS. Lê as manchetes (links /n/...) da página inicial.
    Links que continuam na capa têm a data no histórico renovada, para não voltarem como novos."""
    itens = []
    resp = requests.get(FOLHA_DIRIGIDA_URL, headers=HEADERS, timeout=15)
    if resp.status_code != 200:
        print(f"Folha Dirigida: HTTP {resp.status_code}")
        return itens
    soup = BeautifulSoup(resp.text, "html.parser")
    vistos = set()
    for a in soup.select('a[href*="/n/"]'):
        link = urljoin(FOLHA_DIRIGIDA_URL, a.get("href", "")).split("?")[0]
        titulo = (a.get("title") or a.get_text(separator=" ", strip=True)).strip()
        # Links de menu/categoria ("Fiscais", "Concursos Federais"...) têm título curto; manchete não.
        if link in vistos or len(titulo) < 30:
            continue
        vistos.add(link)
        if link not in historico:
            resumo = resumo_folha(link) if len(itens) < FOLHA_DIRIGIDA_MAX_RESUMOS else ""
            itens.append(
                "⭐ [FONTE PRIORITÁRIA - FOLHA DIRIGIDA / QCONCURSOS]\n"
                f"Título: {titulo[:200]}\n"
                f"Link: {link}"
                + (f"\nResumo: {resumo[:300]}" if resumo else "")
            )
        novos_hashes[link] = agora
        if len(vistos) >= FOLHA_DIRIGIDA_MAX_LINKS:
            break
    print(f"Folha Dirigida: {len(vistos)} manchetes na capa, {len(itens)} novas")
    return itens

def resumo_folha(link):
    """Linha-fina da matéria (og:description), para a IA não ter só o título."""
    try:
        resp = requests.get(link, headers=HEADERS, timeout=10)
        if resp.status_code != 200:
            return ""
        soup = BeautifulSoup(resp.text, "html.parser")
        meta = soup.find("meta", attrs={"property": "og:description"}) or soup.find("meta", attrs={"name": "description"})
        return (meta.get("content") or "").strip() if meta else ""
    except Exception:
        return ""

def mensagem_telegram_recente(msg, max_horas=48):
    bloco = msg.find_parent("div", class_="tgme_widget_message")
    tempo = bloco.find("time") if bloco else None
    if not tempo or not tempo.get("datetime"):
        return False
    try:
        pub_dt = datetime.fromisoformat(tempo["datetime"])
    except ValueError:
        return False
    return (datetime.now(timezone.utc) - pub_dt).total_seconds() <= max_horas * 3600

def coletar_tudo(historico):
    itens_prioritarios = []
    itens_complementares = []
    novos_hashes = {}
    agora = time.time()

    # 0. Folha Dirigida (página inicial)
    try:
        itens_prioritarios.extend(coletar_folha_dirigida(historico, novos_hashes, agora))
    except Exception as e:
        print(f"Erro Folha Dirigida: {e}")

    # 1. RSS
    for feed_info in FEEDS_NOTICIAS:
        url = feed_info["url"]
        nome = feed_info["nome"]
        eh_prioridade = feed_info["prioridade"]
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:15]:
                link = entry.get("link", "")
                if link and link not in historico and eh_recente(entry, 48):
                    data_pub = formatar_data(entry)
                    tag_prefixo = "⭐ [FONTE PRIORITÁRIA - FOLHA DIRIGIDA / QCONCURSOS]" if eh_prioridade else f"[{nome}]"
                    texto_item = (
                        f"{tag_prefixo} Publicado em: {data_pub}\n"
                        f"Título: {entry.title}\n"
                        f"Link: {link}\n"
                        f"Resumo: {entry.get('summary', '')[:300]}"
                    )
                    if eh_prioridade:
                        itens_prioritarios.append(texto_item)
                    else:
                        itens_complementares.append(texto_item)
                    novos_hashes[link] = agora
        except Exception as e:
            print(f"Erro RSS {nome}: {e}")

    # 2. YouTube
    for yt_info in FEEDS_YOUTUBE:
        url = yt_info["url"]
        nome = yt_info["nome"]
        eh_prioridade = yt_info["prioridade"]
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:8]:
                link = entry.get("link", "")
                if link and link not in historico and eh_recente(entry, 48):
                    data_pub = formatar_data(entry)
                    tag_prefixo = "⭐ [VÍDEO PRIORITÁRIO - FOLHA DIRIGIDA]" if eh_prioridade else f"[Vídeo - {nome}]"
                    texto_item = (
                        f"{tag_prefixo} Publicado em: {data_pub}\n"
                        f"Título: {entry.title}\n"
                        f"Link: {link}"
                    )
                    if eh_prioridade:
                        itens_prioritarios.append(texto_item)
                    else:
                        itens_complementares.append(texto_item)
                    novos_hashes[link] = agora
        except Exception as e:
            print(f"Erro YouTube {nome}: {e}")

    # 3. Telegram
    for tg_info in CANAIS_TELEGRAM:
        canal = tg_info["nome"]
        eh_prioridade = tg_info["prioridade"]
        try:
            url = f"https://t.me/s/{canal}"
            resp = requests.get(url, headers=HEADERS, timeout=12)
            if resp.status_code == 200:
                soup = BeautifulSoup(resp.text, "html.parser")
                mensagens = soup.find_all("div", class_="tgme_widget_message_text")
                for msg in mensagens[-6:]:
                    if not mensagem_telegram_recente(msg, 48):
                        continue
                    texto = msg.get_text(separator=" ", strip=True)
                    if texto and len(texto) > 20:
                        msg_hash = hashlib.md5(texto.encode("utf-8")).hexdigest()
                        if msg_hash not in historico:
                            tag_prefixo = "⭐ [TELEGRAM PRIORITÁRIO - FOLHA DIRIGIDA]" if eh_prioridade else f"[Telegram @{canal}]"
                            texto_item = f"{tag_prefixo}: {texto}"
                            if eh_prioridade:
                                itens_prioritarios.append(texto_item)
                            else:
                                itens_complementares.append(texto_item)
                            novos_hashes[msg_hash] = agora
        except Exception as e:
            print(f"Erro Telegram @{canal}: {e}")

    todos_itens = itens_prioritarios + itens_complementares
    return todos_itens, novos_hashes

def montar_prompt(conteudo):
    return (
        "Você é um jornalista analista sênior de concursos públicos.\n"
        "Analise o material coletado nas últimas horas e gere o boletim de notícias.\n\n"
        "🎯 DIRETRIZES:\n"
        "1. Cubra TODAS as fontes: Folha Dirigida (itens com ⭐), Gran, Estratégia, YouTube e Telegram. "
        "Não deixe de fora uma notícia relevante só porque ela não saiu na Folha.\n"
        "2. Quando a mesma notícia aparecer em mais de uma fonte, junte num item só e liste todos os links, com o da Folha primeiro.\n"
        "3. Ordem: atos oficiais primeiro (editais publicados, inscrições abertas, bancas definidas, autorizações, comissões, resultados), "
        "depois previsões e o restante.\n"
        "4. Vídeos do YouTube só entram se forem notícia (edital, banca, autorização, resultado); aulas e revisões de matéria ficam de fora.\n"
        "5. IGNORE cupons, descontos, promoções e anúncios de venda de cursos ou materiais: o boletim é só de notícias.\n"
        "6. Use SOMENTE as informações dos DADOS COLETADOS. Não invente nem complete números, vagas, salários, bancas ou datas; "
        "se o item só tiver título, resuma apenas o que o título diz.\n\n"
        "ESTRUTURA DO E-MAIL:\n\n"
        "=========================================\n"
        "🔥 NOTÍCIAS QUENTES E EDITAIS RECENTES\n"
        "=========================================\n"
        "📌 **[Nome do Concurso] — [Status / Destaque]**\n"
        "- **Resumo:** Vagas, remuneração, cargos ou novidade oficial (2 a 3 linhas).\n"
        "- **Fontes:** [Link(s) original(is), Folha primeiro]\n\n"
        f"DADOS COLETADOS:\n{conteudo}"
    )

def lista_de_modelos():
    preferido = os.environ.get("GEMINI_MODEL", "").strip()
    modelos = [preferido] if preferido else []
    return modelos + [m for m in MODELOS_GEMINI if m != preferido]

def analisar_unificado(conteudo, client=None, espera_retry=20):
    """Devolve (texto, modelo_usado). Se nenhum modelo responder, levanta RuntimeError."""
    if client is None:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        client = genai.Client(api_key=api_key)
    prompt = montar_prompt(conteudo)
    falhas = []

    for modelo in lista_de_modelos():
        for tentativa in (1, 2):
            try:
                res = client.models.generate_content(model=modelo, contents=prompt)
                texto = (res.text or "").strip()
                if not texto:
                    raise ValueError("resposta vazia")
                print(f"Boletim gerado com {modelo}")
                return texto, modelo
            except genai_errors.APIError as e:
                falhas.append(f"{modelo}: {e.code} {str(e)[:200]}")
                print(f"Falha no modelo {modelo} (tentativa {tentativa}): {e.code} {str(e)[:200]}")
                # Cota estourada ou instabilidade do Google: espera e tenta o mesmo modelo de novo uma vez
                if tentativa == 1 and e.code in (429, 500, 503, 504):
                    time.sleep(espera_retry)
                    continue
                break
            except Exception as e:
                falhas.append(f"{modelo}: {str(e)[:200]}")
                print(f"Falha no modelo {modelo}: {str(e)[:200]}")
                break

    raise RuntimeError("Nenhum modelo Gemini respondeu:\n" + "\n".join(falhas))

def montar_email_emergencia(noticias, erro):
    lista = "\n\n---\n\n".join(noticias) if noticias else "(Nenhuma notícia nova nesta rodada.)"
    return (
        "⚠️ A IA (Gemini) não conseguiu gerar o boletim desta rodada.\n"
        "Abaixo estão as notícias coletadas, sem resumo.\n\n"
        + lista
        + f"\n\n—\nDetalhe técnico do erro:\n{erro}"
    )

def enviar_email(corpo, assunto="🔥 Radar Concursos: Notícias Quentes"):
    remetente = os.environ.get("EMAIL_ORIGEM", "").strip()
    senha = os.environ.get("EMAIL_SENHA", "").strip()
    destinatarios_brutos = os.environ.get("EMAIL_DESTINO", "").strip()

    lista_destinatarios = [e.strip() for e in destinatarios_brutos.split(",") if e.strip()]

    msg = MIMEMultipart()
    msg["From"] = remetente
    msg["To"] = ", ".join(lista_destinatarios)
    msg["Subject"] = assunto
    msg.attach(MIMEText(corpo, "plain", "utf-8"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(remetente, senha)
        server.sendmail(remetente, lista_destinatarios, msg.as_string())
    print(f"E-mail enviado com sucesso para: {lista_destinatarios}")

def main():
    print("Iniciando varredura de notícias...")
    historico = carregar_historico()
    novidades, novos_hashes = coletar_tudo(historico)

    if not novidades:
        print("Nenhuma novidade recente encontrada nesta rodada. E-mail poupado.")
        return

    print(f"Coletados {len(novidades)} itens. Processando na IA...")
    try:
        relatorio, modelo = analisar_unificado("\n---\n".join(novidades))
        enviar_email(relatorio + f"\n\n—\nGerado com {modelo}")
    except RuntimeError as e:
        # A IA falhou em todos os modelos: em vez de mandar só a mensagem de erro (como antes),
        # manda a lista crua de notícias, com aviso no assunto.
        print(str(e))
        enviar_email(
            montar_email_emergencia(novidades, str(e)),
            assunto="⚠️ Radar Concursos: notícias SEM resumo (a IA falhou)",
        )

    historico.update(novos_hashes)
    salvar_historico(historico)

if __name__ == "__main__":
    main()
