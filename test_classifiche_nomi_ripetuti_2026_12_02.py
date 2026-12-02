"""Classifiche con nomi di girone ripetuti dalla fonte (02/12/2026).

Reperto: 36 lega-stagioni facevano fallire ogni notte il Seasons Catchup con
"duplicate key ... standings_unique_team_per_group" (la delete era gia' passata: la
stagione restava vuota). Le risposte vere sono di quattro tipi, qui riprodotti con
righe che hanno le STESSE chiavi e gli stessi tipi di /standings:
  1. copia identica (Primera Nacional 2019)      -> se ne tiene una
  2. stesso nome, classifiche diverse (Colombia) -> etichetta "[tabella K di M]"
  3. piu' classifiche fuse in una tabella (Bolivia) -> divise ed etichettate
  4. errore della fonte (Kazakistan, Iraq)       -> NON salvata, DB non toccato
"""
from __future__ import annotations

from collections import Counter
from datetime import timedelta
from typing import Any, Dict, List, Optional

import pytest

import season_aggregates as sa
import standings_backfill as stb
from test_backfill_automatico_2026_09_25 import (  # noqa: F401 - mondo e' una fixture
    ADESSO,
    FintoClient,
    _catchup,
    _stagione_piena,
    coverage,
    infortuni_api,
    mondo,
)


def riga(pos: int, tid: Optional[int], nome: str, punti: int, gruppo: Optional[str] = "Group A",
         giocate: int = 6, descr: Optional[str] = None, agg: str = "2026-09-24T00:00:00+00:00") -> Dict[str, Any]:
    """Una riga di /standings con la struttura reale (chiavi: all, away, description, form,
    goalsDiff, group, home, points, rank, status, team, update)."""
    return {"rank": pos, "team": {"id": tid, "name": nome, "logo": ""}, "points": punti, "goalsDiff": punti - 5,
            "group": gruppo, "form": "WWD", "status": "same", "description": descr,
            "all": {"played": giocate, "win": punti // 3, "draw": punti % 3, "lose": 0,
                    "goals": {"for": 8, "against": 5}},
            "home": {}, "away": {}, "update": agg}


def busta(*tabelle: List[Dict[str, Any]], lid: int = 555, sy: int = 2026) -> Dict[str, Any]:
    return {"league": {"id": lid, "name": "Prova", "country": "X", "logo": "", "flag": "", "season": sy,
                       "standings": [list(t) for t in tabelle]}}


def mappa(*blocchi: Dict[str, Any]) -> List[Dict[str, Any]]:
    return stb.map_standings_response_to_rows({"response": list(blocchi)}, 555, 2026)


def gruppi(righe: List[Dict[str, Any]]) -> List[str]:
    return list(dict.fromkeys(r["standing_group"] for r in righe))


def chiavi_uniche(righe: List[Dict[str, Any]]) -> bool:
    return max(Counter((r["standing_group"], r["team_id"]) for r in righe).values()) == 1


# ---------------------------------------------------------------------------
# risposta normale: NIENTE cambia rispetto a prima
# ---------------------------------------------------------------------------
def test_risposta_normale_esce_identica_a_prima():
    righe = mappa(busta([riga(1, 10, "Alfa", 9, "Serie A"), riga(2, 11, "Beta", 7, "Serie A")]))
    assert [(r["standing_group"], r["rank"], r["team_id"], r["points"]) for r in righe] == [
        ("Serie A", 1, 10, 9), ("Serie A", 2, 11, 7)]
    assert righe[0]["league_id"] == 555 and righe[0]["season_year"] == 2026
    assert righe[0]["played"] == 6 and righe[0]["goals_for"] == 8 and righe[0]["raw_json"]["team"]["id"] == 10


def test_gironi_con_nomi_distinti_restano_senza_etichetta_e_senza_nome_usano_il_ripiego():
    righe = mappa(busta([riga(1, 10, "Alfa", 9, "Eastern"), riga(2, 11, "Beta", 7, "Eastern")],
                        [riga(1, 12, "Gamma", 9, "Western"), riga(2, 13, "Delta", 7, "Western")],
                        [riga(1, 14, "Eta", 9, None), riga(2, 15, "Teta", 7, None)]))
    assert gruppi(righe) == ["Eastern", "Western", "Group 3"]      # ripiego = indice della tabella, come prima
    assert len(righe) == 6


