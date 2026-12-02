-- =====================================================================
-- Orologio notturno delle action: RITENTATIVI del lancio (02/12/2026)
-- =====================================================================
-- PERCHE'. La notte del 02/12/2026 alle 00:12 UTC l'orologio ha chiesto a
-- GitHub di lanciare il Daily e GitHub ha risposto "HTTP 502 Server Error"
-- (guasto temporaneo suo). L'orologio fa UN solo tentativo al giorno
-- (guardia public.lanci_action), quindi il primo anello non e' partito e
-- tutta la catena notturna (9 workflow) e' rimasta ferma.
--
-- COSA FA. Aggiunge un job pg_cron (ogni 5 minuti fra le 00:00 e le 01:55
-- UTC) che riprova il lancio quando l'errore e' di GitHub o di rete:
--   - errore TEMPORANEO = HTTP 5xx, HTTP 429, timeout, nessuna risposta.
--   - al massimo 3 ritentativi (4 lanci in tutto), ad attesa crescente:
--     10, 20 e 30 minuti dall'ultimo lancio (circa 00:30, 00:55, 01:30 UTC).
--   - PRIMA di ogni ritentativo chiede a GitHub se la run di oggi esiste
--     gia' (un 502 puo' aver creato la run lo stesso): se esiste NON
--     rilancia (stessa regola della staffetta passa_testimone.sh). Se lo
--     stato non si legge NON rilancia alla cieca: richiede al giro dopo.
--   - errore DEFINITIVO (401/403/404/422: token, permessi, file, input)
--     = nessun ritentativo: riprovare non serve, resta l'allarme.
--   - finiti i 3 ritentativi: allarme CRITICAL ACTION_NON_PARTITA.
--
-- COSA NON TOCCA. Le funzioni e i 4 job della migrazione
-- orologio_action_notturne_2026-10-09.sql restano identici: il primo
-- lancio (00:12) e la sua verifica (00:15) funzionano come prima. Questa
-- migrazione aggiunge 3 colonne, 1 funzione e 1 job. Nessun segreto qui:
-- il token resta nel Vault (github_actions_dispatch).
--
-- COME SI TOGLIE: select cron.unschedule('orologio_ritenta_lancio');
-- =====================================================================

DO $$
BEGIN
    IF to_regclass('public.lanci_action') IS NULL THEN
        RAISE EXCEPTION 'manca public.lanci_action: applicare prima migrations/orologio_action_notturne_2026-10-09.sql';
    END IF;
END;
$$;

-- ---------------------------------------------------------------------
-- 1) stato dei ritentativi sulla riga del lancio
-- ---------------------------------------------------------------------
ALTER TABLE public.lanci_action
    ADD COLUMN IF NOT EXISTS tentativi            int         NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS ultimo_tentativo_at  timestamptz,
    ADD COLUMN IF NOT EXISTS controllo_request_id bigint;

COMMENT ON COLUMN public.lanci_action.tentativi IS
    'Lanci chiesti a GitHub per questa riga: 1 = solo il primo; massimo 4 (3 ritentativi).';
COMMENT ON COLUMN public.lanci_action.ultimo_tentativo_at IS
    'Ora dell''ultimo ritentativo (NULL = solo il primo lancio, vale chiesto_at).';
COMMENT ON COLUMN public.lanci_action.controllo_request_id IS
    'Richiesta pg_net in corso che chiede a GitHub se la run di oggi esiste gia'' (NULL = nessuna).';


-- ---------------------------------------------------------------------
-- 2) ritenta_lancio_action: un passo per chiamata, per ogni lancio di
--    oggi non ancora accettato. Rilanciabile quante volte si vuole.
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.ritenta_lancio_action()
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    c_max_ritentativi CONSTANT int := 3;
    c_repo            CONSTANT text := 'Dani91x/python-database-automation';
    v_giorno  date := (now() AT TIME ZONE 'UTC')::date;
    r         record;
    h         record;
    v_trovata boolean;
    v_ultimo  timestamptz;
    v_token   text;
    v_req     bigint;
    v_json    jsonb;
    v_quante  int;
    v_temporaneo boolean;
    v_motivo  text;
    v_esiti   text[] := ARRAY[]::text[];
