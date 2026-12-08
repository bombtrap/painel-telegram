import os
import time
import psycopg2
import requests
from datetime import datetime, timedelta
from twilio.rest import Client

RAPIDAPI_KEY = os.getenv("RAPIDAPI_KEY")
TRAVELPAYOUTS_TOKEN = os.getenv("TRAVELPAYOUTS_TOKEN")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN")
TWILIO_NUMERO = os.getenv("TWILIO_NUMERO")

TOKENS_MENSAIS_RAPIDAPI = 200
DIAS_MES = 30
MARGEM_SEGURANCA = 0.95
INTERVALO_CALENDARIO_SEGUNDOS = 3600
MARGEM_PRE_FILTRO_TP = 1.10
MAX_CONFIRMACOES_RAPIDAPI_POR_ROTA = 2

ISCAS_AUTOMATICAS = ["GIG", "SDU", "CNF", "BSB", "SSA", "FOR"]

rapidapi_quota = {
    "limit": TOKENS_MENSAIS_RAPIDAPI,
    "remaining": None,
    "reset_at": None,
}


def disparar_ligacao_twilio(telefone_usuario):
    try:
        client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
        destino = telefone_usuario if telefone_usuario else os.getenv("TWILIO_NUMERO_DESTINO")
        if not destino:
            return

        mensagem_twiml = '<Response><Say language="pt-BR" voice="alice">Atenção! Radar de passagens disparado! Verifique o seu Telegram imediatamente, o preço alvo foi atingido!</Say></Response>'
        client.calls.create(twiml=mensagem_twiml, to=destino, from_=TWILIO_NUMERO)
        print(f"   📞 [Twilio] Ligação efetuada com sucesso para {destino}")
    except Exception as e:
        print(f"   ❌ Erro Twilio: {e}")


def enviar_alerta_telegram(chat_id, mensagem):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        requests.post(
            url,
            json={"chat_id": chat_id, "text": mensagem, "parse_mode": "HTML", "disable_web_page_preview": True},
        )
        print("   🔔 [Telegram] Mensagem entregue ao utilizador com sucesso!")
    except Exception as e:
        print(f"   ❌ Erro Telegram: {e}")


def limpar_preco(preco_bruto):
    try:
        if isinstance(preco_bruto, (int, float)):
            return float(preco_bruto)
        texto_limpo = str(preco_bruto).replace("R$", "").replace(" ", "")
        if "," in texto_limpo:
            texto_limpo = texto_limpo.replace(".", "").replace(",", ".")
        elif "." in texto_limpo and len(texto_limpo.split(".")[-1]) == 3:
            texto_limpo = texto_limpo.replace(".", "")
        return float(texto_limpo)
    except Exception:
        return None


def pode_usar_rapidapi():
    """Indica se há chave RapidAPI e créditos mensais disponíveis."""
    if not RAPIDAPI_KEY:
        return False
    if (
        rapidapi_quota["remaining"] == 0
        and rapidapi_quota["reset_at"] is not None
        and time.time() < rapidapi_quota["reset_at"]
    ):
        return False
    return True


def _atualizar_cota_rapidapi(headers):
    """Atualiza o estado da cota mensal com base nos cabeçalhos do RapidAPI."""
    limit_raw = headers.get("X-RateLimit-Requests-Limit")
    rem_raw = headers.get("X-RateLimit-Requests-Remaining")
    reset_raw = headers.get("X-RateLimit-Requests-Reset")

    try:
        if limit_raw is not None:
            rapidapi_quota["limit"] = int(limit_raw)
        if rem_raw is not None:
            rapidapi_quota["remaining"] = int(rem_raw)
        if reset_raw is not None:
            rapidapi_quota["reset_at"] = time.time() + int(reset_raw)
    except (TypeError, ValueError):
        return

    if rapidapi_quota["remaining"] is not None:
        print(f"      📊 [RapidAPI] Restam {rapidapi_quota['remaining']}/{rapidapi_quota['limit']} créditos no mês")


