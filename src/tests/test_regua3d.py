"""Testes offline da régua única (3 dimensões) e da trava do índice público."""

from __future__ import annotations

import copy

from publica import indice_publico as ip
from scoring import regua3d


def _nota(prov, nro, riscos, modelo=None, regua=None, quando="2026-12-11T00:00:00+00:00"):
    return {"provedor": prov, "modelo": modelo or regua3d.MODELOS_FIXOS[prov],
            "nro_reuniao": nro, "data": "2026-01-28", "tom_retrospectivo": 0.5,
            "orientacao_prospectiva": 1.0, "balanco_riscos_inflacao": riscos,
            "confianca": 0.8, "evidencias": [{"paragraph_id": "P01", "dimensao": "riscos",
                                              "justificativa": "x"}],
            "regua": regua or regua3d.REGUA_ID, "pontuado_em": quando}


def _base():
    return [_nota("claude", 1, 1.0), _nota("openai", 1, 2.0),
            _nota("claude", 2, -1.0), _nota("openai", 2, 0.0),
            _nota("gemini", 2, 3.0, modelo="gemini-flash-lite-latest")]


def test_extracao_sem_corte_de_4500():
    corpo = " ".join(f"{i}. paragrafo {'x' * 600}." for i in range(1, 16))
    texto = "A) Atualização da conjuntura " + corpo + " C) Decisão de política"
    ab, aud = regua3d.extrair_ab(texto)
    assert len(ab) > 4_500
    assert "Decisão de política" not in ab
    assert aud["decision_section_excluded"]
    doc, ids = regua3d.documento(ab)
    assert "P15" in ids and "[P01]" in doc


def test_modelos_fixos_sem_apelido():
    for modelo in regua3d.MODELOS_FIXOS.values():
        assert "latest" not in modelo


def test_pendentes_ignoram_modelo_nao_fixo():
    atas = {"1": {}, "2": {}}
    pend = regua3d.pendentes(atas, _base())
    assert pend["gemini"] == [1, 2]   # nota com apelido não conta
    assert pend["claude"] == [] and pend["openai"] == []


def test_montar_media_dos_validos_e_exclui_apelido():
    ind = ip.montar(_base())
    assert ind["n_atas"] == 2 and ind["ultima_reuniao"] == 2
    r2 = ind["reunioes"][1]
    assert r2["n_modelos"] == 2 and "gemini" not in r2["modelos"]
    assert r2["tom"]["balanco_riscos_inflacao"] == -0.5
    assert ind["indice_principal"] == "balanco_riscos_inflacao"
    assert "balanco_riscos_z" in r2


def test_reuniao_com_um_modelo_fica_fora():
    ind = ip.montar(_base() + [_nota("claude", 3, 2.0)])
    assert ind["ultima_reuniao"] == 2


def test_trava_primeira_publicacao_libera():
    assert ip.checar_trava(ip.montar(_base()), None) == []


def test_trava_sem_reuniao_nova_nao_publica():
    pub = ip.montar(_base())
    probs = ip.checar_trava(ip.montar(_base()), pub)
    assert len(probs) == 1 and probs[0].startswith("nada novo")


def test_trava_reuniao_nova_libera():
    pub = ip.montar(_base())
    novo = ip.montar(_base() + [_nota("claude", 3, 2.0), _nota("openai", 3, 2.0)])
    assert ip.checar_trava(novo, pub) == []


def test_trava_bloqueia_reuniao_sumida_mesmo_forcando():
    pub = ip.montar(_base() + [_nota("claude", 3, 2.0), _nota("openai", 3, 2.0)])
    novo = ip.montar(_base())
    assert any("sumiriam" in p for p in ip.checar_trava(novo, pub, forcar=True))


def test_trava_bloqueia_nota_alterada_sem_forcar():
    pub = ip.montar(_base())
    regs = _base() + [_nota("claude", 3, 2.0), _nota("openai", 3, 2.0)]
    regs.append(_nota("claude", 1, -3.0, quando="2026-12-12T00:00:00+00:00"))
    novo = ip.montar(regs)
    assert any("mudariam" in p for p in ip.checar_trava(novo, pub))
    assert ip.checar_trava(novo, pub, forcar=True) == []


def test_trava_regua_diferente_exige_forcar():
    pub = copy.deepcopy(ip.montar(_base()))
    pub["regua"] = "outra"
    novo = ip.montar(_base() + [_nota("claude", 3, 2.0), _nota("openai", 3, 2.0)])
    assert any("régua mudou" in p for p in ip.checar_trava(novo, pub))