def test_pari_merito_al_primo_posto_e_tabella_disordinata_non_vengono_divise():
    pari = mappa(busta([riga(1, 10, "Alfa", 9), riga(1, 11, "Beta", 9), riga(3, 12, "Gamma", 4)]))
    assert gruppi(pari) == ["Group A"] and len(pari) == 3
    disordinata = mappa(busta([riga(3, 12, "Gamma", 4), riga(1, 10, "Alfa", 9), riga(2, 11, "Beta", 7)]))
    assert gruppi(disordinata) == ["Group A"] and len(disordinata) == 3   # un solo primo posto: nessun taglio


# ---------------------------------------------------------------------------
# 1. copia identica: se ne tiene una sola
# ---------------------------------------------------------------------------
def test_tabella_ripetuta_identica_se_ne_tiene_una():
    tab = [riga(1, 10, "Alfa", 9, "Regular Season"), riga(2, 11, "Beta", 7, "Regular Season")]
    righe = mappa(busta(tab, [dict(r) for r in tab]))
    assert gruppi(righe) == ["Regular Season"] and len(righe) == 2 and chiavi_uniche(righe)


def test_copia_identica_anche_se_cambia_solo_la_data_di_scarico():
    a = [riga(1, 10, "Alfa", 9), riga(2, 11, "Beta", 7)]
    b = [riga(1, 10, "Alfa", 9, agg="2026-10-01T00:00:00+00:00"), riga(2, 11, "Beta", 7, agg="2026-10-01T00:00:00+00:00")]
    assert len(mappa(busta(a, b))) == 2


def test_righe_ripetute_identiche_nella_stessa_tabella_senza_nome():
    # Eredivisie femminile 2018: 9 squadre, ognuna due volte, gruppo assente
    una = [riga(1, 10, "Alfa", 9, None), riga(2, 11, "Beta", 7, None)]
    assert len(mappa(busta(una + [dict(r) for r in una]))) == 2                       # 1,2,1,2
    assert len(mappa(busta([una[0], dict(una[0]), una[1], dict(una[1])]))) == 2       # 1,1,2,2


# ---------------------------------------------------------------------------
# 2. stesso nome, classifiche diverse: etichetta chiara e distinta
# ---------------------------------------------------------------------------
def test_stesso_nome_tabelle_diverse_ricevono_etichetta_distinta():
    clausura_a = [riga(1, 10, "Alfa", 12), riga(2, 11, "Beta", 7)]
    clausura = [riga(1, 10, "Alfa", 40, "Primera A: Clausura", 19), riga(2, 11, "Beta", 30, "Primera A: Clausura", 19)]
    apertura_a = [riga(1, 11, "Beta", 10), riga(2, 10, "Alfa", 8)]
    righe = mappa(busta(clausura_a, clausura, apertura_a))
    assert gruppi(righe) == ["Group A [tabella 1 di 2]", "Primera A: Clausura", "Group A [tabella 2 di 2]"]
    assert len(righe) == 6 and chiavi_uniche(righe)                 # nessuna riga persa
    alfa = {r["standing_group"]: r["points"] for r in righe if r["team_id"] == 10}
    assert alfa == {"Group A [tabella 1 di 2]": 12, "Primera A: Clausura": 40, "Group A [tabella 2 di 2]": 8}


# ---------------------------------------------------------------------------
# 3. piu' classifiche fuse in una tabella: divise dove la posizione riparte da 1
# ---------------------------------------------------------------------------
def test_tabella_fusa_viene_divisa_ed_etichettata():
    # Bolivia Nacional B 2026: gironi + "classifica delle terze" nella stessa tabella, stesso nome
    fusa = [riga(1, 10, "Alfa", 9, "Regular season"), riga(2, 11, "Beta", 7, "Regular season"),
            riga(3, 12, "Gamma", 4, "Regular season"),
            riga(1, 20, "Delta", 9, "Regular season"), riga(2, 21, "Eta", 7, "Regular season"),
            riga(1, 12, "Gamma", 4, "Regular season", descr="Ranking of third-placed teams")]
    righe = mappa(busta(fusa))
    assert gruppi(righe) == ["Regular season [tabella 1 di 3]", "Regular season [tabella 2 di 3]",
                             "Regular season [tabella 3 di 3]"]
    assert len(righe) == 6 and chiavi_uniche(righe)
    assert [r["standing_group"] for r in righe if r["team_id"] == 12] == [
        "Regular season [tabella 1 di 3]", "Regular season [tabella 3 di 3]"]


