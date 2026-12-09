"""Read-only models of the relational database's single-key tables.

The tables belong to the pipeline (src/build_relational_db.py,
docs/fuel_prices_relational_metadata.yaml): every model is unmanaged, so Django
never creates, alters or writes them. tests/test_api.py checks the columns
against the YAML. The tables with composite keys (station_day, fuel_price and
the flag tables) are read with SQL in prices/queries.py.
"""

from django.db import models


class FuelStandard(models.Model):
    """EN 16942 fuel (E5, B7, LPG, ...)."""

    fuel_standard_name = models.TextField(primary_key=True)
    fuel_class = models.TextField()
    unit = models.TextField()
    description_it = models.TextField()
    description_en = models.TextField()

    class Meta:
        managed = False
        db_table = "fuel_standard"
        ordering = ["fuel_standard_name"]


class FuelName(models.Model):
    """Fuel name as published by MIMIT, mapped to its standard (if known)."""

    fuel_name = models.TextField(primary_key=True)
    fuel_standard = models.ForeignKey(FuelStandard, models.DO_NOTHING, db_column="fuel_standard_name",
                                      null=True)

    class Meta:
        managed = False
        db_table = "fuel_name"


class QcFlag(models.Model):
    """Quality flag vocabulary."""

    qc_flag = models.TextField(primary_key=True)
    level = models.TextField()
    storage = models.TextField()
    rule = models.TextField(null=True)
    description_en = models.TextField()

    class Meta:
        managed = False
        db_table = "qc_flag"


class PerformanceRun(models.Model):
    """One quarter's station ratings (station_flags.py checks) and their thresholds."""

    performance_run_id = models.IntegerField(primary_key=True)
    quarter = models.TextField()
    scope = models.TextField()
    stale_days = models.FloatField()
    plausible_min = models.DecimalField(max_digits=6, decimal_places=3)
    plausible_max = models.DecimalField(max_digits=6, decimal_places=3)
    far_from_peers = models.DecimalField(max_digits=4, decimal_places=3)
    min_peers = models.IntegerField()
    regular = models.DecimalField(max_digits=4, decimal_places=3)
    clear_below = models.DecimalField(max_digits=4, decimal_places=3)
    min_days = models.IntegerField()
    motorway_peers = models.IntegerField()
    source = models.TextField()
    computed_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "performance_run"


class DailyDetail(models.Model):
    """One loaded extraction date."""

    extraction_date = models.DateField(primary_key=True)
    quarter = models.TextField()
    performance_run = models.ForeignKey(PerformanceRun, models.DO_NOTHING, null=True)
    scope = models.TextField()
    source_prices = models.TextField()
    source_registry = models.TextField(null=True)
    price_rows = models.IntegerField()
    loaded_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "daily_detail"
        ordering = ["extraction_date"]


class ArchiveLoad(models.Model):
    """A quarter loaded from its archive."""

    quarter = models.TextField(primary_key=True)
    scope = models.TextField()
    archive_days = models.IntegerField()
    live_days = models.IntegerField()
    missing_days = models.IntegerField()
    loaded_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "archive_load"


class Station(models.Model):
    """A MIMIT station."""

    station_id = models.IntegerField(primary_key=True)
    first_seen_date = models.DateField(null=True)
    last_seen_date = models.DateField(null=True)

    class Meta:
        managed = False
        db_table = "station"


class StationVersion(models.Model):
    """A station's details over a period in which they did not change: [valid_from, valid_to)."""

    station_version_id = models.IntegerField(primary_key=True)
    station = models.ForeignKey(Station, models.DO_NOTHING, related_name="versions")
    version_number = models.IntegerField()
    valid_from = models.DateField()
    valid_to = models.DateField(null=True)
    operator = models.TextField(null=True)
    brand = models.TextField(null=True)
    station_type = models.TextField(null=True)
    station_name = models.TextField(null=True)
    address = models.TextField(null=True)
    municipality = models.TextField(null=True)
    province = models.TextField(null=True)
    latitude = models.FloatField(null=True)
    longitude = models.FloatField(null=True)
    source_registry = models.TextField()

    class Meta:
        managed = False
        db_table = "station_version"
        ordering = ["valid_from"]
