import json
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    from logger import logger  # type: ignore
except ImportError:
    import logging

    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger(__name__)

from db_client import get_supabase_client
from api_client import APIFootballClient
from db_delete_retry import delete_con_ritentativi


# ========================
# Helper generici
# ========================


def _parse_int(value: Any) -> Optional[int]:
    """
    Converte value in int se possibile, altrimenti ritorna None.
    Gestisce None, stringhe vuote o spazi.
    """
    if value is None:
        return None
    if isinstance(value, int):
        return value
    try:
        s = str(value).strip()
        if s == "":
            return None
        return int(s)
    except (ValueError, TypeError):
        return None


# ========================
# Supabase client
# ========================

_supabase = None


def get_supabase():
    global _supabase
    if _supabase is None:
        _supabase = get_supabase_client()
    return _supabase


# ========================
# API – fetch standings
# ========================


def fetch_standings_from_api(league_id: int, season_year: int) -> Optional[Dict[str, Any]]:
    """
    Chiama /standings per league_id + season_year usando APIFootballClient.
    Ritorna il JSON completo (dict) oppure None se errore/empty.
    """
    client = APIFootballClient()
    logger.info(
        "📡 Chiamata API /standings per league_id=%s, season_year=%s",
        league_id,
        season_year,
    )

    data = client.call(
        "/standings",
        params={"league": league_id, "season": season_year},
    )

    if not data:
        logger.warning(
            "⚠️ Nessuna risposta (data=None) da /standings per league_id=%s, season_year=%s",
            league_id,
            season_year,
        )
        return None

    resp_list = data.get("response") or []
    logger.info("📌 Standings: elementi in 'response' = %s", len(resp_list))

    if not resp_list:
        logger.info(
            "📭 Nessuna standings disponibile per league_id=%s, season_year=%s",
            league_id,
            season_year,
        )
        return None

    return data


# ========================
# Mapping JSON → righe tabella
# ========================


class ClassificaIncoerente(ValueError):
    """La fonte manda una classifica che non si puo' salvare senza attribuire a una
    squadra i dati di un'altra (02/12/2026). Chi chiama NON deve cancellare ne' inserire."""


def _impronta_riga(st_row: Dict[str, Any]) -> str:
    """Contenuto della riga senza il campo `update` (cambia a ogni scarico)."""
    return json.dumps({k: v for k, v in st_row.items() if k != "update"}, sort_keys=True, default=str)


