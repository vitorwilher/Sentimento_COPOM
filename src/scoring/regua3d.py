"""Régua única do Monitor do Tom: 3 dimensões, ata A+B inteira, modelos fixados.

Unifica este repositório com o `vitorwilher/taylor-sentimento` (scripts 09-12):

- mesmo texto: seções A+B da ata INTEIRAS (sem o corte de 4.500 caracteres do
  paper v1.1, que truncava 37 das 50 atas), divididas em parágrafos com id P01…;
- mesmo prompt e mesmo schema: três notas de -3 a +3 (tom retrospectivo,
  orientação prospectiva, balanço de riscos de inflação), confiança e 1-3
  evidências apontando para parágrafos existentes;
- modelos com VERSÃO FIXA (nunca apelido "latest"): cada nota grava o id exato
  do modelo e quando foi pontuada. Nota pontuada por outro id não entra no
  índice publicado (ver `src/publica/indice_publico.py`).

O índice principal do Monitor é o BALANÇO DE RISCOS: é a única dimensão com
poder preditivo na regra de Taylor do taylor-sentimento (+0,146 p.p. da Selic
seguinte por desvio-padrão, p = 0,001, 48 reuniões).

Cache: `scores_3d_cache.json` (lista de registros, append-only por
provedor × reunião) e `atas_integral_cache.json` (texto A+B integral).
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[2]
ATAS_INTEGRAL = ROOT / "atas_integral_cache.json"
SCORES_3D = ROOT / "scores_3d_cache.json"

REGUA_ID = "3dim-ab-integral-v1"

# Versões FIXAS. Trocar um id aqui exige repontuar a série inteira daquele
# provedor (o publicador ignora notas feitas por outro id).
MODELOS_FIXOS: dict[str, str] = {
    "gemini": "gemini-3.5-flash-lite",
    "claude": "claude-haiku-4-5-20251001",
    "openai": "gpt-4.1-mini-2025-04-14",
}

# Apelidos usados no taylor-sentimento e o snapshot a que apontavam. Claude e
# OpenAI têm um único snapshot por trás do apelido (equivalência declarada);
# o Gemini "latest" trocou de versão entre as rodadas, por isso NÃO tem
# equivalente e as notas dele precisam ser refeitas com o id fixo.
EQUIVALENCIA_APELIDO: dict[str, str] = {
    "claude-haiku-4-5": "claude-haiku-4-5-20251001",
    "gpt-4.1-mini": "gpt-4.1-mini-2025-04-14",
}

DIMENSOES = ("tom_retrospectivo", "orientacao_prospectiva", "balanco_riscos_inflacao")

BCB_DETALHE = "https://www.bcb.gov.br/api/servico/sitebcb/copom/atas_detalhes"
HEADERS = {"Accept": "application/json", "User-Agent": "CopomToneIndex/3.0"}

# --------------------------------------------------------------------------- #
# Texto: A+B integral e parágrafos (idêntico a taylor-sentimento/scripts/09)
# --------------------------------------------------------------------------- #
FORWARD_RE = re.compile(
    r"\b(prospectiv\w*|horizonte\w*|espera(?:-se|mos|do|da)?|projeç\w*|"
    r"cenário\w*|risco\w*|balanço|à frente|adiante|antecip\w*|converg\w*|"
    r"sinaliz\w*|ritmo\w*|cautela|permanec\w*|futur\w*|trajetóri\w*|"
    r"condicionad\w*|persist\w*)\b",
    re.IGNORECASE,
)
BACKWARD_RE = re.compile(
    r"\b(observ\w*|registr\w*|ocorr\w*|recent\w*|desde|últim\w*|"
    r"apresent\w*|surpreend\w*|realiz\w*|divulgad\w*|evolu\w*)\b",
    re.IGNORECASE,
)
SECTION_A_RE = re.compile(r"A\)\s*Atualiza", re.IGNORECASE)
SECTION_B_RE = re.compile(r"B\)\s*(Cenário|Riscos|Discuss)", re.IGNORECASE)
SECTION_C_RE = re.compile(r"C\)\s*(Discuss|Decis|Voto|Condu)", re.IGNORECASE)
PARAGRAPH_RE = re.compile(r"(?=(?:^|\s)(\d{1,2})\.\s)")


def html_para_texto(html: str) -> str:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["sup", "script", "style"]):
        tag.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()


def extrair_ab(texto: str) -> tuple[str, dict]:
    """A+B até o início de C, sem corte de tamanho; registra o que achou."""
    a = SECTION_A_RE.search(texto)
    b = SECTION_B_RE.search(texto)
    c = SECTION_C_RE.search(texto)
    ini = a.start() if a else 0
    fim = c.start() if c and c.start() > ini else len(texto)
    auditoria = {
        "section_a_found": bool(a),
        "section_b_found": bool(b and ini <= b.start() < fim),
        "section_c_found": bool(c and c.start() >= ini),
        "decision_section_excluded": bool(c and c.start() >= ini),
    }
    return texto[ini:fim].strip(), auditoria


def dividir_paragrafos(texto: str) -> list[dict]:
    matches = list(PARAGRAPH_RE.finditer(texto))
    if not matches:
        return [{"paragraph_id": "P00", "text": texto, "section": "unknown"}]
    paragrafos, secao = [], "A"
    for i, m in enumerate(matches):
        ini = m.start()
        fim = matches[i + 1].start() if i + 1 < len(matches) else len(texto)
        trecho = texto[ini:fim].strip()
        if SECTION_B_RE.search(trecho) or SECTION_B_RE.search(texto[:ini]) is not None:
            secao = "B"
        paragrafos.append({"paragraph_id": f"P{int(m.group(1)):02d}",
                           "text": trecho, "section": secao})
    return paragrafos


def rotear(paragrafos: list[dict]) -> list[dict]:
    saida = []
    for p in paragrafos:
        fwd = sorted({m.group(0).lower() for m in FORWARD_RE.finditer(p["text"])})
        bwd = sorted({m.group(0).lower() for m in BACKWARD_RE.finditer(p["text"])})
        rota = ("misto" if fwd and bwd else "prospectivo" if fwd
                else "retrospectivo" if bwd else "contexto")
        saida.append({**p, "route": rota, "forward_cues": fwd, "backward_cues": bwd})
    return saida


def documento(texto_ab: str) -> tuple[str, set[str]]:
    """Texto enviado ao LLM (parágrafos com id) e o conjunto de ids válidos."""
    pars = dividir_paragrafos(texto_ab)
    doc = "\n\n".join(f"[{p['paragraph_id']}] {p['text']}" for p in pars)
    return doc, {p["paragraph_id"] for p in pars}


# --------------------------------------------------------------------------- #
# Cache das atas integrais
# --------------------------------------------------------------------------- #
def carregar_atas_integrais() -> dict[str, dict]:
    if not ATAS_INTEGRAL.exists():
        return {}
    return json.loads(ATAS_INTEGRAL.read_text(encoding="utf-8"))


def salvar_atas_integrais(atas: dict[str, dict]) -> None:
    ordenado = {k: atas[k] for k in sorted(atas, key=int)}
    ATAS_INTEGRAL.write_text(json.dumps(ordenado, ensure_ascii=False, indent=1),
                             encoding="utf-8")


def coletar_ata_integral(nro: int) -> dict | None:
    """Baixa a ata na API do BCB (3 tentativas, sequencial)."""
    for tentativa in range(3):
        try:
            r = requests.get(BCB_DETALHE, params={"nro_reuniao": nro},
                             headers=HEADERS, timeout=30)
            r.raise_for_status()
            item = r.json()["conteudo"][0]
            texto = html_para_texto(item.get("textoAta", ""))
            ab, aud = extrair_ab(texto)
            return {"data": item["dataReferencia"][:10], "texto_ab": ab,
                    "auditoria_extracao": aud}
        except Exception as e:  # pragma: no cover - rede
            if tentativa < 2:
                time.sleep(2 ** tentativa)
            else:
                print(f"  [ERRO] ata integral {nro}: {e}")
    return None


def atualizar_atas_integrais(reunioes: list[int]) -> dict[str, dict]:
    """Garante o texto A+B integral de cada reunião pedida (só baixa o que falta)."""
    atas = carregar_atas_integrais()
    novas = 0
    for nro in sorted(reunioes):
        if str(nro) in atas:
            continue
        doc = coletar_ata_integral(nro)
        if doc:
            atas[str(nro)] = doc
            novas += 1
            print(f"  + ata integral {nro} ({doc['data']}) — {len(doc['texto_ab'])} chars A+B")
        time.sleep(1.0)
    if novas:
        salvar_atas_integrais(atas)
    print(f"Atas integrais: {novas} nova(s); cache com {len(atas)}.")
    return atas


# --------------------------------------------------------------------------- #
# Cache das notas
# --------------------------------------------------------------------------- #
def carregar_scores() -> list[dict]:
    if not SCORES_3D.exists():
        return []
    return json.loads(SCORES_3D.read_text(encoding="utf-8"))


def salvar_scores(registros: list[dict]) -> None:
    registros = sorted(registros, key=lambda r: (r["nro_reuniao"], r["provedor"],
                                                 r.get("pontuado_em") or ""))
    SCORES_3D.write_text(json.dumps(registros, ensure_ascii=False, indent=1),
                         encoding="utf-8")


def pendentes(atas: dict[str, dict], registros: list[dict]) -> dict[str, list[int]]:
    """Reuniões sem nota do modelo FIXO de cada provedor."""
    feitas = {(r["provedor"], r["nro_reuniao"]) for r in registros
              if r.get("modelo") == MODELOS_FIXOS.get(r["provedor"])}
    return {p: sorted(int(n) for n in atas if (p, int(n)) not in feitas)
            for p in MODELOS_FIXOS}


def importar_taylor(scores_path: Path, atas_path: Path | None = None) -> tuple[int, int]:
    """Importa notas (e atas integrais) já pagas no taylor-sentimento.

    Apelido com snapshot único vira o id fixo (com `modelo_chamado` = apelido);
    apelido sem equivalente (Gemini "latest") entra com o id original e fica
    fora do índice até ser repontuado. Não sobrescreve registro existente.
    """
    registros = carregar_scores()
    existentes = {(r["provedor"], r["nro_reuniao"], r["modelo"]) for r in registros}
    novos = 0
    for r in json.loads(Path(scores_path).read_text(encoding="utf-8")):
        chamado = r["modelo"]
        modelo = EQUIVALENCIA_APELIDO.get(chamado, chamado)
        chave = (r["provedor"], int(r["nro_reuniao"]), modelo)
        if chave in existentes:
            continue
        registros.append({
            "provedor": r["provedor"], "modelo": modelo, "modelo_chamado": chamado,
            "nro_reuniao": int(r["nro_reuniao"]), "data": r["data"],
            **{d: float(r[d]) for d in DIMENSOES},
            "confianca": float(r["confianca"]), "evidencias": r.get("evidencias", []),
            "regua": REGUA_ID, "pontuado_em": None, "origem": "taylor-sentimento",
        })
        existentes.add(chave)
        novos += 1
    salvar_scores(registros)

    n_atas = 0
    if atas_path:
        atas = carregar_atas_integrais()
        for k, doc in json.loads(Path(atas_path).read_text(encoding="utf-8")).items():
            if k not in atas:
                atas[k] = {"data": doc["data"], "texto_ab": doc["texto_ab"],
                           "auditoria_extracao": doc.get("auditoria_extracao", {})}
                n_atas += 1
        salvar_atas_integrais(atas)
    return novos, n_atas


# --------------------------------------------------------------------------- #
# Escoragem (prompt e schema idênticos a taylor-sentimento/scripts/10)
# --------------------------------------------------------------------------- #
SYSTEM_PROMPT = """\
Você é um economista especializado em comunicação de política monetária.
Classifique exclusivamente as seções A+B de uma ata do Copom. A seção da
decisão e da votação não está presente.