def consultar_skyscanner(origem, destino, data):
    """Consulta voos ao vivo na RapidAPI (skyscanner-flights4) e rastreia cota mensal."""
    if not RAPIDAPI_KEY:
        return []
    if (
        rapidapi_quota["remaining"] == 0
        and rapidapi_quota["reset_at"] is not None
        and time.time() < rapidapi_quota["reset_at"]
    ):
        print("      ⚠️ [RapidAPI] Cota mensal esgotada; aguardando renovação.")
        return []

    url = "https://skyscanner-flights4.p.rapidapi.com/api/v1/search"
    headers = {"X-RapidAPI-Key": RAPIDAPI_KEY, "X-RapidAPI-Host": "skyscanner-flights4.p.rapidapi.com"}
    params = {
        "origin": origem,
        "destination": "GRU" if destino == "SAO" else destino,
        "date": data,
        "adults": "1",
        "currency": "BRL",
        "cabin": "economy",
        "market": "BR",
        "locale": "pt-BR",
        "limit": "15",
    }
    try:
        res = requests.get(url, headers=headers, params=params, timeout=15)
        _atualizar_cota_rapidapi(res.headers)
        if res.status_code == 200:
            return res.json().get("results", [])
    except Exception as e:
        print(f"      ❌ Erro RapidAPI: {e}")
    return []


def consultar_calendario_travelpayouts(origem, destino, meses, cache_ciclo=None):
    """Baixa a matriz mensal da Travelpayouts para os meses informados e retorna preços por data."""
    if not TRAVELPAYOUTS_TOKEN:
        return {}

    if cache_ciclo is None:
        cache_ciclo = {}

    url = "https://api.travelpayouts.com/v2/prices/month-matrix"
    headers = {"X-Access-Token": TRAVELPAYOUTS_TOKEN, "Accept-Encoding": "gzip, deflate"}
    precos_por_data = {}
    chamadas_realizadas = 0

    for month_str in meses:
        chave_cache = (origem, destino, month_str)
        if chave_cache in cache_ciclo:
            itens = cache_ciclo[chave_cache]
        else:
            if chamadas_realizadas > 0:
                time.sleep(0.4)
            chamadas_realizadas += 1
            params = {
                "origin": origem,
                "destination": destino,
                "month": month_str,
                "one_way": "true",
                "currency": "brl",
                "show_to_affiliates": "true",
            }
            try:
                res = requests.get(url, headers=headers, params=params, timeout=20)
                if res.status_code == 200:
                    itens = res.json().get("data", []) or []
                else:
                    print(f"      ⚠️ [Travelpayouts] HTTP {res.status_code} para {origem}->{destino} ({month_str})")
                    itens = []
            except Exception as e:
                print(f"      ❌ Erro Travelpayouts ({origem}->{destino} {month_str}): {e}")
                itens = []
            cache_ciclo[chave_cache] = itens

        for item in itens:
            depart_date = item.get("depart_date")
            valor = item.get("value")
            if not depart_date or valor is None:
                continue
            preco_float = float(valor)
            atual = precos_por_data.get(depart_date)
            if atual is None or preco_float < atual["preco"]:
                precos_por_data[depart_date] = {
                    "preco": preco_float,
                    "paradas": int(item.get("number_of_changes", 0) or 0),
                    "gate": item.get("gate", "") or "",
                }

    return precos_por_data


def filtrar_candidatos_janela(precos_por_data, datas_validas_set, teto_maximo, exigir_direto=False):
    """Filtra datas da janela configurada, retornando a melhor oferta e candidatas para confirmação."""
    na_janela = []
    for data_str, info in precos_por_data.items():
        if data_str not in datas_validas_set:
            continue
        if exigir_direto and info["paradas"] != 0:
            continue
        na_janela.append((data_str, info))

    na_janela.sort(key=lambda par: par[1]["preco"])
    melhor_janela = na_janela[0] if na_janela else None
    limite_pre_filtro = teto_maximo * MARGEM_PRE_FILTRO_TP
    candidatos = [(data_str, info) for data_str, info in na_janela if info["preco"] <= limite_pre_filtro]
    return melhor_janela, candidatos


def calcular_espera_segundos(reqs_rapidapi_gastas):
    """Calcula o intervalo até o próximo ciclo equilibrando calendário grátis e cota mensal RapidAPI."""
    if reqs_rapidapi_gastas == 0 or rapidapi_quota["remaining"] == 0:
        return INTERVALO_CALENDARIO_SEGUNDOS

    if (
        rapidapi_quota["remaining"] is not None
        and rapidapi_quota["reset_at"] is not None
        and rapidapi_quota["reset_at"] > time.time()
    ):
        dias_restantes = max((rapidapi_quota["reset_at"] - time.time()) / 86400.0, 1.0)
        tokens_por_dia = max((rapidapi_quota["remaining"] / dias_restantes) * MARGEM_SEGURANCA, 1.0)
    else:
        tokens_por_dia = (TOKENS_MENSAIS_RAPIDAPI / DIAS_MES) * MARGEM_SEGURANCA

    tempo_espera = (86400 * reqs_rapidapi_gastas) / tokens_por_dia
    return max(tempo_espera, 900)


