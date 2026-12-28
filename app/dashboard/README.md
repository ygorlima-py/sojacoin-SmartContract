# Dashboard

The company/workspace dashboard (`CompanyHomeView` at `/dashboard/<company_id>/`)
is the landing view after sign-in, self-service signup, workspace creation, or
invitation acceptance. Access is always validated server-side via
`CompanyAccessMixin`.

## Workspace-aware summary (`build_home_snapshot`)

`dashboard/services/` (`summary.py` and `types.py`) builds operational metrics, pending tasks, recent
warehouse receipts (when the user has warehouse receiving permission), and
quick navigation links strictly scoped to `self.company` and `self.membership`:

- Respects unified visibility rules (`ALL_UNITS`, `SELECTED_UNITS`, `OWN_RECORDS`)
  across Barter orders, CPRs, contracts, producers, and Geomonitoring plots.
- Adapts cleanly to `Company.WorkspaceType.PERSONAL` workspaces by keeping
  core links (`Pedidos em barter`, `Contratos Trading`, `CPRs`, `Participantes`,
  `Fazendas e Talhões`) active with zero `Unit`s while hiding corporate-only
  `Unidades` and `Equipe e permissões` shortcuts.

Run the focused tests from `app/` with:

```sh
python manage.py test dashboard
```
