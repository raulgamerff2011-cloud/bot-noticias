"""Bot de Telegram: avisa 5 minutos antes de noticias de alto impacto del USD,
da un veredicto por activo y lleva su propio registro de aciertos a 60 min."""
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import requests
from concurrent.futures import ThreadPoolExecutor

TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
AVISO_MIN = 7            # avisa si faltan hasta estos minutos (GitHub puede atrasarse unos minutos)
EVALUAR_MIN = 60         # minutos después para medir si acertó
ARCHIVO = "estado.json"
UA = {"User-Agent": "Mozilla/5.0"}

CALENDARIO = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

# nombre, símbolo de Yahoo, relación con el dólar (-1: sube cuando el USD baja; 1: al revés)
ACTIVOS = [
    ("Oro", "GC=F", -1), ("Plata", "SI=F", -1), ("EURUSD", "EURUSD=X", -1),
    ("GBPUSD", "GBPUSD=X", -1), ("USDJPY", "JPY=X", 1), ("Dow", "^DJI", -1),
    ("Nasdaq", "^IXIC", -1), ("SP500", "^GSPC", -1), ("BTC", "BTC-USD", -1),
    ("ETH", "ETH-USD", -1),
]

# En estos datos, un número MÁS ALTO es malo para el dólar
INVERTIDOS = ("unemployment rate", "unemployment claims", "jobless claims",
              "initial claims", "continuing claims")


def numero(texto):
    """'0.3%' -> 0.3 ; '-92K' -> -92000 ; '' -> None"""
    if not texto:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", texto.replace(",", ""))
    if not m:
        return None
    v = float(m.group())
    t = texto.upper()
    if "K" in t:
        v *= 1e3
    elif "M" in t:
        v *= 1e6
    elif "B" in t:
        v *= 1e9
    return v


def sesgo_evento(ev):
    """+1 USD fuerte, -1 USD débil, 0 neutro/sin datos."""
    pron, ant = numero(ev.get("forecast")), numero(ev.get("previous"))
    if pron is None or ant is None or pron == ant:
        return 0
    s = 1 if pron > ant else -1
    if any(k in ev["title"].lower() for k in INVERTIDOS):
        s = -s
    return s


def signo(x, umbral=0.0):
    return 1 if x > umbral else -1 if x < -umbral else 0


# ---------- Precios ----------
def serie(simbolo):
    """Velas de 5 min del último día: [(timestamp, cierre), ...]"""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{simbolo}"
    r = requests.get(url, params={"interval": "5m", "range": "1d"}, headers=UA, timeout=15)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    cierres = res["indicators"]["quote"][0]["close"]
    return [(t, c) for t, c in zip(res["timestamp"], cierres) if c is not None]


def precio_en(datos, ts):
    previos = [c for t, c in datos if t <= ts]
    return previos[-1] if previos else None


def tecnico(simbolo):
    """Devuelve (signo tendencia 24 h, signo última hora)."""
    d = serie(simbolo)
    if len(d) < 14:
        return 0, 0
    return signo(d[-1][1] / d[0][1] - 1, 0.0005), signo(d[-1][1] / d[-13][1] - 1, 0.0002)


# ---------- Estado ----------
def cargar():
    if os.path.exists(ARCHIVO):
        with open(ARCHIVO, encoding="utf-8") as f:
            return json.load(f)
    return {"enviados": [], "pendientes": [], "aciertos": 0, "total": 0, "cal": [], "cal_ts": 0, "offset": 0, "menu": False}


def guardar(estado):
    with open(ARCHIVO, "w", encoding="utf-8") as f:
        json.dump(estado, f, ensure_ascii=False)


# ---------- Veredicto y mensaje ----------
def veredictos(sesgo, tecnicos):
    out = []
    for nombre, simbolo, rel in ACTIVOS:
        fund = sesgo * rel  # USD débil (-1) y activo con rel -1 -> sube (+1)
        t24, t1h = tecnicos.get(simbolo, (0, 0))
        puntos = fund + 0.5 * t24 + 0.5 * t1h
        out.append((nombre, simbolo, signo(puntos)))
    return out