def formatar_info_flexibilidade(data_atual_obj, data_base_obj):
    diferenca = (data_atual_obj - data_base_obj).days
    if diferenca == 0:
        return "Na data exata estipulada"
    if diferenca < 0:
        return f"{abs(diferenca)} dia(s) ANTES da data estipulada"
    return f"{diferenca} dia(s) DEPOIS da data estipulada"


def _link_skyscanner(origem, destino, data_url):
    dest_url = "gru" if destino == "SAO" else destino.lower()
    return f"https://www.skyscanner.com.br/transporte/voos/{origem.lower()}/{dest_url}/{data_url}/?adults=1&cabinclass=economy&locale=pt-BR&market=BR&currency=BRL"


def _contem_destino_nas_pernas(voo, destino):
    legs_upper = str(voo.get("legs", "")).upper()
    if destino in legs_upper:
        return True
    if destino == "SAO" and any(ap in legs_upper for ap in ["GRU", "CGH", "VCP"]):
        return True
    return False


def _selecionar_melhor_voo_rapidapi(voos, exigir_direto=False):
    if not voos:
        return None, None
    voos_ordenados = sorted(voos, key=lambda x: limpar_preco(x.get("price_raw")) or 999999)
    for voo in voos_ordenados:
        preco = limpar_preco(voo.get("price_raw"))
        if not preco:
            continue
        if exigir_direto and "direct" not in voo.get("tags", []):
            continue
        return voo, preco
    return None, None


