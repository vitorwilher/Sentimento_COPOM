"""Índice público do Monitor do Tom: monta o JSON e publica com trava.

Destino: gs://am-social-assets/copom/tom/indice.json
URL pública: https://storage.googleapis.com/am-social-assets/copom/tom/indice.json

Regras:
- Só entram notas da régua única (`regua3d.REGUA_ID`) feitas pelo modelo de
  VERSÃO FIXA de cada provedor (`regua3d.MODELOS_FIXOS`). Nota de outro id
  (ex.: Gemini "latest") fica fora até ser repontuada.
- Reunião só entra com pelo menos `MIN_MODELOS` provedores válidos.
- Índice principal = balanço de riscos (média dos modelos válidos) e o z-score
  dele contra o histórico publicado.
- TRAVA por número de reunião, conferida contra o JSON já publicado:
    1. nenhuma reunião publicada pode sumir;
    2. as notas de uma reunião publicada não mudam (o z-score pode mudar,
       porque a média e o desvio do histórico andam a cada ata nova);
    3. só se publica se houver reunião NOVA (maior que a última publicada).
  `forcar=True` libera 2 e 3 (uso: trocar de régua ou de modelo, com
  repontuação completa). A regra 1 nunca é liberada.
- Por padrão NÃO publica: grava `indice_publico.json` local para conferência.
"""

from __future__ import annotations

import json
import os
import statistics
from datetime import datetime, timezone
from pathlib import Path

import requests

from index import selic
from scoring import regua3d

BUCKET = "am-social-assets"
OBJETO = "copom/tom/indice.json"
URL_PUBLICA = f"https://storage.googleapis.com/{BUCKET}/{OBJETO}"
LOCAL = regua3d.ROOT / "indice_publico.json"
MIN_MODELOS = 2

AVISO = ("Mede o tom da ata, não prevê a Selic. O balanço de riscos é a única "
         "dimensão com poder preditivo medido (regra de Taylor, 48 reuniões).")


def montar(registros: list[dict] | None = None,
           agora: datetime | None = None) -> dict:
    """Monta o índice a partir do cache de notas da régua única."""
    registros = regua3d.carregar_scores() if registros is None else registros
    validos = [r for r in registros
               if r.get("regua") == regua3d.REGUA_ID
               and r.get("modelo") == regua3d.MODELOS_FIXOS.get(r["provedor"])]
    # Uma nota por provedor × reunião (a mais recente, se houver repontuação).
    ultimo: dict[tuple[str, int], dict] = {}
    for r in sorted(validos, key=lambda r: r.get("pontuado_em") or ""):
        ultimo[(r["provedor"], int(r["nro_reuniao"]))] = r

    por_reuniao: dict[int, list[dict]] = {}
    for (_, nro), r in ultimo.items():
        por_reuniao.setdefault(nro, []).append(r)

    reunioes = []
    for nro in sorted(por_reuniao):
        notas = sorted(por_reuniao[nro], key=lambda r: r["provedor"])
        if len(notas) < MIN_MODELOS:
            continue
        tom = {d: round(statistics.fmean(r[d] for r in notas), 4)
               for d in regua3d.DIMENSOES}
        riscos = [r["balanco_riscos_inflacao"] for r in notas]
        data = notas[0]["data"]
        reunioes.append({
            "reuniao": nro,
            "data_reuniao": data,
            "selic_variacao_pp": selic.variacao_na_reuniao(data),
            "tom": tom,
            "tom_por_modelo": {r["provedor"]: {d: r[d] for d in regua3d.DIMENSOES}
                               for r in notas},
            "dp_modelos_riscos": round(statistics.stdev(riscos), 4) if len(riscos) > 1 else 0.0,
            "confianca_media": round(statistics.fmean(r["confianca"] for r in notas), 3),
            "n_modelos": len(notas),
            "modelos": {r["provedor"]: r["modelo"] for r in notas},
            "evidencias": [{"provedor": r["provedor"], **e}
                           for r in notas for e in r.get("evidencias", [])],
        })

    serie = [x["tom"]["balanco_riscos_inflacao"] for x in reunioes]
    if len(serie) > 1:
        media, dp = statistics.fmean(serie), statistics.stdev(serie)
        for x in reunioes:
            x["balanco_riscos_z"] = (round((x["tom"]["balanco_riscos_inflacao"] - media) / dp, 4)
                                     if dp else 0.0)

    agora = agora or datetime.now(timezone.utc)
    return {
        "atualizado_em": agora.isoformat(timespec="seconds"),
        "regua": regua3d.REGUA_ID,
        "indice_principal": "balanco_riscos_inflacao",
        "escala": "-3 (dovish/desinflacionário) a +3 (hawkish/inflacionário)",
        "metodo": ("Seções A+B integrais da ata (sem a decisão), 3 LLMs com versão "
                   "fixa, temperatura 0, saída estruturada; média dos modelos "
                   f"válidos (mínimo {MIN_MODELOS})."),
        "aviso": AVISO,
        "modelos": dict(regua3d.MODELOS_FIXOS),
        "n_atas": len(reunioes),
        "primeira_reuniao": reunioes[0]["reuniao"] if reunioes else None,
        "ultima_reuniao": reunioes[-1]["reuniao"] if reunioes else None,
        "reunioes": reunioes,
    }