def normalizza_tabelle_standings(response_list: List[Dict[str, Any]]) -> List[Tuple[Any, List[Dict[str, Any]]]]:
    """Riordina cio' che manda /standings in classifiche con nome UNIVOCO (02/12/2026).

    Il vincolo del DB ammette una riga per (lega, stagione, girone, squadra); la fonte
    pero' a volte ripete lo stesso nome di girone. Misurato su 36 lega-stagioni bloccate
    e sugli 8.826 gironi gia' salvati. Regole, in quest'ordine (decise dall'utente):
      a) una tabella con piu' classifiche in fila (la posizione riparte da 1 dopo una
         posizione > 1, e la tabella ha piu' di un primo posto) si divide nelle sue parti;
      b) una classifica che e' la COPIA IDENTICA di un'altra con lo stesso nome si scarta
         (se ne tiene una sola); idem la riga ripetuta identica dentro una classifica;
      c) lo stesso nome di classifica in blocchi `response` diversi con contenuto diverso
         (due campionati sotto una stagione) = fonte incoerente: non si salva;
      d) la stessa squadra due volte nella stessa classifica con risultati diversi (due
         squadre sotto lo stesso codice) = fonte incoerente: non si salva;
      e) classifiche diverse con lo stesso nome ricevono un'etichetta chiara e distinta:
         "<nome> [tabella K di M]", K nell'ordine in cui la fonte le manda.
    Una risposta normale (nomi gia' univoci) esce identica a prima.
    -> [(nome_del_girone, righe della fonte)]. Solleva ClassificaIncoerente nei casi c, d.
    """
    # a) parti: (indice del blocco, nome, righe)
    parti: List[Tuple[int, Any, List[Dict[str, Any]]]] = []
    for indice_blocco, resp_entry in enumerate(response_list or []):
        league_block = (resp_entry or {}).get("league") or {}
        for group_index, group_list in enumerate(league_block.get("standings") or []):
            righe = [r for r in (group_list or []) if isinstance(r, dict)]
            if not righe:
                continue
            # dentro una tabella le righe si raggruppano per nome (come prima della modifica,
            # anche se lo stesso nome non e' in fila); ogni gruppo si taglia SOLO dove la
            # posizione riparte da 1
            per_nome: Dict[Any, List[Dict[str, Any]]] = {}
            for r in righe:
                per_nome.setdefault(r.get("group") or f"Group {group_index + 1}", []).append(r)
            for nome, righe_nome in per_nome.items():
                primi = sum(1 for r in righe_nome if _parse_int(r.get("rank")) == 1)
                corrente: List[Dict[str, Any]] = []
                pos_prec: Optional[int] = None
                for r in righe_nome:
                    pos = _parse_int(r.get("rank"))
                    if corrente and primi > 1 and pos == 1 and pos_prec is not None and pos_prec > 1:
                        parti.append((indice_blocco, nome, corrente))
                        corrente = []
                    corrente.append(r)
                    pos_prec = pos
                parti.append((indice_blocco, nome, corrente))

    # b) copie identiche (stesso nome, stesse righe): se ne tiene una
    viste: set = set()
    uniche: List[Tuple[int, Any, List[Dict[str, Any]]]] = []
    for indice_blocco, nome, righe in parti:
        impronta = (nome, tuple(_impronta_riga(r) for r in righe))
        if impronta in viste:
            logger.info("      classifica '%s' ripetuta identica dalla fonte: copia scartata", nome)
            continue
        viste.add(impronta)
        uniche.append((indice_blocco, nome, righe))

    # c) due campionati diversi sotto la stessa lega-stagione
    #    (lo STESSO nome di classifica arriva da blocchi `response` diversi con contenuto
    #    diverso; blocchi con nomi distinti restano salvati come prima)
    blocchi_per_nome: Dict[Any, set] = {}
    for indice_blocco, nome, _ in uniche:
        blocchi_per_nome.setdefault(nome, set()).add(indice_blocco)
    for nome, insieme in blocchi_per_nome.items():
        if len(insieme) > 1:
            raise ClassificaIncoerente(
                f"la fonte manda la classifica '{nome}' in {len(insieme)} blocchi DIVERSI per la stessa "
                f"lega-stagione (due campionati sotto una stagione)")

    # d) righe ripetute dentro la stessa classifica
    pulite: List[Tuple[Any, List[Dict[str, Any]]]] = []
    for _, nome, righe in uniche:
        per_squadra: Dict[int, str] = {}
        tenute: List[Dict[str, Any]] = []
        for r in righe:
            team_block = r.get("team") or {}
            team_id = _parse_int(team_block.get("id"))
            if team_id is None:
                tenute.append(r)
                continue
            impronta_riga = _impronta_riga(r)
            if team_id in per_squadra:
                if per_squadra[team_id] == impronta_riga:
                    continue                      # copia identica della stessa riga
                raise ClassificaIncoerente(
                    f"la squadra {team_id} ({team_block.get('name')}) compare piu' volte nella stessa "
                    f"classifica '{nome}' con risultati diversi (due squadre sotto lo stesso codice)")
            per_squadra[team_id] = impronta_riga
            tenute.append(r)
        pulite.append((nome, tenute))

    # e) etichetta chiara e distinta per i nomi ripetuti
    quante: Dict[Any, int] = {}
    for nome, _ in pulite:
        quante[nome] = quante.get(nome, 0) + 1
    progressivo: Dict[Any, int] = {}
    finali: List[Tuple[Any, List[Dict[str, Any]]]] = []
    for nome, righe in pulite:
        if quante[nome] > 1:
            progressivo[nome] = progressivo.get(nome, 0) + 1
            finali.append((f"{nome} [tabella {progressivo[nome]} di {quante[nome]}]", righe))
        else:
            finali.append((nome, righe))

    # rete di sicurezza: mai due righe con la stessa chiave del vincolo
    chiavi: set = set()
    for nome, righe in finali:
        for r in righe:
            team_id = _parse_int((r.get("team") or {}).get("id"))
            if team_id is None:
                continue
            if (nome, team_id) in chiavi:
                raise ClassificaIncoerente(
                    f"dopo la normalizzazione la squadra {team_id} e' ancora doppia in '{nome}'")
            chiavi.add((nome, team_id))
    return finali