def _processar_radar_hibrido(
    origem,
    destino,
    alternativo,
    max_paradas,
    skip_principal,
    paradas_principal,
    skip_alternativa,
    data_base_obj,
    datas_para_pesquisar,
    preco_alvo_float,
    teto_maximo,
    cache_tp_ciclo,
):
    """Executa varredura mensal via Travelpayouts e confirma candidatas ao vivo na RapidAPI."""
    tokens_gastos = 0
    melhor_preco_absoluto = float("inf")
    mensagem_campea = None

    datas_validas_set = {d.strftime("%Y-%m-%d") for d in datas_para_pesquisar}
    meses_necessarios = sorted({d.strftime("%Y-%m-01") for d in datas_para_pesquisar})
    meses_label = ", ".join(m[:7] for m in meses_necessarios)

    # 1. Principal via Travelpayouts (meses inteiros)
    print(f"      📅 [Travelpayouts] Baixando calendário ({meses_label}) para {origem} ➡️ {destino}...")
    precos_tp = consultar_calendario_travelpayouts(origem, destino, meses_necessarios, cache_tp_ciclo)
    melhor_janela, candidatos = filtrar_candidatos_janela(
        precos_tp, datas_validas_set, teto_maximo, exigir_direto=(paradas_principal == 0)
    )
    qtd_janela = sum(1 for d in datas_validas_set if d in precos_tp)

    if melhor_janela:
        data_m, info_m = melhor_janela
        print(f"      ✅ {qtd_janela}/{len(datas_validas_set)} dias na janela. Menor no calendário: {data_m} por R$ {info_m['preco']:.2f} ({info_m['paradas']} parada(s))")
    else:
        print(f"      ℹ️ Nenhum preço em cache na Travelpayouts para a janela ({qtd_janela}/{len(datas_validas_set)} dias).")

    if not candidatos:
        print("      💸 Nenhum dia perto do teto; 0 créditos RapidAPI gastos nesta rota.")
    else:
        for data_str, info_tp in candidatos[:MAX_CONFIRMACOES_RAPIDAPI_POR_ROTA]:
            data_alvo_obj = datetime.strptime(data_str, "%Y-%m-%d")
            data_url = data_alvo_obj.strftime("%y%m%d")
            texto_flex = formatar_info_flexibilidade(data_alvo_obj, data_base_obj)
            link = _link_skyscanner(origem, destino, data_url)

            voo_vivo = None
            preco_vivo = None
            if pode_usar_rapidapi():
                tokens_gastos += 1
                print(f"      🔎 [RapidAPI] Confirmando ao vivo {origem} ➡️ {destino} em {data_str} (TP: R$ {info_tp['preco']:.2f})...")
                voos_principais = consultar_skyscanner(origem, destino, data_str)
                voo_vivo, preco_vivo = _selecionar_melhor_voo_rapidapi(
                    voos_principais, exigir_direto=(paradas_principal == 0)
                )
                time.sleep(1.0)

            if preco_vivo is not None:
                print(f"      ✈️ Preço ao vivo confirmado: R$ {preco_vivo:.2f}")
                if preco_vivo <= teto_maximo and preco_vivo < melhor_preco_absoluto:
                    melhor_preco_absoluto = preco_vivo
                    mensagem_campea = (
                        f"🏆 <b>MELHOR OFERTA ENCONTRADA (Voo Regular)!</b>\n\n"
                        f"✈️ <b>Rota:</b> {origem} ➡️ {destino}\n"
                        f"📅 <b>Data:</b> {data_str}\n"
                        f"🔄 <i>{texto_flex}</i>\n"
                        f"🎯 <b>Alvo:</b> R$ {preco_alvo_float:.2f} / <b>Margem:</b> R$ {teto_maximo:.2f}\n"
                        f"💵 <b>Preço Real:</b> R$ {preco_vivo:.2f}\n\n"
                        f"👉 <a href='{link}'>🛒 COMPRAR NO SKYSCANNER</a>"
                    )
                    print(f"      🎯 BINGO! Oferta atingiu o alvo: R$ {preco_vivo:.2f}!")
            elif info_tp["preco"] <= teto_maximo and info_tp["preco"] < melhor_preco_absoluto:
                melhor_preco_absoluto = info_tp["preco"]
                mensagem_campea = (
                    f"🏆 <b>MELHOR OFERTA ENCONTRADA (Calendário Travelpayouts)!</b>\n\n"
                    f"✈️ <b>Rota:</b> {origem} ➡️ {destino}\n"
                    f"📅 <b>Data:</b> {data_str}\n"
                    f"🔄 <i>{texto_flex}</i>\n"
                    f"🎯 <b>Alvo:</b> R$ {preco_alvo_float:.2f} / <b>Margem:</b> R$ {teto_maximo:.2f}\n"
                    f"💵 <b>Preço Estimado:</b> R$ {info_tp['preco']:.2f}\n\n"
                    f"👉 <a href='{link}'>🛒 VER NO SKYSCANNER</a>"
                )
                print(f"      🎯 BINGO (TP)! Oferta atingiu o alvo: R$ {info_tp['preco']:.2f}!")

    # 2. Skiplagging Principal
    if skip_principal == "sim" and paradas_principal >= 1:
        print("      🕵️ Explorando rotas ocultas (Skiplagging) via calendário...")
        candidatos_skip = []
        for isca in ISCAS_AUTOMATICAS:
            if isca == destino or isca == origem:
                continue
            precos_isca = consultar_calendario_travelpayouts(origem, isca, meses_necessarios, cache_tp_ciclo)
            _, cand_isca = filtrar_candidatos_janela(precos_isca, datas_validas_set, teto_maximo, exigir_direto=False)
            for data_str, info_tp in cand_isca:
                candidatos_skip.append((info_tp["preco"], isca, data_str))

        candidatos_skip.sort(key=lambda x: x[0])
        confirmados_skip = 0
        for _, isca, data_str in candidatos_skip:
            if confirmados_skip >= MAX_CONFIRMACOES_RAPIDAPI_POR_ROTA or not pode_usar_rapidapi():
                break
            confirmados_skip += 1
            tokens_gastos += 1
            voos_isca = consultar_skyscanner(origem, isca, data_str)
            time.sleep(1.0)
            if not voos_isca:
                continue
            voos_isca.sort(key=lambda x: limpar_preco(x.get("price_raw")) or 999999)
            data_alvo_obj = datetime.strptime(data_str, "%Y-%m-%d")
            data_url = data_alvo_obj.strftime("%y%m%d")
            texto_flex = formatar_info_flexibilidade(data_alvo_obj, data_base_obj)
            for voo_i in voos_isca:
                preco_i = limpar_preco(voo_i.get("price_raw"))
                if not preco_i or preco_i > teto_maximo:
                    continue
                if _contem_destino_nas_pernas(voo_i, destino) and preco_i < melhor_preco_absoluto:
                    melhor_preco_absoluto = preco_i
                    link = _link_skyscanner(origem, isca, data_url)
                    mensagem_campea = (
                        f"🏆🔥 <b>MELHOR OFERTA - PASSAGEM OCULTA (SKIPLAGGING)!</b>\n\n"
                        f"✈️ <b>Voo:</b> {origem} ➡️ {isca} (Abandone em {destino})\n"
                        f"📅 <b>Data:</b> {data_str}\n"
                        f"🔄 <i>{texto_flex}</i>\n"
                        f"🎯 <b>Alvo:</b> R$ {preco_alvo_float:.2f} / <b>Margem:</b> R$ {teto_maximo:.2f}\n"
                        f"💵 <b>Preço Real:</b> R$ {preco_i:.2f}\n\n"
                        f"👉 <a href='{link}'>🛒 COMPRAR NO SKYSCANNER</a>\n⚠️ Leve apenas bagagem de mão!"
                    )
                    print(f"      🎯 BINGO (SKIP)! Voo até {isca} abandonando em {destino} por R$ {preco_i:.2f}!")
                    break

    # 3. Alternativo
    if alternativo and alternativo.strip():
        print(f"      🚌 Avaliando rota alternativa via {alternativo}...")
        precos_alt = consultar_calendario_travelpayouts(origem, alternativo, meses_necessarios, cache_tp_ciclo)
        _, candidatos_alt = filtrar_candidatos_janela(
            precos_alt, datas_validas_set, teto_maximo, exigir_direto=(max_paradas == 0)
        )
        for data_str, info_tp in candidatos_alt[:MAX_CONFIRMACOES_RAPIDAPI_POR_ROTA]:
            data_alvo_obj = datetime.strptime(data_str, "%Y-%m-%d")
            data_url = data_alvo_obj.strftime("%y%m%d")
            texto_flex = formatar_info_flexibilidade(data_alvo_obj, data_base_obj)
            link = _link_skyscanner(origem, alternativo, data_url)

            voo_alt = None
            preco_alt = None
            if pode_usar_rapidapi():
                tokens_gastos += 1
                voos_alternativos = consultar_skyscanner(origem, alternativo, data_str)
                voo_alt, preco_alt = _selecionar_melhor_voo_rapidapi(
                    voos_alternativos, exigir_direto=(max_paradas == 0)
                )
                time.sleep(1.0)

            if voo_alt is not None and preco_alt is not None and preco_alt <= teto_maximo:
                contem_destino = _contem_destino_nas_pernas(voo_alt, destino)
                if preco_alt < melhor_preco_absoluto:
                    if skip_alternativa == "sim" and contem_destino and max_paradas >= 1:
                        melhor_preco_absoluto = preco_alt
                        mensagem_campea = (
                            f"🏆🔥 <b>MELHOR OFERTA - SKIP NA ALTERNATIVA!</b>\n\n"
                            f"✈️ <b>Voo:</b> {origem} ➡️ {alternativo} (Desça em {destino})\n"
                            f"📅 <b>Data:</b> {data_str}\n"
                            f"🔄 <i>{texto_flex}</i>\n"
                            f"🎯 <b>Alvo:</b> R$ {preco_alvo_float:.2f} / <b>Margem:</b> R$ {teto_maximo:.2f}\n"
                            f"💵 <b>Preço:</b> R$ {preco_alt:.2f}\n\n"
                            f"👉 <a href='{link}'>🛒 COMPRAR NO SKYSCANNER</a>"
                        )
                        print(f"      🎯 BINGO (ALT-SKIP)! Rota via {alternativo} por R$ {preco_alt:.2f}!")
                    elif skip_alternativa == "nao" or not contem_destino:
                        melhor_preco_absoluto = preco_alt
                        mensagem_campea = (
                            f"🏆🚌 <b>MELHOR OFERTA - ALTERNATIVA REGULAR!</b>\n\n"
                            f"✈️ <b>Voo:</b> {origem} ➡️ {alternativo} (Termine via terra até {destino})\n"
                            f"📅 <b>Data:</b> {data_str}\n"
                            f"🔄 <i>{texto_flex}</i>\n"
                            f"🎯 <b>Alvo:</b> R$ {preco_alvo_float:.2f} / <b>Margem:</b> R$ {teto_maximo:.2f}\n"
                            f"💵 <b>Preço:</b> R$ {preco_alt:.2f}\n\n"
                            f"👉 <a href='{link}'>🛒 COMPRAR NO SKYSCANNER</a>"
                        )
                        print(f"      🎯 BINGO (ALT)! Rota até {alternativo} por R$ {preco_alt:.2f}!")
            elif voo_alt is None and skip_alternativa != "sim" and info_tp["preco"] <= teto_maximo and info_tp["preco"] < melhor_preco_absoluto:
                melhor_preco_absoluto = info_tp["preco"]
                mensagem_campea = (
                    f"🏆🚌 <b>MELHOR OFERTA - ALTERNATIVA (Calendário Travelpayouts)!</b>\n\n"
                    f"✈️ <b>Voo:</b> {origem} ➡️ {alternativo} (Termine via terra até {destino})\n"
                    f"📅 <b>Data:</b> {data_str}\n"
                    f"🔄 <i>{texto_flex}</i>\n"
                    f"🎯 <b>Alvo:</b> R$ {preco_alvo_float:.2f} / <b>Margem:</b> R$ {teto_maximo:.2f}\n"
                    f"💵 <b>Preço Estimado:</b> R$ {info_tp['preco']:.2f}\n\n"
                    f"👉 <a href='{link}'>🛒 VER NO SKYSCANNER</a>"
                )
                print(f"      🎯 BINGO (ALT-TP)! Rota até {alternativo} por R$ {info_tp['preco']:.2f}!")

    return tokens_gastos, melhor_preco_absoluto, mensagem_campea