def construir_mensaje(eventos, sesgo, lista, estado, minutos):
    titulos = " · ".join(e["title"] for e in eventos)
    lineas = [f"🎯📰 EN {minutos} MIN SALE · 🇺🇸 {titulos}"]
    for nombre, _, v in lista:
        icono, texto = ("🟢", "SUBE") if v > 0 else ("🔴", "BAJA") if v < 0 else ("⚪", "NEUTRO")
        lineas.append(f"{icono} {nombre}: {texto}")
    datos = []
    for e in eventos[:3]:
        if numero(e.get("forecast")) is not None and numero(e.get("previous")) is not None:
            datos.append(f"{e['title']}: pronóstico {e['forecast']} vs anterior {e['previous']}")
    esperado = "USD fuerte" if sesgo > 0 else "USD débil" if sesgo < 0 else "USD sin sesgo claro"
    lineas.append("🧠 Por qué: " + (" · ".join(datos) if datos else "sin pronóstico") +
                  f" → se espera {esperado} · técnico: tendencia de 24 h + última hora de cada activo")
    if estado["total"]:
        pct = round(100 * estado["aciertos"] / estado["total"])
        lineas.append(f"📊 Mis veredictos acertaron {estado['aciertos']}/{estado['total']} "
                      f"({pct}%) a los {EVALUAR_MIN} min")
    else:
        lineas.append("📊 Aún no tengo veredictos medidos")
    lineas.append("⚡ Es mi lectura · respeta tu SL · los primeros minutos hay mechas y spread alto")
    return "\n".join(lineas)


def enviar(texto):
    r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                      json={"chat_id": CHAT_ID, "text": texto}, timeout=15)
    r.raise_for_status()


# ---------- Calendario ----------
def agrupar(lista):
    grupos = {}
    for e in lista:
        if e.get("country") == "USD" and e.get("impact") == "High":
            hora = datetime.fromisoformat(e["date"]).astimezone(timezone.utc)
            grupos.setdefault(hora, []).append(e)
    return grupos


def actualizar_calendario(estado):
    """Descarga el calendario como mucho cada hora; si falla, usa el guardado."""
    if time.time() - estado.get("cal_ts", 0) < 3600 and estado.get("cal"):
        return
    try:
        r = requests.get(CALENDARIO, headers=UA, timeout=20)
        r.raise_for_status()
        estado["cal"], estado["cal_ts"] = r.json(), time.time()
    except Exception as e:
        print("No pude actualizar el calendario:", e)


def medir_pendientes(estado):
    ahora = time.time()
    quedan = []
    for p in estado["pendientes"]:
        if ahora < p["ts"] + EVALUAR_MIN * 60:
            quedan.append(p)
            continue
        if ahora > p["ts"] + 3 * 3600:
            continue  # demasiado viejo para medirlo con datos de 1 día
        for nombre, simbolo, v in p["lista"]:
            if v == 0:
                continue
            try:
                d = serie(simbolo)
                antes, despues = precio_en(d, p["ts"]), precio_en(d, p["ts"] + EVALUAR_MIN * 60)
            except Exception:
                continue
            if antes is None or despues is None or despues == antes:
                continue
            estado["total"] += 1
            if signo(despues - antes) == v:
                estado["aciertos"] += 1
    estado["pendientes"] = quedan



# ---------- Comandos ----------
ZONA = -5  # tu hora local respecto a UTC (Perú/Colombia)
DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]
COMANDOS = [("estado", "Mis aciertos a 60 min"), ("proximas", "Próximas noticias del USD"),
            ("ayuda", "Qué puedo hacer")]


def api(metodo, **datos):
    r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{metodo}", json=datos, timeout=20)
    r.raise_for_status()
    return r.json()


def texto_estado(estado):
    if not estado["total"]:
        return "📊 Aún no tengo veredictos medidos."
    pct = round(100 * estado["aciertos"] / estado["total"])
    return f"📊 Mis veredictos acertaron {estado['aciertos']}/{estado['total']} ({pct}%) a los {EVALUAR_MIN} min"


def texto_proximas(estado):
    ahora = datetime.now(timezone.utc)
    futuras = sorted(h for h in agrupar(estado["cal"]) if h > ahora)[:5]
    if not futuras:
        return "No veo noticias de alto impacto del USD pendientes esta semana."
    grupos = agrupar(estado["cal"])
    lineas = ["📅 Próximas noticias del USD (hora local):"]
    for h in futuras:
        local = h + timedelta(hours=ZONA)
        titulos = " · ".join(e["title"] for e in grupos[h])
        lineas.append(f"{DIAS[local.weekday()]} {local:%d/%m %H:%M} · {titulos}")
    return "\n".join(lineas)


