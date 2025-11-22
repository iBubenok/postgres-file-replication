-- Создание служебной схемы и таблиц журнала/состояния
CREATE SCHEMA IF NOT EXISTS replication;

CREATE TABLE IF NOT EXISTS replication.settings (
    id smallint PRIMARY KEY DEFAULT 1,
    enabled boolean NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO replication.settings (id, enabled)
VALUES (1, true)
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS replication.change_log (
    id bigserial PRIMARY KEY,
    change_time timestamptz NOT NULL DEFAULT now(),
    kind text NOT NULL CHECK (kind IN ('DDL', 'DML')),
    operation text,
    schema_name text,
    table_name text,
    primary_key jsonb,
    row_before jsonb,
    row_after jsonb,
    ddl_sql text,
    txid bigint NOT NULL DEFAULT txid_current()
);

CREATE INDEX IF NOT EXISTS change_log_time_idx ON replication.change_log (change_time DESC);

CREATE TABLE IF NOT EXISTS replication.export_state (
    id smallint PRIMARY KEY DEFAULT 1,
    last_exported_id bigint NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO replication.export_state (id, last_exported_id)
VALUES (1, 0)
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS replication.applied_change_ids (
    id bigint PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);

-- Вспомогательные функции
CREATE OR REPLACE FUNCTION replication.is_enabled() RETURNS boolean AS $$
DECLARE
    flag boolean;
BEGIN
    SELECT enabled INTO flag FROM replication.settings WHERE id = 1;
    IF flag IS NULL THEN
        RETURN false;
    END IF;
    RETURN flag;
END;
$$ LANGUAGE plpgsql STABLE;

CREATE OR REPLACE FUNCTION replication.ensure_setting(enabled boolean) RETURNS void AS $$
BEGIN
    INSERT INTO replication.settings (id, enabled)
    VALUES (1, enabled)
    ON CONFLICT (id) DO UPDATE SET enabled = EXCLUDED.enabled, updated_at = now();
END;
$$ LANGUAGE plpgsql;

-- Утилита для формирования JSON первичного ключа
CREATE OR REPLACE FUNCTION replication.build_pk_json(row_data jsonb, relid oid) RETURNS jsonb AS $$
DECLARE
    cols text[];
    col text;
    pk jsonb := '{}'::jsonb;
BEGIN
    SELECT array_agg(a.attname ORDER BY a.attnum)
    INTO cols
    FROM pg_index i
    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
    WHERE i.indrelid = relid AND i.indisprimary
    GROUP BY i.indrelid;

    IF cols IS NULL THEN
        RETURN NULL;
    END IF;

    FOREACH col IN ARRAY cols LOOP
        pk := pk || jsonb_build_object(col, row_data -> col);
    END LOOP;
    RETURN pk;
END;
$$ LANGUAGE plpgsql;

-- Универсальный триггер для DML
CREATE OR REPLACE FUNCTION replication.log_dml_change() RETURNS trigger AS $$
DECLARE
    row_before jsonb;
    row_after jsonb;
    pk jsonb;
    current_row jsonb;
BEGIN
    IF current_setting('session_replication_role', true) = 'replica' THEN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        ELSE
            RETURN NEW;
        END IF;
    END IF;

    IF NOT replication.is_enabled() THEN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        ELSE
            RETURN NEW;
        END IF;
    END IF;

    IF TG_OP = 'INSERT' THEN
        row_before := NULL;
        row_after := to_jsonb(NEW);
        current_row := row_after;
    ELSIF TG_OP = 'DELETE' THEN
        row_before := to_jsonb(OLD);
        row_after := NULL;
        current_row := row_before;
    ELSE
        row_before := to_jsonb(OLD);
        row_after := to_jsonb(NEW);
        current_row := row_after;
    END IF;

    pk := replication.build_pk_json(current_row, TG_RELID);

    INSERT INTO replication.change_log(
        change_time, kind, operation, schema_name, table_name,
        primary_key, row_before, row_after, ddl_sql, txid
    ) VALUES (
        now(), 'DML', TG_OP, TG_TABLE_SCHEMA, TG_TABLE_NAME,
        pk, row_before, row_after, NULL, txid_current()
    );

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    ELSE
        RETURN NEW;
    END IF;
END;
$$ LANGUAGE plpgsql;

-- Функция установки триггеров на таблицу
CREATE OR REPLACE FUNCTION replication.ensure_table_trigger(schema_name text, table_name text) RETURNS void AS $$
DECLARE
    full_name text := quote_ident(schema_name) || '.' || quote_ident(table_name);
    trigger_name text;
    op text;
BEGIN
    IF schema_name = 'replication' THEN
        RETURN;
    END IF;

    FOR op IN SELECT unnest(ARRAY['INSERT','UPDATE','DELETE']) LOOP
        trigger_name := format('replication_%s_%s_%s_trg', schema_name, table_name, lower(op));
        IF NOT EXISTS (
            SELECT 1 FROM pg_trigger WHERE tgname = trigger_name AND tgrelid = full_name::regclass
        ) THEN
            EXECUTE format(
                'CREATE TRIGGER %I AFTER %s ON %s FOR EACH ROW EXECUTE FUNCTION replication.log_dml_change()',
                trigger_name, op, full_name
            );
        END IF;
    END LOOP;
END;
$$ LANGUAGE plpgsql;

-- Массовая установка триггеров для всех пользовательских таблиц
CREATE OR REPLACE FUNCTION replication.install_triggers_for_existing_tables() RETURNS void AS $$
DECLARE
    rec record;
BEGIN
    FOR rec IN
        SELECT n.nspname AS schema_name, c.relname AS table_name
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind = 'r'
          AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'replication')
    LOOP
        PERFORM replication.ensure_table_trigger(rec.schema_name, rec.table_name);
    END LOOP;
END;
$$ LANGUAGE plpgsql;

-- Формирование DDL по объекту из pg_event_trigger_ddl_commands
CREATE OR REPLACE FUNCTION replication.render_ddl(p_rec record) RETURNS text AS $$
DECLARE
    ddl text;
    table_only text;
    seq record;
    enum_labels text;
    typ_id oid;
    conrel regclass;
BEGIN
    IF p_rec.object_type = 'table' AND p_rec.schema_name IS NOT NULL THEN
        table_only := split_part(p_rec.object_identity, '.', 2);
        RETURN replication.build_table_ddl(p_rec.schema_name, table_only);
    ELSIF p_rec.object_type = 'sequence' AND p_rec.schema_name IS NOT NULL THEN
        SELECT * INTO seq FROM pg_sequences WHERE schemaname = p_rec.schema_name AND sequencename = split_part(p_rec.object_identity, '.', 2);
        IF FOUND THEN
            ddl := format(
                'CREATE SEQUENCE %I.%I AS %s START WITH %s INCREMENT BY %s MINVALUE %s MAXVALUE %s CACHE %s%s',
                seq.schemaname, seq.sequencename, seq.data_type,
                seq.start_value, seq.increment_by, seq.min_value, seq.max_value, seq.cache_size,
                CASE WHEN seq.cycle THEN ' CYCLE' ELSE '' END
            );
            RETURN ddl;
        END IF;
    ELSIF p_rec.object_type = 'index' THEN
        SELECT pg_get_indexdef(p_rec.objid) INTO ddl;
        IF ddl IS NOT NULL THEN
            RETURN ddl;
        END IF;
    ELSIF p_rec.object_type = 'trigger' THEN
        SELECT pg_get_triggerdef(p_rec.objid, true) INTO ddl;
        IF ddl IS NOT NULL THEN
            RETURN ddl;
        END IF;
    ELSIF p_rec.object_type = 'view' THEN
        ddl := format(
            'CREATE VIEW %I AS %s',
            p_rec.object_identity,
            pg_get_viewdef(p_rec.objid, true)
        );
        RETURN ddl;
    ELSIF p_rec.object_type = 'materialized view' THEN
        ddl := format(
            'CREATE MATERIALIZED VIEW %I AS %s',
            p_rec.object_identity,
            pg_get_viewdef(p_rec.objid, true)
        );
        RETURN ddl;
    ELSIF p_rec.object_type = 'function' THEN
        SELECT pg_get_functiondef(p_rec.objid) INTO ddl;
        IF ddl IS NOT NULL THEN
            RETURN ddl;
        END IF;
    ELSIF p_rec.object_type = 'schema' THEN
        ddl := format('CREATE SCHEMA IF NOT EXISTS %I', p_rec.object_identity);
        RETURN ddl;
    ELSIF p_rec.object_type = 'type' THEN
        typ_id := p_rec.objid;
        IF EXISTS (
            SELECT 1 FROM pg_type t WHERE t.oid = typ_id AND t.typtype = 'e'
        ) THEN
            SELECT string_agg(quote_literal(enumlabel), ', ' ORDER BY enumsortorder)
            INTO enum_labels
            FROM pg_enum WHERE enumtypid = typ_id;
            RETURN format('CREATE TYPE %I AS ENUM (%s)', p_rec.object_identity, enum_labels);
        END IF;
    ELSIF p_rec.object_type IN ('constraint', 'domain constraint') THEN
        SELECT conrelid INTO conrel FROM pg_constraint WHERE oid = p_rec.objid;
        IF conrel IS NOT NULL THEN
            SELECT pg_get_constraintdef(p_rec.objid, true) INTO ddl;
            IF ddl IS NOT NULL THEN
                RETURN format('ALTER TABLE %s ADD CONSTRAINT %I %s', conrel::text, p_rec.object_identity, ddl);
            END IF;
        END IF;
    END IF;

    RETURN format('%s %s', p_rec.command_tag, p_rec.object_identity);
END;
$$ LANGUAGE plpgsql;

-- Генерация простого CREATE TABLE на основе системного каталога
CREATE OR REPLACE FUNCTION replication.build_table_ddl(p_schema text, p_table text) RETURNS text AS $$
DECLARE
    cols text := '';
    first boolean := true;
    colrec record;
    pk_cols text;
BEGIN
    FOR colrec IN
        SELECT column_name, data_type, is_nullable, column_default
        FROM information_schema.columns
        WHERE table_schema = p_schema AND table_name = p_table
        ORDER BY ordinal_position
    LOOP
        cols := cols || CASE WHEN first THEN '' ELSE ', ' END ||
            format('%I %s%s%s',
                   colrec.column_name,
                   colrec.data_type,
                   CASE WHEN colrec.is_nullable = 'NO' THEN ' NOT NULL' ELSE '' END,
                   CASE WHEN colrec.column_default IS NOT NULL THEN ' DEFAULT ' || colrec.column_default ELSE '' END);
        first := false;
    END LOOP;

    SELECT string_agg(format('%I', a.attname), ', ')
    INTO pk_cols
    FROM pg_index i
    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
    WHERE i.indrelid = format('%I.%I', p_schema, p_table)::regclass
      AND i.indisprimary;

    IF pk_cols IS NOT NULL THEN
        cols := cols || format(', PRIMARY KEY (%s)', pk_cols);
    END IF;

    RETURN format('CREATE TABLE %I.%I (%s)', p_schema, p_table, cols);
END;
$$ LANGUAGE plpgsql;

-- Event trigger для DDL
CREATE OR REPLACE FUNCTION replication.log_ddl_change() RETURNS event_trigger AS $$
DECLARE
    rec record;
    obj_name text;
    table_only text;
    ddl_text text;
BEGIN
    IF current_setting('session_replication_role', true) = 'replica' THEN
        RETURN;
    END IF;

    IF NOT replication.is_enabled() THEN
        RETURN;
    END IF;

    FOR rec IN SELECT * FROM pg_event_trigger_ddl_commands() LOOP
        IF rec.schema_name = 'replication' THEN
            CONTINUE;
        END IF;

        obj_name := rec.object_identity;
        ddl_text := replication.render_ddl(rec);
        INSERT INTO replication.change_log(
            change_time, kind, operation, schema_name, table_name,
            primary_key, row_before, row_after, ddl_sql, txid
        ) VALUES (
            now(), 'DDL', rec.command_tag, rec.schema_name, obj_name,
            NULL, NULL, NULL, ddl_text, txid_current()
        );

        IF rec.object_type = 'table' AND rec.schema_name IS NOT NULL THEN
            table_only := split_part(rec.object_identity, '.', 2);
            IF table_only IS NOT NULL AND table_only <> '' THEN
                PERFORM replication.ensure_table_trigger(rec.schema_name, table_only);
            END IF;
        END IF;
    END LOOP;
END;
$$ LANGUAGE plpgsql;

-- Установка event trigger
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_event_trigger WHERE evtname = 'replication_ddl_logger'
    ) THEN
        CREATE EVENT TRIGGER replication_ddl_logger
            ON ddl_command_end
            EXECUTE PROCEDURE replication.log_ddl_change();
    END IF;
END;
$$;

-- Первичная установка триггеров
SELECT replication.install_triggers_for_existing_tables();