def _processar_radar_legado(
    origem,
    destino,
    alternativo,
    max_paradas,
    skip_principal,
    paradas_principal,
    skip_alternativa,
    data_base_obj,
    datas_para_pesquisar,
    preco_alvo_float,
    teto_maximo,
):
    """Fallback dia-a-dia na RapidAPI quando TRAVELPAYOUTS_TOKEN não está configurado."""
    tokens_gastos = 0
    melhor_preco_absoluto = float("inf")
    mensagem_campea = None

    for data_alvo_obj in datas_para_pesquisar:
        data_str = data_alvo_obj.strftime("%Y-%m-%d")
        data_url = data_alvo_obj.strftime("%y%m%d")
        texto_flex = formatar_info_flexibilidade(data_alvo_obj, data_base_obj)

        print(f"\n   📅 Testando data: {data_str} ({texto_flex})")

        tokens_gastos += 1
        print("      ✈️ Procurando voos regulares na malha aérea...")
        voos_principais = consultar_skyscanner(origem, destino, data_str)
        if voos_principais:
            voos_principais.sort(key=lambda x: limpar_preco(x.get("price_raw")) or 999999)
            menor_preco = limpar_preco(voos_principais[0].get("price_raw"))
            print(f"      ✅ {len(voos_principais)} voos encontrados. Melhor preço base: R$ {menor_preco}")

            for voo in voos_principais:
                preco_reg = limpar_preco(voo.get("price_raw"))
                if not preco_reg or (paradas_principal == 0 and "direct" not in voo.get("tags", [])):
                    continue
                if preco_reg <= teto_maximo and preco_reg < melhor_preco_absoluto:
                    melhor_preco_absoluto = preco_reg
                    link = _link_skyscanner(origem, destino, data_url)
                    mensagem_campea = (
                        f"🏆 <b>MELHOR OFERTA ENCONTRADA (Voo Regular)!</b>\n\n"
                        f"✈️ <b>Rota:</b> {origem} ➡️ {destino}\n"
                        f"📅 <b>Data:</b> {data_str}\n"
                        f"🔄 <i>{texto_flex}</i>\n"
                        f"🎯 <b>Alvo:</b> R$ {preco_alvo_float:.2f} / <b>Margem:</b> R$ {teto_maximo:.2f}\n"
                        f"💵 <b>Preço Real:</b> R$ {preco_reg:.2f}\n\n"
                        f"👉 <a href='{link}'>🛒 COMPRAR NO SKYSCANNER</a>"
                    )
                    print(f"      🎯 BINGO! Oferta atingiu o alvo: R$ {preco_reg}!")
                break
        else:
            print("      ❌ Nenhum voo regular disponível para esta data.")

        if skip_principal == "sim" and paradas_principal >= 1:
            print("      🕵️ Explorando rotas ocultas (Skiplagging)...")
            destinos_teste = [iscal for iscal in ISCAS_AUTOMATICAS if iscal != destino and iscal != origem]
            for isca in destinos_teste:
                tokens_gastos += 1
                voos_isca = consultar_skyscanner(origem, isca, data_str)
                if not voos_isca:
                    continue
                voos_isca.sort(key=lambda x: limpar_preco(x.get("price_raw")) or 999999)
                encontrou_skip = False
                for voo_i in voos_isca:
                    preco_i = limpar_preco(voo_i.get("price_raw"))
                    if not preco_i or preco_i > teto_maximo:
                        continue
                    if _contem_destino_nas_pernas(voo_i, destino):
                        if preco_i < melhor_preco_absoluto:
                            melhor_preco_absoluto = preco_i
                            link = _link_skyscanner(origem, isca, data_url)
                            mensagem_campea = (
                                f"🏆🔥 <b>MELHOR OFERTA - PASSAGEM OCULTA (SKIPLAGGING)!</b>\n\n"
                                f"✈️ <b>Voo:</b> {origem} ➡️ {isca} (Abandone em {destino})\n"
                                f"📅 <b>Data:</b> {data_str}\n"
                                f"🔄 <i>{texto_flex}</i>\n"
                                f"🎯 <b>Alvo:</b> R$ {preco_alvo_float:.2f} / <b>Margem:</b> R$ {teto_maximo:.2f}\n"
                                f"💵 <b>Preço Real:</b> R$ {preco_i:.2f}\n\n"
                                f"👉 <a href='{link}'>🛒 COMPRAR NO SKYSCANNER</a>\n⚠️ Leve apenas bagagem de mão!"
                            )
                            print(f"      🎯 BINGO (SKIP)! Voo até {isca} abandonando em {destino} por R$ {preco_i}!")
                            encontrou_skip = True
                        break
                if encontrou_skip:
                    break

        if alternativo and alternativo.strip():
            print(f"      🚌 Avaliando rota alternativa via {alternativo}...")
            tokens_gastos += 1
            voos_alternativos = consultar_skyscanner(origem, alternativo, data_str)
            if voos_alternativos:
                voos_alternativos.sort(key=lambda x: limpar_preco(x.get("price_raw")) or 999999)
                for voo_alt in voos_alternativos:
                    preco_alt = limpar_preco(voo_alt.get("price_raw"))
                    if not preco_alt or preco_alt > teto_maximo:
                        continue
                    if max_paradas == 0 and "direct" not in voo_alt.get("tags", []):
                        continue
                    contem_destino = _contem_destino_nas_pernas(voo_alt, destino)
                    if preco_alt < melhor_preco_absoluto:
                        link = _link_skyscanner(origem, alternativo, data_url)
                        if skip_alternativa == "sim" and contem_destino and max_paradas >= 1:
                            melhor_preco_absoluto = preco_alt
                            mensagem_campea = (
                                f"🏆🔥 <b>MELHOR OFERTA - SKIP NA ALTERNATIVA!</b>\n\n"
                                f"✈️ <b>Voo:</b> {origem} ➡️ {alternativo} (Desça em {destino})\n"
                                f"📅 <b>Data:</b> {data_str}\n"
                                f"🔄 <i>{texto_flex}</i>\n"
                                f"🎯 <b>Alvo:</b> R$ {preco_alvo_float:.2f} / <b>Margem:</b> R$ {teto_maximo:.2f}\n"
                                f"💵 <b>Preço:</b> R$ {preco_alt:.2f}\n\n"
                                f"👉 <a href='{link}'>🛒 COMPRAR NO SKYSCANNER</a>"
                            )
                            print(f"      🎯 BINGO (ALT-SKIP)! Rota via {alternativo} por R$ {preco_alt}!")
                        elif skip_alternativa == "nao" or not contem_destino:
                            melhor_preco_absoluto = preco_alt
                            mensagem_campea = (
                                f"🏆🚌 <b>MELHOR OFERTA - ALTERNATIVA REGULAR!</b>\n\n"
                                f"✈️ <b>Voo:</b> {origem} ➡️ {alternativo} (Termine via terra até {destino})\n"
                                f"📅 <b>Data:</b> {data_str}\n"
                                f"🔄 <i>{texto_flex}</i>\n"
                                f"🎯 <b>Alvo:</b> R$ {preco_alvo_float:.2f} / <b>Margem:</b> R$ {teto_maximo:.2f}\n"
                                f"💵 <b>Preço:</b> R$ {preco_alt:.2f}\n\n"
                                f"👉 <a href='{link}'>🛒 COMPRAR NO SKYSCANNER</a>"
                            )
                            print(f"      🎯 BINGO (ALT)! Rota até {alternativo} por R$ {preco_alt}!")
                    break

        time.sleep(1.5)

    return tokens_gastos, melhor_preco_absoluto, mensagem_campea