# ---------------------------------------------------------------------------
# 4. errore della fonte: NON si salva
# ---------------------------------------------------------------------------
def test_stessa_squadra_due_volte_con_risultati_diversi_e_fonte_incoerente():
    # Kazakistan 2023: "Arys" 2o con 69 punti e 8o con 33 nella stessa classifica
    tab = [riga(1, 10, "Alfa", 70, "1. Division", 28), riga(2, 77, "Arys", 69, "1. Division", 28),
           riga(3, 11, "Beta", 50, "1. Division", 28), riga(8, 77, "Arys", 33, "1. Division", 28)]
    with pytest.raises(stb.ClassificaIncoerente) as e:
        mappa(busta(tab))
    assert "77" in str(e.value) and "risultati diversi" in str(e.value)


def test_due_campionati_diversi_sotto_la_stessa_stagione_e_fonte_incoerente():
    # Iraq 2021: due blocchi response, due classifiche complete diverse con lo stesso nome
    uno = busta([riga(1, 10, "Alfa", 80, "Iraqi League", 37), riga(2, 11, "Beta", 70, "Iraqi League", 37)])
    due = busta([riga(1, 11, "Beta", 91, "Iraqi League", 38), riga(2, 10, "Alfa", 60, "Iraqi League", 38)])
    with pytest.raises(stb.ClassificaIncoerente) as e:
        mappa(uno, due)
    assert "2 blocchi" in str(e.value) and "Iraqi League" in str(e.value)
    assert len(mappa(uno, busta(*[[dict(r) for r in t] for t in uno["league"]["standings"]]))) == 2  # blocchi uguali: ok


def test_esegui_aggregato_incoerente_non_cancella_e_non_inserisce(mondo):
    db, server = mondo
    vecchia = {"id": db.nuovo_id(), "league_id": 555, "season_year": 2026, "team_id": 10,
               "standing_group": "1. Division", "created_at": ADESSO.isoformat(), "updated_at": ADESSO.isoformat()}
    db.t["standings"].append(dict(vecchia))
    server.aggregati[("/standings", 555)] = [busta(
        [riga(1, 77, "Arys", 69, "1. Division"), riga(2, 77, "Arys", 33, "1. Division")])]
    assert sa.esegui_aggregato(db, FintoClient(server), "standings", 555, 2026) == "incoerente"
    assert db.t["standings"] == [vecchia]                           # DB identico: ne' delete ne' insert


def test_esegui_aggregato_salva_le_classifiche_con_etichetta(mondo):
    db, server = mondo
    server.aggregati[("/standings", 555)] = [busta([riga(1, 10, "Alfa", 12), riga(2, 11, "Beta", 7)],
                                                   [riga(1, 11, "Beta", 10), riga(2, 10, "Alfa", 8)])]
    client = FintoClient(server)
    assert sa.esegui_aggregato(db, client, "standings", 555, 2026) == "righe"
    assert sa.esegui_aggregato(db, client, "standings", 555, 2026) == "righe"     # idempotente
    salvate = [r for r in db.t["standings"] if r["league_id"] == 555]
    assert len(salvate) == 4 and chiavi_uniche(salvate)
    assert sorted(set(r["standing_group"] for r in salvate)) == ["Group A [tabella 1 di 2]", "Group A [tabella 2 di 2]"]