BEGIN
    FOR r IN
        SELECT * FROM public.lanci_action la
         WHERE la.giorno = v_giorno
           AND la.workflow_file LIKE '%.yml'
           AND la.request_id IS NOT NULL
           AND coalesce(la.esito_http, 0) NOT IN (200, 204)
           AND coalesce(la.errore, '') NOT LIKE 'DEFINITIVO%'
         ORDER BY la.chiesto_at
    LOOP
        v_ultimo := coalesce(r.ultimo_tentativo_at, r.chiesto_at);
        -- un lancio giovane non si giudica: pg_net e GitHub hanno bisogno di tempo
        IF now() - v_ultimo < interval '4 minutes' THEN
            v_esiti := v_esiti || format('%s: lancio troppo recente, aspetto', r.workflow_file);
            CONTINUE;
        END IF;

        -- (C) c'e' una domanda in corso "la run di oggi esiste gia'?": si legge la risposta
        IF r.controllo_request_id IS NOT NULL THEN
            SELECT x.status_code, x.content INTO h
              FROM net._http_response x WHERE x.id = r.controllo_request_id;
            v_trovata := FOUND;
            v_json := NULL;
            IF v_trovata AND h.status_code = 200 THEN
                BEGIN
                    v_json := h.content::jsonb;
                EXCEPTION WHEN OTHERS THEN
                    v_json := NULL;
                END;
            END IF;
            IF v_json IS NULL OR (v_json ->> 'total_count') IS NULL
               OR (v_json ->> 'total_count') !~ '^[0-9]+$' THEN
                -- stato illeggibile: NON si rilancia alla cieca, si richiede al giro dopo
                UPDATE public.lanci_action la SET controllo_request_id = NULL
                 WHERE la.giorno = r.giorno AND la.workflow_file = r.workflow_file;
                v_esiti := v_esiti || format('%s: stato delle run illeggibile, richiedo al prossimo giro', r.workflow_file);
                CONTINUE;
            END IF;
            v_quante := (v_json ->> 'total_count')::int;
            IF v_quante > 0 THEN
                UPDATE public.lanci_action la
                   SET esito_http = 204, errore = NULL, controllo_request_id = NULL
                 WHERE la.giorno = r.giorno AND la.workflow_file = r.workflow_file;
                PERFORM public._orologio_allarme('INFO', 'ACTION_PARTITA',
                    format('Orologio notturno: %s del %s risulta PARTITO su GitHub nonostante '
                           'l''errore sul lancio (tentativo %s): nessun ritentativo, l''allarme '
                           'ACTION_NON_PARTITA precedente e'' superato.',
                           r.workflow_file, r.giorno, r.tentativi));
                v_esiti := v_esiti || format('%s: run gia'' presente, nessun rilancio', r.workflow_file);
                CONTINUE;
            END IF;

            -- nessuna run oggi: si rilancia
            v_token := public._orologio_token();
            IF v_token IS NULL THEN
                UPDATE public.lanci_action la
                   SET errore = 'DEFINITIVO: token assente nel Vault al ritentativo', controllo_request_id = NULL
                 WHERE la.giorno = r.giorno AND la.workflow_file = r.workflow_file;
                PERFORM public._orologio_allarme('CRITICAL', 'ACTION_NON_PARTITA',
                    format('Orologio notturno: ritentativo di %s del %s impossibile: token GitHub '
                           'assente nel Vault. Lanciare a mano da GitHub con catena=true.',
                           r.workflow_file, r.giorno));
                v_esiti := v_esiti || format('%s: token assente', r.workflow_file);
                CONTINUE;
            END IF;
            BEGIN
                v_req := net.http_post(
                    url := format('https://api.github.com/repos/%s/actions/workflows/%s/dispatches',
                                  c_repo, r.workflow_file),
                    body := jsonb_build_object('ref', 'master', 'inputs', jsonb_build_object('catena', 'true')),
                    params := '{}'::jsonb,
                    headers := public._orologio_intestazioni(v_token),
                    timeout_milliseconds := 20000
                );
            EXCEPTION WHEN OTHERS THEN
                -- pg_net non accoda: si riprova al giro dopo (resta lo stesso numero di tentativi)
                UPDATE public.lanci_action la SET controllo_request_id = NULL
                 WHERE la.giorno = r.giorno AND la.workflow_file = r.workflow_file;
                v_esiti := v_esiti || format('%s: pg_net non accoda il ritentativo (%s)', r.workflow_file, left(SQLERRM, 100));
                CONTINUE;
            END;
            UPDATE public.lanci_action la
               SET request_id = v_req, tentativi = la.tentativi + 1, ultimo_tentativo_at = now(),
                   controllo_request_id = NULL, esito_http = NULL, errore = NULL
             WHERE la.giorno = r.giorno AND la.workflow_file = r.workflow_file;
            PERFORM public._orologio_allarme('WARN', 'ACTION_RITENTATA',
                format('Orologio notturno: %s del %s RILANCIATO, ritentativo %s di %s '
                       '(errore temporaneo di GitHub o di rete sul lancio precedente).',
                       r.workflow_file, r.giorno, r.tentativi, c_max_ritentativi));
            v_esiti := v_esiti || format('%s: rilanciato (ritentativo %s di %s, pg_net request_id %s)',
                                         r.workflow_file, r.tentativi, c_max_ritentativi, v_req);
            CONTINUE;
        END IF;

        -- (A) si legge la risposta dell'ultimo lancio
        SELECT x.status_code, x.timed_out, x.error_msg, x.content INTO h
          FROM net._http_response x WHERE x.id = r.request_id;
        v_trovata := FOUND;
        IF v_trovata AND h.status_code IN (200, 204) THEN
            UPDATE public.lanci_action la SET esito_http = h.status_code, errore = NULL
             WHERE la.giorno = r.giorno AND la.workflow_file = r.workflow_file;
            IF r.tentativi > 1 THEN
                PERFORM public._orologio_allarme('INFO', 'ACTION_PARTITA',
                    format('Orologio notturno: %s del %s ACCETTATO da GitHub al ritentativo %s di %s: '
                           'l''allarme ACTION_NON_PARTITA precedente e'' superato.',
                           r.workflow_file, r.giorno, r.tentativi - 1, c_max_ritentativi));
            END IF;
            v_esiti := v_esiti || format('%s: accettato (HTTP %s)', r.workflow_file, h.status_code);
            CONTINUE;
        END IF;

        v_temporaneo := NOT v_trovata
                        OR coalesce(h.timed_out, false)
                        OR h.status_code IS NULL
                        OR h.status_code >= 500
                        OR h.status_code = 429;
        v_motivo := CASE WHEN NOT v_trovata THEN 'nessuna risposta di pg_net'
                         ELSE format('HTTP %s%s: %s', coalesce(h.status_code::text, 'nessuno'),
                                     CASE WHEN coalesce(h.timed_out, false) THEN ' (timeout)' ELSE '' END,
                                     left(coalesce(h.error_msg, h.content, ''), 200)) END;

        IF NOT v_temporaneo THEN
            -- 401/403/404/422...: riprovare non serve. Sul PRIMO lancio l'allarme lo ha gia'
            -- scritto verifica_lancio_action (riga con errore valorizzato): qui solo sui ritentativi.
            IF r.tentativi > 1 OR r.errore IS NULL THEN
                PERFORM public._orologio_allarme('CRITICAL', 'ACTION_NON_PARTITA',
                    left(format('Orologio notturno: GitHub NON ha accettato %s del %s (lancio %s): %s. '
                                'Errore non temporaneo: nessun ritentativo. Lanciare a mano da GitHub '
                                'con catena=true.', r.workflow_file, r.giorno, r.tentativi, v_motivo), 1000));
            END IF;
            UPDATE public.lanci_action la
               SET esito_http = h.status_code, errore = left('DEFINITIVO: ' || v_motivo, 500)
             WHERE la.giorno = r.giorno AND la.workflow_file = r.workflow_file;
            v_esiti := v_esiti || format('%s: errore non temporaneo, nessun ritentativo', r.workflow_file);
            CONTINUE;
        END IF;

        IF r.tentativi > c_max_ritentativi THEN
            UPDATE public.lanci_action la
               SET esito_http = h.status_code,
                   errore = left(format('DEFINITIVO dopo %s ritentativi: %s', c_max_ritentativi, v_motivo), 500)
             WHERE la.giorno = r.giorno AND la.workflow_file = r.workflow_file;
            PERFORM public._orologio_allarme('CRITICAL', 'ACTION_NON_PARTITA',
                left(format('Orologio notturno: %s del %s NON partito dopo %s ritentativi (ultimo esito: %s). '
                            'La catena notturna e'' ferma: lanciare a mano da GitHub con catena=true.',
                            r.workflow_file, r.giorno, c_max_ritentativi, v_motivo), 1000));
            v_esiti := v_esiti || format('%s: ritentativi finiti, allarme scritto', r.workflow_file);
            CONTINUE;
        END IF;

        -- attesa crescente: 10, 20, 30 minuti dall'ultimo lancio
        IF now() - v_ultimo < make_interval(mins => 10 * r.tentativi) THEN
            v_esiti := v_esiti || format('%s: errore temporaneo (%s), ritentativo %s non prima di %s min dall''ultimo lancio',
                                         r.workflow_file, left(v_motivo, 60), r.tentativi, 10 * r.tentativi);
            CONTINUE;
        END IF;

        -- (B) prima di rilanciare si chiede a GitHub se la run di oggi esiste gia'
        v_token := public._orologio_token();
        IF v_token IS NULL THEN
            v_esiti := v_esiti || format('%s: token assente, nessun controllo', r.workflow_file);
            CONTINUE;
        END IF;
        BEGIN
            v_req := net.http_get(
                url := format('https://api.github.com/repos/%s/actions/workflows/%s/runs', c_repo, r.workflow_file),
                params := jsonb_build_object('created', '>=' || to_char(v_giorno, 'YYYY-MM-DD'),
                                             'event', 'workflow_dispatch', 'per_page', '1'),
                headers := public._orologio_intestazioni(v_token),
                timeout_milliseconds := 20000
            );
        EXCEPTION WHEN OTHERS THEN
            v_esiti := v_esiti || format('%s: pg_net non accoda il controllo (%s)', r.workflow_file, left(SQLERRM, 100));
            CONTINUE;
        END;
        UPDATE public.lanci_action la SET controllo_request_id = v_req
         WHERE la.giorno = r.giorno AND la.workflow_file = r.workflow_file;
        v_esiti := v_esiti || format('%s: errore temporaneo (%s), chiesto a GitHub se la run esiste gia'' (pg_net request_id %s)',
                                     r.workflow_file, left(v_motivo, 60), v_req);
    END LOOP;

    IF cardinality(v_esiti) = 0 THEN
        RETURN format('ritentativi del %s: niente da fare', v_giorno);
    END IF;
    RETURN format('ritentativi del %s: %s', v_giorno, array_to_string(v_esiti, '; '));
END;
$$;

REVOKE ALL ON FUNCTION public.ritenta_lancio_action() FROM public, anon, authenticated, service_role;


-- ---------------------------------------------------------------------
-- 3) il job pg_cron: ogni 5 minuti fra le 00:00 e le 01:55 UTC. Prima delle
--    00:12 non c'e' la riga del giorno e non fa nulla. Idempotente.
-- ---------------------------------------------------------------------
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM cron.job WHERE jobname = 'orologio_ritenta_lancio') THEN
        PERFORM cron.unschedule('orologio_ritenta_lancio');
    END IF;
    PERFORM cron.schedule('orologio_ritenta_lancio', '*/5 0-1 * * *',
        $cmd$SELECT public.ritenta_lancio_action();$cmd$);
END;
$$;

-- controllo finale (si legge nel risultato del SQL editor)
SELECT jobname, schedule, command, active FROM cron.job WHERE jobname LIKE 'orologio%' ORDER BY jobname;