def map_standings_response_to_rows(
    data: Dict[str, Any],
    league_id: int,
    season_year: int,
) -> List[Dict[str, Any]]:
    """
    Mappa il JSON di /standings nella struttura della tabella public.standings.

    Struttura tipica (semplificata) API-FOOTBALL:
    {
      "response": [
        {
          "league": {
            "id": ...,
            "season": ...,
            "standings": [
              [  <-- gruppo A
                {
                  "rank": 1,
                  "team": { "id": ..., "name": ... },
                  "points": ...,
                  "goalsDiff": ...,
                  "group": "Serie A",
                  "form": "...",
                  "description": "...",
                  "all": {
                    "played": ...,
                    "win": ...,
                    "draw": ...,
                    "lose": ...,
                    "goals": { "for": ..., "against": ... }
                  },
                  ...
                },
                ...
              ],
              [  <-- gruppo B (se esiste)
                ...
              ]
            ]
          }
        }
      ]
    }
    """
    rows: List[Dict[str, Any]] = []

    response_list = data.get("response") or []
    logger.info("📌 Numero blocchi 'response' in /standings: %s", len(response_list))

    for standing_group, group_list in normalizza_tabelle_standings(response_list):
        logger.info("      ▶️ Classifica '%s', righe=%s", standing_group, len(group_list))

        for st_row in group_list:
            team_block = st_row.get("team") or {}
            team_id = _parse_int(team_block.get("id"))
            team_name = team_block.get("name")

            all_stats = (st_row.get("all") or {})  # stats generali
            goals_all = (all_stats.get("goals") or {}) if isinstance(all_stats, dict) else {}

            row = {
                "league_id": league_id,
                "season_year": season_year,
                "standing_group": standing_group,
                "rank": _parse_int(st_row.get("rank")),
                "team_id": team_id,
                "team_name": team_name,
                "played": _parse_int(all_stats.get("played")) if isinstance(all_stats, dict) else None,
                "win": _parse_int(all_stats.get("win")) if isinstance(all_stats, dict) else None,
                "draw": _parse_int(all_stats.get("draw")) if isinstance(all_stats, dict) else None,
                "lose": _parse_int(all_stats.get("lose")) if isinstance(all_stats, dict) else None,
                "goals_for": _parse_int(goals_all.get("for")) if isinstance(goals_all, dict) else None,
                "goals_against": _parse_int(goals_all.get("against")) if isinstance(goals_all, dict) else None,
                "goals_diff": _parse_int(st_row.get("goalsDiff")),
                "points": _parse_int(st_row.get("points")),
                "form": st_row.get("form"),
                "description": st_row.get("description"),
                "raw_json": st_row,
            }

            rows.append(row)

    logger.info("📌 Totale righe standings mappate: %s", len(rows))
    return rows


# ========================
# DB helpers
# ========================