# ---------------------------------------------------------------------------
# stato nel Catchup: dichiarata, non un buco, non richiamata ogni notte
# ---------------------------------------------------------------------------
def test_stato_fonte_incoerente_non_e_da_chiamare_ma_si_riprova_dopo_30_giorni_o_una_giornata():
    t = {"at": ADESSO.isoformat(), "esito": "incoerente"}
    assert sa.stato_aggregato("standings", True, False, 0, None, None, t, ADESSO + timedelta(days=1)) == "fonte_incoerente"
    assert "fonte_incoerente" not in sa.DA_CHIAMARE
    assert sa.stato_aggregato("standings", True, False, 0, None, None, t, ADESSO + timedelta(days=29)) == "fonte_incoerente"
    assert sa.stato_aggregato("standings", True, False, 0, None, None, t, ADESSO + timedelta(days=31)) == "da_aggiornare"
    dopo = (ADESSO + timedelta(hours=3)).isoformat()                # partita finita dopo il tentativo
    assert sa.stato_aggregato("standings", True, True, 0, None, dopo, t, ADESSO + timedelta(days=1)) == "da_aggiornare"
    # con righe vecchie ancora nel DB (niente e' stato cancellato) lo stato NON dice 'ok':
    # dichiara che non si sono potute aggiornare (reperto della revisione)
    assert sa.stato_aggregato("standings", True, False, 20, ADESSO.isoformat(), None, t,
                              ADESSO + timedelta(days=1)) == "fonte_incoerente"


def test_catchup_fonte_incoerente_dichiarata_esce_0_e_non_richiama(mondo):
    db, server = mondo
    db.t["api_coverage_by_season"].append(coverage(555, 2026, aggregati=True))
    _stagione_piena(db, 555, 60)
    server.aggregati[("/standings", 555)] = [busta(
        [riga(1, 77, "Arys", 69, "1. Division"), riga(2, 77, "Arys", 33, "1. Division")])]
    server.aggregati[("/injuries", 555)] = infortuni_api(555, 2026)
    ris, righe, _ = _catchup(db, server)
    assert ris.codice == 0
    assert [r for r in db.t["standings"] if r["league_id"] == 555] == []
    stato = next(r for r in db.t["season_backfill_state"] if r["league_id"] == 555)
    assert stato["stats_json"]["aggregati"]["standings"] == "fonte_incoerente"
    assert stato["stats_json"]["aggregati_tentativi"]["standings"]["esito"] == "incoerente"
    assert any(r.startswith("  standings") and "fonte_incoerente 1" in r and "non salvabile" in r for r in righe)
    assert righe[-1] == "DB SENZA BUCHI"
    n = len(server.chiamate)
    _catchup(db, server)                                            # giro dopo: zero chiamate
    assert len(server.chiamate) == n


# ---------------------------------------------------------------------------
# reperti della revisione indipendente (02/12/2026)
# ---------------------------------------------------------------------------
def _mappa_di_prima(blocchi: List[Dict[str, Any]]) -> List[tuple]:
    """Il comportamento PRIMA della modifica (doppio ciclo blocchi/tabelle, nome dalla riga o
    'Group N'), riscritto qui come riferimento: (girone, squadra, posizione, punti)."""
    out = []
    for blocco in blocchi:
        for gi, tab in enumerate((blocco.get("league") or {}).get("standings") or []):
            for r in tab or []:
                if isinstance(r, dict):
                    out.append((r.get("group") or f"Group {gi + 1}", (r.get("team") or {}).get("id"),
                                r.get("rank"), r.get("points")))
    return out


def _come_tuple(righe: List[Dict[str, Any]]) -> List[tuple]:
    return [(r["standing_group"], r["team_id"], r["rank"], r["points"]) for r in righe]