def carregar_publicado(url: str = URL_PUBLICA) -> dict | None:
    """Lê o JSON publicado (com cache-buster). 404 = ainda não publicado."""
    r = requests.get(url, params={"_cb": int(datetime.now().timestamp())}, timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def checar_trava(novo: dict, publicado: dict | None, forcar: bool = False) -> list[str]:
    """Problemas que impedem publicar (lista vazia = pode publicar)."""
    if not novo["reunioes"]:
        return ["índice vazio: nenhuma reunião com notas válidas suficientes"]
    if not publicado:
        return []
    problemas = []
    novas = {x["reuniao"]: x for x in novo["reunioes"]}
    antigas = {x["reuniao"]: x for x in publicado.get("reunioes", [])}
    sumiram = sorted(set(antigas) - set(novas))
    if sumiram:
        problemas.append(f"reuniões publicadas sumiriam: {sumiram}")
    mesma_regua = publicado.get("regua") == novo["regua"]
    if not forcar:
        if not mesma_regua:
            problemas.append(f"régua mudou ({publicado.get('regua')} → {novo['regua']}): "
                             "exige --forcar")
        mudaram = sorted(n for n in set(antigas) & set(novas)
                         if antigas[n].get("tom") != novas[n]["tom"])
        if mudaram:
            problemas.append(f"notas de reuniões já publicadas mudariam: {mudaram}")
        ult_pub = publicado.get("ultima_reuniao") or max(antigas, default=0)
        if novo["ultima_reuniao"] <= ult_pub:
            problemas.append(f"nada novo: última reunião {novo['ultima_reuniao']} "
                             f"≤ publicada {ult_pub}")
    return problemas


def _cliente_gcs():
    from google.cloud import storage
    from google.oauth2 import service_account

    bruto = os.getenv("GCS_CREDENTIALS_JSON")
    caminho = os.getenv("GCS_CREDENTIALS_PATH")
    if bruto:
        info = json.loads(bruto)
    elif caminho and Path(caminho).exists():
        info = json.loads(Path(caminho).read_text())
    else:
        raise RuntimeError("credencial do GCS ausente (GCS_CREDENTIALS_JSON ou "
                           "GCS_CREDENTIALS_PATH)")
    cred = service_account.Credentials.from_service_account_info(info)
    return storage.Client(credentials=cred, project=info.get("project_id"))


def publicar(indice: dict) -> None:
    """Sobe ao bucket e confere relendo pela URL pública."""
    blob = _cliente_gcs().bucket(BUCKET).blob(OBJETO)
    blob.cache_control = "no-cache, max-age=0"
    blob.upload_from_string(json.dumps(indice, ensure_ascii=False, indent=1),
                            content_type="application/json; charset=utf-8")
    relido = carregar_publicado()
    if not relido or relido.get("ultima_reuniao") != indice["ultima_reuniao"]:
        raise RuntimeError("upload feito, mas a releitura pública não confere")


def executar(enviar: bool = False, forcar: bool = False) -> int:
    """Monta, grava local, confere a trava e (se `enviar`) publica.

    Retorna 0 em sucesso ou nada a publicar; 1 se a trava barrou por erro.
    """
    indice = montar()
    LOCAL.write_text(json.dumps(indice, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Índice: {indice['n_atas']} reuniões ({indice['primeira_reuniao']}–"
          f"{indice['ultima_reuniao']}), gravado em {LOCAL.name}.")
    publicado = carregar_publicado()
    print("Publicado hoje: " + (f"até a reunião {publicado.get('ultima_reuniao')}"
                                 if publicado else "nada (404)"))
    problemas = checar_trava(indice, publicado, forcar)
    so_nada_novo = problemas and all(p.startswith("nada novo") for p in problemas)
    if so_nada_novo:
        print(f"Trava: {problemas[0]}. Nada a publicar.")
        return 0
    if problemas:
        for p in problemas:
            print(f"  ✗ trava: {p}")
        return 1
    if not enviar:
        print("Ensaio: trava liberada, mas NÃO publicado (use --publicar).")
        return 0
    publicar(indice)
    print(f"Publicado e conferido: {URL_PUBLICA}")
    return 0
