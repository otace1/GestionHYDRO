# Release migrations

Run database migrations in **one** release job before starting the new web and
Celery versions. The web entrypoint does not migrate; concurrent web instances
must not race to change the schema. Do not generate migrations during a build or
at startup. Commit reviewed migration files with the application code.

## DigitalOcean App Platform job

Use one `prepare-release` job with this run command:

```sh
sh /scripts/prepare-release.sh
```

The script checks migration history and pending table, column, and index
creations, then runs `migrate --noinput` and `collectstatic --noinput`. A schema
conflict stops the job **before** Django applies any pending migration. Keep a
managed database backup before releasing schema changes; MySQL DDL may not roll
back after a failed migration.

## Existing table with an unrecorded initial migration

Do not delete the table or use `--fake-initial` across every app. Django's
`--fake-initial` checks table existence, not the full schema of a `CreateModel`.
For the current `app_settings_reportconfiguration` case, run the read-only check
against the same database as the release job:

```sh
python manage.py reconcile_initial_migration app_settings 0001_initial
```

It checks the main table and its two many-to-many tables, their required
columns, types, nullability, primary keys, and named constraints. If it reports
`Verified`, take a database backup and record this specific initial migration:

```sh
python manage.py reconcile_initial_migration app_settings 0001_initial --record
```

This changes only `django_migrations`; it does not change business tables or
rows. Then rerun the normal release job. The command is safe to rerun: it
reports when a migration is already recorded or when no initial tables exist.
It refuses partial or mismatched schema, pending dependencies, and migrations
that contain operations other than `CreateModel`. Those cases require a
reviewed forward migration or a verified database repair.

For later releases, run the normal job without any reconciliation command. If
the preflight detects another conflict, inspect the named migration and schema
before changing migration history. Never edit or renumber a migration that was
already deployed.