@pytest.mark.parametrize("blocchi", [
    [busta([riga(1, 10, "Alfa", 9, "Serie A"), riga(2, 11, "Beta", 7, "Serie A")])],
    [busta([riga(1, 10, "Alfa", 9, "Eastern"), riga(2, 11, "Beta", 7, "Eastern")],
           [riga(1, 12, "Gamma", 9, "Western"), riga(2, 13, "Delta", 7, "Western")])],
    [busta([riga(1, 10, "Alfa", 9, None)], [riga(1, 11, "Beta", 7, None)])],                 # ripiego Group 1, Group 2
    [busta([riga(1, 10, "Alfa", 9, "A")]), busta([riga(1, 11, "Beta", 7, "B")])],            # due blocchi, nomi distinti
    [busta([riga(1, 10, "Alfa", 9), riga(1, 11, "Beta", 9), riga(3, 12, "Gamma", 4)])],      # pari merito in testa
    [busta([riga(3, 12, "Gamma", 4), riga(1, 10, "Alfa", 9), riga(2, 11, "Beta", 7)])],      # disordinata
    [busta([riga(None, 10, "Alfa", 9), riga(None, 11, "Beta", 7)])],                         # posizione assente
], ids=["una", "due_gironi", "senza_nome", "due_blocchi_nomi_distinti", "pari_merito", "disordinata", "senza_posizione"])
def test_risposte_senza_nomi_ripetuti_identiche_al_codice_di_prima(blocchi):
    assert _come_tuple(stb.map_standings_response_to_rows({"response": blocchi}, 555, 2026)) == _mappa_di_prima(blocchi)


def test_stesso_nome_non_in_fila_nella_stessa_tabella_resta_un_solo_girone():
    # una tabella che alterna i nomi: il girone A resta UNO (come prima), senza etichette
    tab = [riga(1, 10, "Alfa", 9, "A"), riga(1, 20, "Delta", 9, "B"), riga(2, 11, "Beta", 7, "A")]
    righe = mappa(busta(tab))
    assert sorted(_come_tuple(righe)) == sorted(_mappa_di_prima([busta(tab)]))
    assert gruppi(righe) == ["A", "B"] and len(righe) == 3


def test_nome_del_girone_non_testuale_resta_del_tipo_originale():
    righe = mappa(busta([riga(1, 10, "Alfa", 9, 5), riga(2, 11, "Beta", 7, 5)]))
    assert [r["standing_group"] for r in righe] == [5, 5]


def test_tre_blocchi_di_cui_uno_copia_identica_e_uno_diverso_e_fonte_incoerente():
    uno = busta([riga(1, 10, "Alfa", 80, "Lega"), riga(2, 11, "Beta", 70, "Lega")])
    copia = busta([riga(1, 10, "Alfa", 80, "Lega"), riga(2, 11, "Beta", 70, "Lega")])
    altro = busta([riga(1, 11, "Beta", 91, "Lega"), riga(2, 10, "Alfa", 60, "Lega")])
    assert len(mappa(uno, copia)) == 2
    with pytest.raises(stb.ClassificaIncoerente):
        mappa(uno, copia, altro)


def test_squadra_senza_codice_non_fa_scattare_i_controlli():
    righe = mappa(busta([riga(1, None, "Ignota", 9), riga(2, None, "Ignota 2", 7)]))
    assert len(righe) == 2 and all(r["team_id"] is None for r in righe)


def test_incoerente_con_righe_gia_nel_db_resta_dichiarata_e_non_viene_richiamata(mondo):
    db, server = mondo
    db.t["api_coverage_by_season"].append(coverage(555, 2026, aggregati=True))
    _stagione_piena(db, 555, 60)
    db.t["standings"].append({"id": db.nuovo_id(), "league_id": 555, "season_year": 2026, "team_id": 10,
                              "standing_group": "1. Division",
                              "created_at": (ADESSO - timedelta(days=30)).isoformat(),
                              "updated_at": (ADESSO - timedelta(days=30)).isoformat()})   # prima dell'ultima partita
    server.aggregati[("/standings", 555)] = [busta(
        [riga(1, 77, "Arys", 69, "1. Division"), riga(2, 77, "Arys", 33, "1. Division")])]
    server.aggregati[("/injuries", 555)] = infortuni_api(555, 2026)
    ris, righe, _ = _catchup(db, server)
    assert ris.codice == 0
    assert len([r for r in db.t["standings"] if r["league_id"] == 555]) == 1        # la riga vecchia e' rimasta
    stato = next(r for r in db.t["season_backfill_state"] if r["league_id"] == 555)
    assert stato["stats_json"]["aggregati"]["standings"] == "fonte_incoerente"      # non 'ok'
    n = len(server.chiamate)
    _catchup(db, server)
    assert len(server.chiamate) == n
