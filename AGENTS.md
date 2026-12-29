# GestionHYDRO project context

## Purpose and architecture

GestionHYDRO (TrackFlow+) is a French-language Django 4.2 application for tracking hydrocarbon cargo through registration, control, laboratory analysis, inspection, unloading, and financial reconciliation. `enreg.models.Cargaison` is the central record. The web UI uses Django templates; `api/` exposes mobile endpoints. Operational data uses MySQL. Celery uses Redis for background jobs, and `analytics/` routes warehouse models to a separate PostgreSQL database.

## Where to look

- `hydrocarbures/`: settings, root URL routing, and Celery setup.
- `enreg/`: cargo registration, reference data, the core models, and certificate verification.
- `shydro/`: Hydro requisition, dossier numbering, regularization, and dashboards.
- `entrepot/`: sampling, tank and seal inspection, and unloading.
- `labo/`: sample reception, analysis, validation, and quality certificates.
- `facturations/`: liquidation, payment, and volume reconciliation.
- `ads/`: administration, statistics, reports, and exports.
- `accounts/`: custom user, roles, assignments, signatures, and activity/audit logs.
- `app_settings/`: configurable activity reports; `analytics/`: warehouse synchronization.
- `api/`: REST endpoints and JWT authentication for the mobile application.

## Cargo workflow

The usual path is registration (`En attente requisition`) -> Hydro requisition (`En attente d'echantillonage`) -> sampling (`Echantillonner`) -> lab reception and analysis (`Analyse Labo en cours`) -> validation -> conforming or nonconforming decision -> inspection/unloading -> liquidation and payment reconciliation. This is a guide, not an exhaustive state machine: transitions and exceptions such as reanalysis and regularization are implemented across several view modules. Check the relevant code before changing a transition.

## Working conventions

- Read only the relevant modules for the requested task; use this file as orientation, not as a substitute for current code.
- Preserve existing French business terms and persisted state strings unless a coordinated change updates every reader and writer.
- Check role and location assignments when changing access to cargo; web and mobile paths may implement the same operation separately.
- Check `Cargaison` and its related one-to-one records when changing a workflow step. Some cargo fields are denormalized from related records.
- Keep migration changes deliberate. Verify migration history before creating, deleting, or renumbering migrations.
- Do not copy secrets from `.env`, `.env.prod`, or `k8s/config/prod.env` into code, tests, documentation, or tool output.
- Preserve unrelated working-tree changes. This repository may contain uncommitted work.

## Verification and deployment

- Use `python manage.py check --settings=hydrocarbures.test_settings` for a Django configuration check when the local environment supports it.
- Use targeted Django tests for affected apps, then broader tests when the change crosses workflows. `hydrocarbures/test_settings.py` uses an in-memory SQLite default database; warehouse behavior may need separate verification.
- Local services are defined in `docker-compose.yml`; container setup is in `Dockerfile`, and Kubernetes manifests are under `k8s/`.
- `deployment-guide.md` describes an older deployment sequence; verify commands and paths against current manifests before using it.