def atender_comandos(estado):
    if not estado.get("menu"):
        api("setMyCommands", commands=[{"command": c, "description": d} for c, d in COMANDOS])
        estado["menu"] = True
    for u in api("getUpdates", offset=estado.get("offset", 0), timeout=0)["result"]:
        estado["offset"] = u["update_id"] + 1
        m = u.get("message") or {}
        if str(m.get("chat", {}).get("id")) != str(CHAT_ID):
            continue  # solo te hace caso a ti
        cmd = (m.get("text") or "").split()[0].split("@")[0].lower() if m.get("text") else ""
        if cmd in ("/start", "/ayuda"):
            enviar("👋 Te aviso antes de las noticias de alto impacto del USD.\n"
                   "/estado · mis aciertos\n/proximas · próximas noticias\n"
                   "Contesto comandos cada ~5 min.")
        elif cmd == "/estado":
            enviar(texto_estado(estado))
        elif cmd == "/proximas":
            enviar(texto_proximas(estado))


# ---------- Barridos y rupturas (tu estrategia) ----------
PARES_FOREX = [
    "EURUSD", "GBPUSD", "AUDUSD", "NZDUSD", "USDJPY", "USDCAD", "USDCHF",
    "EURGBP", "EURJPY", "EURCHF", "EURAUD", "EURNZD", "EURCAD",
    "GBPJPY", "GBPCHF", "GBPAUD", "GBPNZD", "GBPCAD",
    "AUDJPY", "AUDCHF", "AUDNZD", "AUDCAD",
    "NZDJPY", "NZDCHF", "NZDCAD", "CADJPY", "CADCHF", "CHFJPY",
]


def simbolo_yahoo(par):
    # Yahoo escribe los pares con USD primero sin el "USD": USDJPY -> JPY=X
    return (par[3:] if par.startswith("USD") else par) + "=X"


VIGILAR = ([(p, simbolo_yahoo(p)) for p in PARES_FOREX] +
           [("Oro", "GC=F"), ("Petróleo WTI", "CL=F"), ("BTC", "BTC-USD"), ("ETH", "ETH-USD"),
            ("Nasdaq", "^IXIC"), ("SP500", "^GSPC"), ("Dow", "^DJI")])
CIERRE_DIA_UTC = 22          # el día abre a las 22:00 UTC (17:00 Nueva York en invierno)
MAX_NIV = {"H4": 2, "D1": 1, "M15": 2}
PIV, TOL, LOOKBACK = 3, 0.25, 60
MECHA_MIN = 0.5      # la mecha debe ser al menos esta parte de la vela para contar como rechazo
TOL_RECHAZO = 0.05   # % de distancia al nivel para el rechazo sin barrido
VENTANA_MIN = 20             # solo avisa de lo ocurrido en los últimos minutos