def delete_existing_standings(league_id: int, season_year: int) -> None:
    """
    Per idempotenza: cancella le righe esistenti in public.standings
    per (league_id, season_year). Ritenta a passo crescente (25/09/2026,
    ordine utente): se la delete fallisce sempre l'eccezione risale al
    chiamante e NESSUN insert deve seguire, altrimenti restano righe doppie
    (vecchie mai cancellate + nuove).
    """
    supabase = get_supabase()
    logger.info(
        "🧹 Cancellazione standings esistenti per league_id=%s, season_year=%s",
        league_id,
        season_year,
    )

    def _delete() -> None:
        resp = (
            supabase.table("standings")
            .delete()
            .eq("league_id", league_id)
            .eq("season_year", season_year)
            .execute()
        )
        deleted = len(getattr(resp, "data", None) or [])
        logger.info(
            "   🗑️ Righe standings cancellate per league_id=%s, season_year=%s: %s",
            league_id,
            season_year,
            deleted,
        )

    try:
        delete_con_ritentativi(
            _delete,
            etichetta=f"delete standings league_id={league_id} season_year={season_year}",
        )
    except Exception as e:
        logger.error(
            "❌ Cancellazione standings fallita dopo i ritentativi per league_id=%s, season_year=%s: %s",
            league_id,
            season_year,
            e,
        )
        raise


def insert_rows_standings(rows: List[Dict[str, Any]], batch_size: int = 200) -> None:
    """
    Inserisce le righe nella tabella standings, a chunk, con log verboso.
    """
    if not rows:
        logger.info("📭 Nessuna riga standings da inserire.")
        return

    supabase = get_supabase()
    logger.info("📥 Insert standings: %s righe", len(rows))
    start_time = time.time()

    for i in range(0, len(rows), batch_size):
        chunk = rows[i : i + batch_size]
        logger.info(
            "   🚚 Insert standings batch %s (righe %s-%s)...",
            (i // batch_size) + 1,
            i + 1,
            i + len(chunk),
        )
        try:
            resp = supabase.table("standings").insert(chunk).execute()
            data = getattr(resp, "data", None)
            logger.info(
                "   ✅ Insert standings batch %s completato (righe inserite: %s)",
                (i // batch_size) + 1,
                len(data or []),
            )
        except Exception as e:
            logger.error(
                "   ❌ Errore insert standings batch %s: %s",
                (i // batch_size) + 1,
                e,
            )

    elapsed_ms = int((time.time() - start_time) * 1000)
    logger.info("⏱️ Insert standings completato in %sms", elapsed_ms)


# ========================
# Orchestratore standings
# ========================


def backfill_standings_for_league_season(league_id: int, season_year: int) -> None:
    """
    Orchestratore:
      - chiama /standings
      - mappa il JSON in righe
      - cancella le standings esistenti per (league_id, season_year)
      - inserisce le nuove righe
    """
    logger.info(
        "🚀 Inizio backfill standings per league_id=%s, season_year=%s",
        league_id,
        season_year,
    )

    data = fetch_standings_from_api(league_id, season_year)
    if not data:
        logger.warning(
            "⚠️ Nessun dato standings da processare per league_id=%s, season_year=%s",
            league_id,
            season_year,
        )
        return

    rows = map_standings_response_to_rows(data, league_id, season_year)
    if not rows:
        logger.warning(
            "⚠️ Nessuna riga standings mappata per league_id=%s, season_year=%s",
            league_id,
            season_year,
        )
        return

    delete_existing_standings(league_id, season_year)
    insert_rows_standings(rows)

    logger.info(
        "🏁 Backfill standings completato per league_id=%s, season_year=%s (righe inserite: %s)",
        league_id,
        season_year,
        len(rows),
    )


# ========================
# CLI
# ========================


def ask_and_run_cli():
    print("==============================================")
    print("  📊 Backfill standings da API-FOOTBALL")
    print("==============================================")

    try:
        league_input = input("Inserisci league_id (default 4): ").strip()
        league_id = int(league_input) if league_input else 4

        season_input = input("Inserisci season_year (default 2016): ").strip()
        season_year = int(season_input) if season_input else 2016

        print(f"➡️  Userò league_id={league_id}, season_year={season_year}")
    except ValueError:
        print("❌ Input non valido. Usa solo numeri interi per league_id e season_year.")
        return

    backfill_standings_for_league_season(league_id, season_year)


if __name__ == "__main__":
    ask_and_run_cli()
