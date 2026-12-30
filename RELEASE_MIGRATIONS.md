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

The script first reconciles fully verified structural migrations whose tables,
columns, or indexes already exist. It then checks pending schema conflicts,
runs `migrate --noinput`, and runs `collectstatic --noinput`. A partial schema
or unresolved conflict stops the job **before** Django applies any pending migration. Keep a
managed database backup before releasing schema changes; MySQL DDL may not roll
back after a failed migration.

## Existing schema with an unrecorded migration

Do not delete a table or use `--fake-initial` across every app. Django's
`--fake-initial` checks table existence, not the full schema of a `CreateModel`.
To inspect the current database without writing to it, run:

```sh
python manage.py reconcile_existing_schema
```

The release script uses `--record` after the same verification. It records only
pending migrations consisting entirely of supported structural operations:
`CreateModel`, `AddField`, and ordinary field based `AddIndex`. It verifies the
expected objects and schema, including automatic many-to-many tables. The
command is independent of app and migration names. It never runs DDL or changes
business rows; only verified entries are written to `django_migrations`.

When a migration contains data operations, alters or removes fields, has a
partial schema, or fails validation, the command leaves it unrecorded. Inspect
the named migration and schema, then prepare a reviewed forward repair or run
the normal migration where appropriate. Never edit or renumber a migration that
was already deployed.