def serie_ohlc(simbolo):
    """Velas M5 de 5 días ya cerradas."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{simbolo}"
    r = requests.get(url, params={"interval": "5m", "range": "5d"}, headers=UA, timeout=15)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    velas = []
    for t, o, h, l, c in zip(res["timestamp"], q["open"], q["high"], q["low"], q["close"]):
        if None not in (o, h, l, c) and t + 300 <= time.time():
            velas.append({"t": t, "o": o, "h": h, "l": l, "c": c})
    return velas


def historicos(estado, simbolo):
    """Máximos y mínimos de velas mensuales de los últimos 10 años que nadie ha superado desde entonces."""
    cache = estado.setdefault("hist", {})
    h = cache.get(simbolo)
    if h and time.time() - h["ts"] < 7 * 86400:
        return h["niv"]
    try:
        bars = barras(simbolo, "1mo", "10y")
    except Exception as e:
        print("Sin historia de", simbolo, e)
        return h["niv"] if h else []
    actual = periodo_id(time.time(), "mes")
    mayor = max([b[1] for b in bars if periodo_id(b[0], "mes") >= actual], default=float("-inf"))
    menor = min([b[2] for b in bars if periodo_id(b[0], "mes") >= actual], default=float("inf"))
    niv = []
    for t, hi, lo in reversed([b for b in bars if periodo_id(b[0], "mes") < actual]):
        if hi > mayor:
            niv.append({"p": hi, "alto": True, "t": int(t)})
        if lo < menor:
            niv.append({"p": lo, "alto": False, "t": int(t)})
        mayor, menor = max(mayor, hi), min(menor, lo)
    cache[simbolo] = {"ts": time.time(), "niv": niv}
    return niv


def _bajar(par):
    try:
        return par[1], serie_ohlc(par[1])
    except Exception as e:
        return par[1], e


def calcular_marcas(data, historicos=()):
    altos, bajos, reb_alt, reb_baj, m15, marcas = [], [], [], [], [], []
    marcos = {n: {"s": s, "id": None, "h": 0, "l": 0, "n": 0}
              for n, s in (("H4", 4 * 3600), ("D1", 86400), ("M15", 900))}
    dirn, tl = 0, None
    for hs in historicos:
        (altos if hs["alto"] else bajos).append({"p": hs["p"], "o": "10A", "t": hs["t"]})

    def avanzar(m, k):
        ident = (k["t"] - CIERRE_DIA_UTC * 3600) // m["s"]
        if ident != m["id"]:
            cerrada = {"h": m["h"], "l": m["l"]} if m["n"] > 1 else None
            m["id"], m["h"], m["l"] = ident, k["h"], k["l"]
            m["n"] += 1
            return cerrada
        m["h"], m["l"] = max(m["h"], k["h"]), min(m["l"], k["l"])
        return None

    def agregar(es_alto, p, o, i):
        lista = altos if es_alto else bajos
        lista.append({"p": p, "o": o})
        mismos = [v for v in lista if v["o"] == o]
        if len(mismos) > MAX_NIV[o]:
            lista.remove(mismos[0])

    def rebote(es_alto, p, tol, i):
        previos = reb_alt if es_alto else reb_baj
        j = next((n for n, x in enumerate(previos) if abs(x - p) <= tol), None)
        if j is not None:
            otro = previos.pop(j)
            agregar(es_alto, max(p, otro) if es_alto else min(p, otro), "M15", i)
        else:
            previos.append(p)
            if len(previos) > 30:
                previos.pop(0)

    def revisar_m15(i):
        c = len(m15) - 1 - PIV
        if c < PIV or len(m15) < 15:
            return
        atr = sum(max(m15[j]["h"] - m15[j]["l"], abs(m15[j]["h"] - m15[j - 1]["c"]),
                      abs(m15[j]["l"] - m15[j - 1]["c"])) for j in range(len(m15) - 14, len(m15))) / 14
        techo = all(m15[j]["h"] < m15[c]["h"] for j in range(c - PIV, c + PIV + 1) if j != c)
        suelo = all(m15[j]["l"] > m15[c]["l"] for j in range(c - PIV, c + PIV + 1) if j != c)
        if techo:
            rebote(True, m15[c]["h"], atr * TOL, i)
        if suelo:
            rebote(False, m15[c]["l"], atr * TOL, i)

    def barrer(es_alto, k):
        lista = altos if es_alto else bajos
        origenes, notas, rechazo = [], [], False
        rango = k["h"] - k["l"]
        mecha = (k["h"] - max(k["o"], k["c"])) if es_alto else (min(k["o"], k["c"]) - k["l"])
        for v in list(lista):
            if (k["h"] > v["p"]) if es_alto else (k["l"] < v["p"]):
                if v["o"] not in origenes:
                    origenes.append(v["o"])
                if v["o"] == "10A":
                    notas.append({"p": v["p"], "t": v["t"]})
                vuelve = (k["c"] < v["p"]) if es_alto else (k["c"] > v["p"])
                if vuelve and rango > 0 and mecha / rango >= MECHA_MIN:
                    rechazo = True
                lista.remove(v)
        return " + ".join(origenes), notas, rechazo

    def rechazos(es_alto, k, i):
        """Toca un nivel sin superarlo y la vela deja una mecha larga."""
        lista = altos if es_alto else bajos
        rango = k["h"] - k["l"]
        if rango <= 0:
            return None
        mecha = (k["h"] - max(k["o"], k["c"])) if es_alto else (min(k["o"], k["c"]) - k["l"])
        if mecha / rango < MECHA_MIN:
            return None
        origenes, notas = [], []
        for v in lista:
            falta = (v["p"] - k["h"]) if es_alto else (k["l"] - v["p"])
            if 0 <= falta <= v["p"] * TOL_RECHAZO / 100 and i - v.get("rec", -99) >= 12:
                v["rec"] = i
                if v["o"] not in origenes:
                    origenes.append(v["o"])
                if v["o"] == "10A":
                    notas.append({"p": v["p"], "t": v["t"]})
        if not origenes:
            return None
        return {"t": k["t"], "tipo": "rechazo", "lado": "alto" if es_alto else "bajo",
                "origen": " + ".join(origenes), "p": k["h"] if es_alto else k["l"], "notas": notas}

    def trazar(lado, i):
        precio = (lambda j: data[j]["l"]) if lado == -1 else (lambda j: data[j]["h"])
        i0 = max(0, i - LOOKBACK + 1)
        for j in range(i0 + 1, i + 1):
            if (precio(j) < precio(i0)) if lado == -1 else (precio(j) > precio(i0)):
                i0 = j
        m = None
        for j in range(i0 + 3, i - 2):
            sl = (precio(j) - precio(i0)) / (j - i0)
            if (sl > 0) if lado == -1 else (sl < 0):
                m = sl if m is None else (min(m, sl) if lado == -1 else max(m, sl))
        if m is None:
            return None
        return {"x1": i0, "y1": precio(i0), "m": m}

    for i, k in enumerate(data):
        h4 = avanzar(marcos["H4"], k)
        if h4:
            agregar(True, h4["h"], "H4", i)
            agregar(False, h4["l"], "H4", i)
        d1 = avanzar(marcos["D1"], k)
        if d1:
            agregar(True, d1["h"], "D1", i)
            agregar(False, d1["l"], "D1", i)

        antes = marcos["M15"]["id"]
        avanzar(marcos["M15"], k)
        if antes != marcos["M15"]["id"]:
            if antes is not None:
                revisar_m15(i)
            m15.append({"h": k["h"], "l": k["l"], "c": k["c"]})
        else:
            m15[-1].update(h=marcos["M15"]["h"], l=marcos["M15"]["l"], c=k["c"])

        reb_alt[:] = [p for p in reb_alt if k["h"] <= p]
        reb_baj[:] = [p for p in reb_baj if k["l"] >= p]

        (oa, na, ra), (ob, nb, rb) = barrer(True, k), barrer(False, k)
        if oa:
            marcas.append({"t": k["t"], "tipo": "barrido", "lado": "alto", "origen": oa, "p": k["h"],
                           "notas": na, "rechazo": ra})
        if ob:
            marcas.append({"t": k["t"], "tipo": "barrido", "lado": "bajo", "origen": ob, "p": k["l"],
                           "notas": nb, "rechazo": rb})
        for es_alto in (True, False):
            r = rechazos(es_alto, k, i)
            if r:
                marcas.append(r)

        nuevo = -1 if (oa and not ob) else 1 if (ob and not oa) else 0
        if nuevo != 0 and nuevo != dirn:
            t = trazar(nuevo, i)
            if t:
                dirn, tl = nuevo, t

        if dirn != 0:
            valor = tl["y1"] + tl["m"] * (i - tl["x1"])
            if (k["c"] < valor) if dirn == -1 else (k["c"] > valor):
                marcas.append({"t": k["t"], "tipo": "ruptura", "dir": dirn, "p": k["c"]})
                dirn = 0
            else:
                mecha = k["l"] if dirn == -1 else k["h"]
                if (mecha < valor) if dirn == -1 else (mecha > valor):
                    tl["m"] = (mecha - tl["y1"]) / (i - tl["x1"])
    return marcas


MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


def linea_historica(m):
    out = []
    for n in m.get("notas", []):
        d = datetime.fromtimestamp(n["t"], timezone.utc)
        anios = (time.time() - n["t"]) / (365.25 * 86400)
        que = "máximo" if m["lado"] == "alto" else "mínimo"
        out.append(f"📜 Coincide con el {que} de {MESES[d.month - 1]} {d.year} "
                   f"(hace {anios:.1f} años) en {n['p']:.5g}")
    return "\n".join(out)


def estrellas(m):
    puntos = len(m["origen"].split(" + ")) + (1 if (m.get("rechazo") or m["tipo"] == "rechazo") else 0)
    return "⭐" * min(puntos, 5)


def texto_marca(nombre, m):
    if m["tipo"] == "rechazo":
        arriba = m["lado"] == "alto"
        lineas = [f"🛡️ RECHAZO EN {m['origen']} · {nombre}",
                  (f"🔴 Tocó el máximo en {m['p']:.5g} sin superarlo y dejó mecha larga → posible BAJA" if arriba else
                   f"🟢 Tocó el mínimo en {m['p']:.5g} sin superarlo y dejó mecha larga → posible SUBE")]
        if m.get("notas"):
            lineas.append(linea_historica(m))
        lineas += [f"Confluencia: {estrellas(m)}", "⚡ Es mi lectura · respeta tu SL"]
        return "\n".join(lineas).replace("10A", "10 AÑOS")
    base = _texto_marca(nombre, m).replace("10A", "10 AÑOS")
    if m["tipo"] != "barrido":
        ret