def executar_varredura():
    tokens_rapidapi_gastos = 0
    cache_tp_ciclo = {}

    try:
        conn = psycopg2.connect(DATABASE_URL)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT chat_id, origem, destino, alternativo, max_paradas, skip_principal, paradas_principal, skip_alternativa, data_partida, datas_flexiveis, dias_antes, dias_depois, preco_alvo, margem, alerta_madrugada, telefone, id, ultimo_preco_encontrado FROM radares"
        )
        radares = cursor.fetchall()
    except Exception as e:
        print(f"❌ Erro de ligação ao Neon: {e}")
        return 0

    print("\n========================================================")
    modo = "HÍBRIDO (Travelpayouts + RapidAPI)" if TRAVELPAYOUTS_TOKEN else "LEGADO (Somente RapidAPI)"
    print(f"🚀 [{datetime.now().strftime('%H:%M:%S')}] A iniciar varredura [{modo}] em {len(radares)} radar(es) ativo(s)...")
    print("========================================================")

    hoje = datetime.now().date()

    for (
        chat_id,
        origem,
        destino,
        alternativo,
        max_paradas,
        skip_principal,
        paradas_principal,
        skip_alternativa,
        data_partida,
        datas_flexiveis,
        dias_antes,
        dias_depois,
        preco_alvo,
        margem,
        alerta_madrugada,
        telefone,
        radar_id,
        ultimo_preco,
    ) in radares:
        teto_maximo = float(preco_alvo) * (1 + (float(margem) / 100))
        preco_alvo_float = float(preco_alvo)
        data_base_obj = datetime.strptime(data_partida, "%Y-%m-%d")
        datas_para_pesquisar = []

        print(f"\n📡 [RADAR #{radar_id}] Rota: {origem} ➡️ {destino} | Alvo Tolerância: R$ {teto_maximo:.2f}")

        if datas_flexiveis:
            d_antes = int(dias_antes or 0)
            d_depois = int(dias_depois or 0)
            print(f"   🔄 Flexibilidade Ativa: Analisando do dia -{d_antes} até +{d_depois}")
            for i in range(-d_antes, d_depois + 1):
                datas_para_pesquisar.append(data_base_obj + timedelta(days=i))
        else:
            datas_para_pesquisar.append(data_base_obj)

        datas_para_pesquisar = [d for d in datas_para_pesquisar if d.date() >= hoje]
        if not datas_para_pesquisar:
            print(f"   ⏭️ Todas as datas do Radar #{radar_id} já passaram. Pulando.")
            continue

        if TRAVELPAYOUTS_TOKEN:
            gastos, melhor_preco_absoluto, mensagem_campea = _processar_radar_hibrido(
                origem,
                destino,
                alternativo,
                max_paradas,
                skip_principal,
                paradas_principal,
                skip_alternativa,
                data_base_obj,
                datas_para_pesquisar,
                preco_alvo_float,
                teto_maximo,
                cache_tp_ciclo,
            )
        else:
            gastos, melhor_preco_absoluto, mensagem_campea = _processar_radar_legado(
                origem,
                destino,
                alternativo,
                max_paradas,
                skip_principal,
                paradas_principal,
                skip_alternativa,
                data_base_obj,
                datas_para_pesquisar,
                preco_alvo_float,
                teto_maximo,
            )

        tokens_rapidapi_gastos += gastos

        if mensagem_campea:
            if ultimo_preco is not None and melhor_preco_absoluto >= float(ultimo_preco):
                print(f"\n   🤫 Radar #{radar_id}: O preço (R$ {melhor_preco_absoluto:.2f}) não caiu desde o último alerta (R$ {float(ultimo_preco):.2f}). Ignorando spam.")
            else:
                print(f"\n   🚨 Disparando os alertas de pechincha para o Radar #{radar_id}...")
                enviar_alerta_telegram(chat_id, mensagem_campea)
                if alerta_madrugada == "ligacao" and telefone:
                    disparar_ligacao_twilio(telefone)

                try:
                    cursor.execute("UPDATE radares SET ultimo_preco_encontrado = %s WHERE id = %s", (melhor_preco_absoluto, radar_id))
                    conn.commit()
                    print(f"   🧠 Memória atualizada: Novo piso de preço gravado com sucesso (R$ {melhor_preco_absoluto:.2f}).")
                except Exception as e:
                    print(f"   ❌ Erro ao gravar memória no banco: {e}")
        else:
            print(f"\n   😴 Radar #{radar_id} concluído. Nenhuma oferta atingiu o orçamento estipulado.")

    cursor.close()
    conn.close()
    print(f"\n🛑 Fim do ciclo. Tokens RapidAPI consumidos: {tokens_rapidapi_gastos}")
    return tokens_rapidapi_gastos


if __name__ == "__main__":
    while True:
        reqs_rapidapi = executar_varredura()
        tempo_espera = calcular_espera_segundos(reqs_rapidapi)
        motivo = (
            "intervalo grátis de calendário (1h)"
            if reqs_rapidapi == 0 or rapidapi_quota["remaining"] == 0
            else "gestão automática de créditos RapidAPI"
        )
        print(f"⏳ A aguardar {int(tempo_espera / 60)} minutos até ao próximo ciclo ({motivo})...")
        time.sleep(tempo_espera)
