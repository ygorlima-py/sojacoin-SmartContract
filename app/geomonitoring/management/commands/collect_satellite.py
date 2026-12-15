"""Django management command wrapping `run_scheduled_satellite_collection` for weekly cron jobs."""

from datetime import date

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser

from geomonitoring.services.satellite_sync import run_scheduled_satellite_collection
from integrations.satellite_types import SatelliteDateRange, SatelliteIntegrationError


class Command(BaseCommand):
    """Collect weekly optical, SAR, climate, and optional MapBiomas observations."""

    help = "Collect satellite (Sentinel-2, Sentinel-1 SAR, MapBiomas) and farm climate observations."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--days",
            type=int,
            default=None,
            help="Lookback window in days when --start-date/--end-date are omitted (defaults to GEOMONITORING_NDVI_INTERVAL_DAYS).",
        )
        parser.add_argument(
            "--start-date",
            dest="start_date",
            default=None,
            help="Inclusive start date (YYYY-MM-DD).",
        )
        parser.add_argument(
            "--end-date",
            dest="end_date",
            default=None,
            help="Inclusive end date (YYYY-MM-DD).",
        )
        parser.add_argument(
            "--plot-id",
            action="append",
            type=int,
            dest="plot_ids",
            help="Optional FieldPlot ID filter (repeatable).",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=20,
            dest="batch_size",
            help="Number of plots/farms grouped per GEE batch request (default: 20).",
        )
        parser.add_argument(
            "--skip-optical",
            action="store_true",
            dest="skip_optical",
            help="Skip Sentinel-2 optical collection.",
        )
        parser.add_argument(
            "--skip-sar",
            action="store_true",
            dest="skip_sar",
            help="Skip Sentinel-1 SAR radar collection.",
        )
        parser.add_argument(
            "--skip-climate",
            action="store_true",
            dest="skip_climate",
            help="Skip farm-level CHIRPS/ERA5 climate collection.",
        )
        parser.add_argument(
            "--include-land-use",
            action="store_true",
            dest="include_land_use",
            help="Also refresh annual MapBiomas land-use history and EUDR flags.",
        )

    def handle(self, *args, **options) -> None:
        start_raw = options.get("start_date")
        end_raw = options.get("end_date")
        days = options.get("days")

        if (start_raw and not end_raw) or (end_raw and not start_raw):
            raise CommandError("Both --start-date and --end-date must be provided together.")

        window: SatelliteDateRange | None = None
        if start_raw and end_raw:
            try:
                start_dt = date.fromisoformat(start_raw)
                end_dt = date.fromisoformat(end_raw)
                window = SatelliteDateRange(start_date=start_dt, end_date=end_dt)
            except ValueError as exc:
                raise CommandError(f"Invalid date range: {exc}") from exc

        effective_days = days or int(getattr(settings, "GEOMONITORING_NDVI_INTERVAL_DAYS", 7))
        try:
            result = run_scheduled_satellite_collection(
                window=window,
                days=effective_days,
                plot_ids=options.get("plot_ids"),
                batch_size=int(options.get("batch_size") or 20),
                include_optical=not bool(options.get("skip_optical")),
                include_sar=not bool(options.get("skip_sar")),
                include_climate=not bool(options.get("skip_climate")),
                include_land_use=bool(options.get("include_land_use")),
            )
        except SatelliteIntegrationError as exc:
            raise CommandError(str(exc)) from exc

        if result.plots_processed == 0:
            self.stdout.write(self.style.WARNING("No active monitored FieldPlots found."))
            return

        summary_msg = (
            f"Satellite sync finished: plots={result.plots_processed}, "
            f"farms={result.farms_processed}, optical={result.optical_saved}, "
            f"sar={result.sar_saved}, land_use={result.land_use_saved}, "
            f"climate={result.climate_saved}, "
            f"skipped_farms_without_coords={result.skipped_farms_without_coords}, "
            f"failed_batches={result.failed_batches}."
        )
        if result.failed_batches > 0:
            self.stdout.write(self.style.WARNING(summary_msg))
        else:
            self.stdout.write(self.style.SUCCESS(summary_msg))