Separe rigorosamente:
- tom_retrospectivo: diagnóstico de fatos já observados;
- orientacao_prospectiva: sinal sobre a postura monetária futura;
- balanco_riscos_inflacao: assimetria futura dos riscos de inflação.

Escala das três dimensões: -3 = fortemente dovish/desinflacionária,
0 = neutra, ambígua ou apenas condicional, +3 = fortemente
hawkish/inflacionária. Valores intermediários são permitidos. Para orientação
prospectiva, "aperto", "restrição maior", "juros altos" ou "por mais tempo"
são SEMPRE positivos; "afrouxamento", "cortes" ou menor restrição são SEMPRE
negativos.

Não infira a decisão corrente, não tente adivinhar a Selic e não use
conhecimento externo. Toda justificativa deve apontar para um paragraph_id
existente. Priorize linguagem genuinamente prospectiva; diagnóstico corrente
não é forward guidance. Se não houver sinal prospectivo claro, atribua zero ou
valor próximo de zero e reduza a confiança.

IMPORTANTE: trajetórias de juros do Focus ou usadas apenas como hipótese em
projeções NÃO são orientação do Comitê. Projeções de inflação, riscos e postura
monetária corrente também NÃO são forward guidance por si sós. Só atribua
orientacao_prospectiva diferente de zero quando o texto indicar como o Comitê
pretende, pode ou considera necessário conduzir a política à frente.
"""

CHAVES = {"gemini": "GOOGLE_API_KEY", "claude": "ANTHROPIC_API_KEY",
          "openai": "OPENAI_API_KEY"}


def conferir_modelos(provedores: list[str]) -> dict[str, str]:
    """Confere na API de cada provedor que o id fixo existe (falha fechada).

    Devolve `{provedor: erro}` só dos que falharam. Nenhuma chamada paga.
    """
    erros: dict[str, str] = {}
    for p in provedores:
        modelo, chave = MODELOS_FIXOS[p], os.getenv(CHAVES[p], "")
        if not chave:
            erros[p] = f"{CHAVES[p]} ausente"
            continue
        try:
            if p == "claude":
                r = requests.get(f"https://api.anthropic.com/v1/models/{modelo}",
                                 headers={"x-api-key": chave,
                                          "anthropic-version": "2023-06-01"}, timeout=20)
            elif p == "openai":
                r = requests.get(f"https://api.openai.com/v1/models/{modelo}",
                                 headers={"Authorization": f"Bearer {chave}"}, timeout=20)
            else:
                r = requests.get(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}",
                    headers={"x-goog-api-key": chave}, timeout=20)
            if r.status_code != 200:
                erros[p] = f"modelo {modelo} não encontrado (HTTP {r.status_code})"
        except Exception as e:  # pragma: no cover - rede
            erros[p] = f"{type(e).__name__}: {e}"
        time.sleep(0.5)
    return erros


def _clientes(provedores: list[str]) -> dict:
    from pydantic import BaseModel, Field

    class Evidencia(BaseModel):
        paragraph_id: str = Field(pattern=r"^P[0-9]{2}$")
        dimensao: str = Field(pattern=r"^(retrospectiva|prospectiva|riscos)$")
        justificativa: str = Field(max_length=400)

    class Nota3D(BaseModel):
        tom_retrospectivo: float = Field(ge=-3, le=3)
        orientacao_prospectiva: float = Field(ge=-3, le=3)
        balanco_riscos_inflacao: float = Field(ge=-3, le=3)
        confianca: float = Field(ge=0, le=1)
        evidencias: list[Evidencia] = Field(min_length=1, max_length=3)

    clientes = {}
    if "gemini" in provedores:
        from langchain_google_genai import ChatGoogleGenerativeAI
        clientes["gemini"] = ChatGoogleGenerativeAI(
            model=MODELOS_FIXOS["gemini"], temperature=0, max_retries=3
        ).with_structured_output(Nota3D, method="json_schema")
    if "claude" in provedores:
        from langchain_anthropic import ChatAnthropic
        clientes["claude"] = ChatAnthropic(
            model=MODELOS_FIXOS["claude"], temperature=0, max_tokens=900,
            max_retries=5, timeout=90).with_structured_output(Nota3D)
    if "openai" in provedores:
        from langchain_openai import ChatOpenAI
        clientes["openai"] = ChatOpenAI(
            model=MODELOS_FIXOS["openai"], temperature=0, max_retries=3, timeout=90
        ).with_structured_output(Nota3D)
    return clientes


def escorar(atas: dict[str, dict], alvo: dict[str, list[int]]) -> int:
    """Pontua as reuniões pendentes, uma chamada por vez, gravando a cada nota."""
    provedores = [p for p, nros in alvo.items() if nros]
    if not provedores:
        print("[3d] nada a pontuar.")
        return 0
    erros = conferir_modelos(provedores)
    if erros:
        for p, e in erros.items():
            print(f"  ✗ [3d/{p}] {e} — provedor pulado (falha fechada)")
        provedores = [p for p in provedores if p not in erros]
    clientes = _clientes(provedores)
    registros = carregar_scores()
    feitas = 0
    for p in provedores:
        for nro in alvo[p]:
            doc_ata = atas[str(nro)]
            texto, ids = documento(doc_ata["texto_ab"])
            prompt = SYSTEM_PROMPT + "\n\nDOCUMENTO COM PARÁGRAFOS IDENTIFICADOS:\n" + texto
            try:
                resp = clientes[p].invoke(prompt)
                usados = {e.paragraph_id for e in resp.evidencias}
                if not usados <= ids:
                    raise ValueError(f"evidência inexistente: {sorted(usados - ids)}")
                registros.append({
                    "provedor": p, "modelo": MODELOS_FIXOS[p],
                    "modelo_chamado": MODELOS_FIXOS[p], "nro_reuniao": nro,
                    "data": doc_ata["data"], **resp.model_dump(),
                    "regua": REGUA_ID,
                    "pontuado_em": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "origem": "Sentimento_COPOM",
                })
                salvar_scores(registros)
                feitas += 1
                print(f"  ✓ [3d/{p}] reunião {nro} | riscos {resp.balanco_riscos_inflacao:+.2f}")
            except Exception as e:
                print(f"  ✗ [3d/{p}] reunião {nro} | {type(e).__name__}: {e}")
            time.sleep(0.6)
    return feitas
