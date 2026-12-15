"""Django management command wrapping `layer_sync` for manual or cron execution."""

from django.core.management.base import BaseCommand, CommandError, CommandParser

from geomonitoring.exceptions import GeomonitoringError
from geomonitoring.models import ReferenceGeoLayerPolygon
from geomonitoring.services.layer_sync import (
    import_reference_layer_from_file,
    sync_all_reference_layers,
)
from geomonitoring.types import GeoLayerBatchProgress


class Command(BaseCommand):
    """Synchronize public socio-environmental polygons into PostGIS (`ReferenceGeoLayerPolygon`)."""

    help = "Sincroniza camadas públicas (IBAMA, PRODES, CAR, FUNAI, ICMBio) para o PostGIS local."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--layer",
            action="append",
            dest="layers",
            choices=ReferenceGeoLayerPolygon.LayerType.values,
            help="Camada específica para sincronizar (pode ser repetida).",
        )
        parser.add_argument(
            "--all",
            action="store_true",
            dest="sync_all",
            help="Sincroniza todas as camadas configuradas.",
        )
        parser.add_argument(
            "--uf",
            action="append",
            dest="ufs",
            help="Sigla UF para filtrar a sincronização (ex.: --uf MT --uf GO).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Limite máximo de feições por camada (útil para testes rápidos).",
        )
        parser.add_argument(
            "--start-index",
            type=int,
            default=0,
            dest="start_index",
            help="Deslocamento inicial WFS (`startIndex`) para retomar uma sincronização.",
        )
        parser.add_argument(
            "--file",
            dest="local_file",
            default=None,
            help="Caminho de arquivo local (.gpkg/.geojson/.kml/.kmz/.zip) para importar em uma camada.",
        )
        parser.add_argument(
            "--deactivate-missing",
            action="store_true",
            dest="deactivate_missing",
            help="Marca como inativos (is_active=False) polígonos ausentes em sincronizações completas.",
        )

    def handle(self, *args, **options) -> None:
        layers = options.get("layers")
        sync_all = bool(options.get("sync_all"))
        ufs = options.get("ufs")
        limit = options.get("limit")
        start_index = int(options.get("start_index") or 0)
        local_file = options.get("local_file")
        deactivate_missing = bool(options.get("deactivate_missing"))

        def _emit_batch_progress(progress: GeoLayerBatchProgress) -> None:
            uf_label = f" ({progress.state_uf})" if progress.state_uf else ""
            self.stdout.write(
                f"[{progress.layer}{uf_label}] lote {progress.batch_number}: "
                f"+{progress.batch_fetched} feições "
                f"(criados={progress.batch_created}, atualizados={progress.batch_updated}) "
                f"| acumulado={progress.total_fetched}"
            )
            self.stdout.flush()

        if start_index < 0:
            raise CommandError("`--start-index` não pode ser negativo.")

        if local_file:
            if sync_all or not layers or len(layers) != 1:
                raise CommandError("Com `--file`, informe exatamente uma camada via `--layer`.")
            if limit is not None:
                raise CommandError("Não combine `--file` com `--limit`.")
            if start_index > 0:
                raise CommandError("Não combine `--file` com `--start-index`.")
            target_uf = ufs[0] if ufs else ""
            if ufs and len(ufs) > 1:
                raise CommandError("Com `--file`, informe no máximo uma `--uf`.")
            try:
                result = import_reference_layer_from_file(
                    layer=layers[0],
                    file_source=local_file,
                    state_uf=target_uf,
                    deactivate_missing=deactivate_missing,
                    progress_callback=_emit_batch_progress,
                )
            except GeomonitoringError as exc:
                raise CommandError(exc.message) from exc

            self.stdout.write(
                self.style.SUCCESS(
                    f"[{result.layer}] importados={result.fetched_count} "
                    f"criados={result.created_count} atualizados={result.updated_count} "
                    f"desativados={result.deactivated_count}"
                )
            )
            return

        if not sync_all and not layers:
            raise CommandError("Informe `--all` ou ao menos uma camada com `--layer`.")
        if sync_all and layers:
            raise CommandError("Use `--all` ou `--layer`, não ambos ao mesmo tempo.")
        if start_index > 0 and (sync_all or len(layers or []) != 1):
            raise CommandError("Use `--start-index` apenas com uma única camada em `--layer`.")

        try:
            batch_result = sync_all_reference_layers(
                layers=layers if layers else None,
                state_ufs=ufs,
                limit=limit,
                start_index=start_index,
                deactivate_missing=deactivate_missing,
                progress_callback=_emit_batch_progress,
            )
        except GeomonitoringError as exc:
            raise CommandError(exc.message) from exc

        for item in batch_result.results:
            uf_label = f" ({item.state_uf})" if item.state_uf else ""
            self.stdout.write(
                self.style.SUCCESS(
                    f"[OK] {item.layer}{uf_label}: fetched={item.fetched_count} "
                    f"created={item.created_count} updated={item.updated_count} "
                    f"deactivated={item.deactivated_count}"
                )
            )

        for skipped in batch_result.skipped_layers:
            self.stdout.write(self.style.WARNING(f"[SKIP] {skipped}: sem UF alvo configurada"))

        for failure in batch_result.failures:
            uf_label = f" ({failure.state_uf})" if failure.state_uf else ""
            self.stderr.write(
                self.style.ERROR(
                    f"[FAIL] {failure.layer}{uf_label} [{failure.error_code}]: {failure.message}"
                )
            )

        if batch_result.has_failures and not batch_result.results:
            raise CommandError("Nenhuma camada pôde ser sincronizada com sucesso.")
