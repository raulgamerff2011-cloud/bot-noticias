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


def main():
    """Una pasada: GitHub Actions la ejecuta cada 5 minutos."""
    estado = cargar()
    actualizar_calendario(estado)
    try:
        atender_comandos(estado)
    except Exception as e:
        print("Error en comandos:", e)
    ahora = datetime.now(timezone.utc)
    for hora, eventos in agrupar(estado["cal"]).items():
        clave = hora.isoformat()
        faltan = hora - ahora
        if clave in estado["enviados"] or not (timedelta(0) < faltan <= timedelta(minutes=AVISO_MIN)):
            continue
        sesgo = signo(sum(sesgo_evento(e) for e in eventos))
        tecnicos = {}
        for _, simbolo, _ in ACTIVOS:
            try:
                tecnicos[simbolo] = tecnico(simbolo)
            except Exception:
                pass
        lista = veredictos(sesgo, tecnicos)
        minutos = max(1, round(faltan.total_seconds() / 60))
        enviar(construir_mensaje(eventos, sesgo, lista, estado, minutos))
        estado["enviados"].append(clave)
        estado["pendientes"].append({"ts": hora.timestamp(), "lista": lista})
    medir_pendientes(estado)
    estado["enviados"] = estado["enviados"][-200:]
    guardar(estado)


if __name__ == "__main__":
    main()
