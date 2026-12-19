"""Bot de Telegram: avisa 5 minutos antes de noticias de alto impacto del USD,
da un veredicto por activo y lleva su propio registro de aciertos a 60 min."""
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import requests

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
VIGILAR = [("Oro", "GC=F"), ("EURUSD", "EURUSD=X"), ("USDJPY", "JPY=X"),
           ("USDCAD", "CAD=X"), ("Petróleo WTI", "CL=F")]
CIERRE_DIA_UTC = 22          # el día abre a las 22:00 UTC (17:00 Nueva York en invierno)
MAX_NIV = {"H4": 2, "D1": 1, "M15": 2}
PIV, TOL, LOOKBACK = 3, 0.25, 60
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


def calcular_marcas(data):
    altos, bajos, reb_alt, reb_baj, m15, marcas = [], [], [], [], [], []
    marcos = {n: {"s": s, "id": None, "h": 0, "l": 0, "n": 0}
              for n, s in (("H4", 4 * 3600), ("D1", 86400), ("M15", 900))}
    dirn, tl = 0, None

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
        origenes = []
        for v in list(lista):
            if (k["h"] > v["p"]) if es_alto else (k["l"] < v["p"]):
                if v["o"] not in origenes:
                    origenes.append(v["o"])
                lista.remove(v)
        return " + ".join(origenes)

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

        oa, ob = barrer(True, k), barrer(False, k)
        if oa:
            marcas.append({"t": k["t"], "tipo": "barrido", "lado": "alto", "origen": oa, "p": k["h"]})
        if ob:
            marcas.append({"t": k["t"], "tipo": "barrido", "lado": "bajo", "origen": ob, "p": k["l"]})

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


def texto_marca(nombre, m):
    if m["tipo"] == "barrido":
        if m["lado"] == "alto":
            return (f"🎯 BARRIDO DE {m['origen']} · {nombre}\n"
                    f"🔴 Barrió los máximos en {m['p']:.5g} → posible BAJA\n"
                    "⏳ Espero la ruptura de la tendencia (cierre con cuerpo)\n"
                    "⚡ Es mi lectura · respeta tu SL")
        return (f"🎯 BARRIDO DE {m['origen']} · {nombre}\n"
                f"🟢 Barrió los mínimos en {m['p']:.5g} → posible SUBE\n"
                "⏳ Espero la ruptura de la tendencia (cierre con cuerpo)\n"
                "⚡ Es mi lectura · respeta tu SL")
    if m["dir"] == -1:
        return (f"✅ RUPTURA a la baja · {nombre}\n🔴 Cerró por debajo de la tendencia en {m['p']:.5g} "
                "→ confirma BAJA en M5\n⚡ Es mi lectura · respeta tu SL")
    return (f"✅ RUPTURA al alza · {nombre}\n🟢 Cerró por encima de la tendencia en {m['p']:.5g} "
            "→ confirma SUBE en M5\n⚡ Es mi lectura · respeta tu SL")


def vigilar_mercado(estado):
    vistos = estado.setdefault("marcas", [])
    precios = {}
    for nombre, simbolo in VIGILAR:
        try:
            datos = serie_ohlc(simbolo)
            precios[simbolo] = datos[-1]["c"]
            marcas = calcular_marcas(datos)
        except Exception as e:
            print("Sin datos de", nombre, e)
            continue
        for m in marcas:
            clave = f"{simbolo}:{m['t']}:{m['tipo']}"
            if clave in vistos or m["t"] < time.time() - VENTANA_MIN * 60:
                continue
            enviar(texto_marca(nombre, m))
            vistos.append(clave)
    estado["marcas"] = vistos[-300:]
    return precios


# ---------- Cerca del máximo/mínimo semanal y mensual ----------
CERCA_PCT = 0.15     # "cerca" = a menos de este % del nivel
ENFRIAR_H = 6        # horas antes de volver a avisar del mismo nivel


def barras(simbolo, intervalo, rango):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{simbolo}"
    r = requests.get(url, params={"interval": intervalo, "range": rango}, headers=UA, timeout=15)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    return [(t, h, l) for t, h, l in zip(res["timestamp"], q["high"], q["low"])
            if h is not None and l is not None]


def periodo_id(ts, tipo):
    d = datetime.fromtimestamp(ts + 12 * 3600, timezone.utc)
    if tipo == "sem":
        a, sem, _ = d.isocalendar()
        return a * 100 + sem
    return d.year * 12 + d.month


def ultima_cerrada(lista, tipo):
    """Última vela de un periodo anterior al actual (descarta la que está en formación)."""
    actual = periodo_id(time.time(), tipo)
    previas = [b for b in lista if periodo_id(b[0], tipo) < actual]
    return {"h": previas[-1][1], "l": previas[-1][2]} if previas else None


def mes_en_curso(simbolo):
    """Máximo y mínimo de lo que va del mes (la vela mensual en formación)."""
    actual = periodo_id(time.time(), "mes")
    dias = [x for x in barras(simbolo, "1d", "2mo") if periodo_id(x[0], "mes") == actual]
    return {"h": max(x[1] for x in dias), "l": min(x[2] for x in dias)} if dias else None


def vigilar_niveles(estado, precios):
    niveles = estado.setdefault("niveles", {})
    cerca = estado.setdefault("cerca", {})
    for nombre, simbolo in VIGILAR:
        precio = precios.get(simbolo)
        if precio is None:
            continue
        niv = niveles.setdefault(simbolo, {"ts": 0, "ts_mes": 0})
        if time.time() - niv["ts"] > 6 * 3600:          # semana cerrada: casi no cambia
            try:
                niv["sem"] = ultima_cerrada(barras(simbolo, "1wk", "6mo"), "sem")
                niv["mes_ant"] = ultima_cerrada(barras(simbolo, "1mo", "1y"), "mes")
                niv["ts"] = time.time()
            except Exception as e:
                print("Sin niveles semanal/mensual cerrado de", nombre, e)
        if time.time() - niv.get("ts_mes", 0) > 3600:    # mes en curso: cambia cada día
            try:
                niv["mes"] = mes_en_curso(simbolo)
                niv["ts_mes"] = time.time()
            except Exception as e:
                print("Sin nivel mensual de", nombre, e)
        revisar = []
        if niv.get("sem"):
            revisar.append(("sem", "SEMANAL", "de la última vela semanal cerrada", niv["sem"]))
        if niv.get("mes_ant"):
            revisar.append(("mesant", "MENSUAL ANTERIOR", "de la vela mensual cerrada", niv["mes_ant"]))
        if niv.get("mes"):
            # con el precio actual por si ya superó lo guardado
            m = {"h": max(niv["mes"]["h"], precio), "l": min(niv["mes"]["l"], precio)}
            revisar.append(("mes", "MENSUAL EN CURSO", "de la vela mensual en curso", m))
        for per, etiqueta, detalle, vela in revisar:
            for lado, valor, texto in (("h", vela["h"], "MÁXIMO"), ("l", vela["l"], "MÍNIMO")):
                dist = abs(precio - valor) / precio * 100
                # el mes en curso cambia de valor: se identifica por el mes, no por el precio
                ident = periodo_id(time.time(), "mes") if per == "mes" else f"{valor:.6g}"
                clave = f"{simbolo}:{per}:{lado}:{ident}"
                if dist > CERCA_PCT or time.time() - cer
