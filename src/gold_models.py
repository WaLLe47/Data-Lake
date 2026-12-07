"""Declarative, source-family Gold models for the local MVP."""

from pyspark.sql import functions as F
from pyspark.sql.window import Window


def source_field(frame, source_name, target_name, data_type="string", default=None):
    """Column of the source table; `source_name` may be a tuple of alternative names (first present wins)."""
    names = (source_name,) if isinstance(source_name, str) else tuple(source_name)
    present = next((name for name in names if name in frame.columns), None)
    if present:
        value = F.col(present)
    else:
        value = F.lit(default)
    if data_type:
        value = value.cast(data_type)
    return value.alias(target_name)


def map_mine_sheet(frame, closed_sheet):
    fields = [
        source_field(frame, "gem_mine_id", "gem_mine_id"),
        source_field(frame, ("country", "country_area"), "country"),
        source_field(frame, "mine_name", "mine_name"),
        (F.lit("Closed").alias("lifecycle_status") if closed_sheet
         else source_field(frame, "status", "lifecycle_status")),
        source_field(frame, "status_detail", "status_detail"),
        source_field(frame, "mine_site_status", "mine_site_status"),
        source_field(frame, "project_type", "project_type"),
        source_field(frame, "project_phase", "project_phase"),
        source_field(frame, "owners", "owners"),
        source_field(frame, "parent_company", "parent_company"),
        source_field(frame, "capacity_mtpa", "capacity_mtpa", "double"),
        source_field(frame, "production_mtpa", "production_mtpa", "double"),
        source_field(frame, "year_of_production", "production_year"),
        source_field(frame, "coal_output_annual_mst", "coal_output_annual_mst", "double"),
        source_field(frame, "mine_type", "mine_type"),
        source_field(frame, "mining_method", "mining_method"),
        source_field(frame, "opening_year", "opening_year"),
        source_field(frame, "closing_year", "closing_year"),
        source_field(frame, "reason_for_closure", "closure_reason"),
        source_field(frame, "reported_coal_mine_methane_emissions_thousand_tonnes_co2e",
                     "reported_methane_emissions_thousand_tonnes_co2e", "double"),
        source_field(frame, "year_of_reported_coal_mine_methane_emissions", "methane_reporting_year"),
        source_field(frame, "gem_coal_mine_methane_emissions_estimate_mcm_yr",
                     "estimated_methane_emissions_mcm_per_year", "double"),
        source_field(frame, "mine_size_km2", "mine_size_km2", "double"),
        source_field(frame, "mine_depth_m", "mine_depth_m", "double"),
        source_field(frame, "workforce_size", "workforce_size", "long"),
        source_field(frame, "latitude", "latitude", "double"),
        source_field(frame, "longitude", "longitude", "double"),
        source_field(frame, "_edl_source_sheet", "source_sheet"),
        source_field(frame, "_edl_source_row_number", "source_row_number"),
        source_field(frame, "_edl_source_filename", "source_filename"),
        source_field(frame, "_edl_source_sha256", "source_sha256"),
        source_field(frame, "_edl_ingestion_run_id", "ingestion_run_id"),
    ]
    return frame.select(*fields)


def build_coal_mine_products(spark, silver_frames):
    # Sheet names differ between releases ("Non-closed mines", "Global Coal Mine Tracker (Non-closed)").
    active = next((frame for name, frame in silver_frames.items()
                   if "non-closed" in name.casefold() or "non closed" in name.casefold()), None)
    closed = next((frame for name, frame in silver_frames.items()
                   if "closed" in name.casefold() and "non" not in name.casefold()), None)
    if active is None or closed is None:
        return {}

    records = map_mine_sheet(active, closed_sheet=False).unionByName(
        map_mine_sheet(closed, closed_sheet=True), allowMissingColumns=True)
    id_window = Window.partitionBy("gem_mine_id")
    records = (records
               .withColumn("source_record_count_for_id", F.when(F.col("gem_mine_id").isNotNull(),
                           F.count(F.lit(1)).over(id_window)).otherwise(F.lit(0)))
               .withColumn("has_duplicate_mine_id", F.col("source_record_count_for_id") > 1))

    by_country_status = (records.groupBy("country", "lifecycle_status")
                         .agg(F.countDistinct("gem_mine_id").alias("mine_count"),
                              F.count(F.lit(1)).alias("source_record_count"),
                              F.countDistinct(F.when(F.col("production_mtpa").isNotNull(),
                                                     F.col("gem_mine_id"))).alias("mines_with_reported_production")))
    return {
        "coal_mine_register": {
            "display_name": "Угольные шахты — реестр",
            "table_name": "gold_coal_mine_register",
            "frame": records,
        },
        "coal_mines_by_country_status": {
            "display_name": "Угольные шахты по стране и статусу",
            "table_name": "gold_coal_mines_by_country_status",
            "frame": by_country_status,
        },
    }
