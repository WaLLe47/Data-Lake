from datetime import datetime
from pathlib import Path

from airflow import DAG
from airflow.exceptions import AirflowException
from airflow.operators.python import PythonOperator
from airflow.providers.apache.spark.operators.spark_submit import SparkSubmitOperator

from catalog import connection


def validate_input(**context):
    conf = context["dag_run"].conf or {}
    run_id = conf.get("run_id")
    filename = conf.get("filename")
    source_path = conf.get("source_path")
    if not run_id or not filename or not source_path:
        raise AirflowException("run_id, filename and source_path are required")
    if Path(filename).name != filename or not filename.lower().endswith(".xlsx"):
        raise AirflowException("Invalid workbook filename")
    allowed = (Path("/opt/energy/data/landing/gem/gem-data"),
               Path("/opt/energy/data/landing/gem/uploads"))
    source = Path(source_path).resolve()
    if not any(source.is_relative_to(folder.resolve()) for folder in allowed):
        raise AirflowException("Workbook path is outside the GEM landing folders")
    if not source.is_file() or source.name != filename:
        raise AirflowException(f"Workbook not found: {filename}")


def mark_failed(context):
    dag_run = context.get("dag_run")
    run_id = (dag_run.conf or {}).get("run_id") if dag_run else None
    if not run_id:
        return
    error = str(context.get("exception") or "Airflow task failed")[:4000]
    with connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE catalog.ingestion_runs SET status='failed',finished_at=now(),error=COALESCE(error,%s) WHERE run_id=%s AND status <> 'succeeded'",
                    (error, run_id))
        cur.execute("UPDATE catalog.source_files SET status='failed' WHERE source_file_id=(SELECT source_file_id FROM catalog.ingestion_runs WHERE run_id=%s) AND status <> 'processed'",
                    (run_id,))


with DAG(
    dag_id="gem_ingestion",
    description="GEM workbook to immutable RAW and Delta BRONZE/SILVER/GOLD",
    start_date=datetime(2025, 1, 1),
    schedule=None,
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=False,
    tags=["gem", "ingestion", "delta"],
    on_failure_callback=mark_failed,
) as dag:
    validate = PythonOperator(task_id="validate_input", python_callable=validate_input)

    ingest = SparkSubmitOperator(
        task_id="process_gem_workbook",
        conn_id="spark_default",
        application="/opt/energy/src/gem_ingest.py",
        name="gem-coal-plant-mvp",
        deploy_mode="client",
        application_args=[
            "--source", "{{ dag_run.conf['source_path'] }}",
            "--run-id", "{{ dag_run.conf['run_id'] }}",
        ],
        conf={
            "spark.driver.host": "airflow-scheduler",
            "spark.driver.bindAddress": "0.0.0.0",
            "spark.driver.port": "37001",
            "spark.blockManager.port": "37002",
            "spark.cores.max": "2",
            "spark.executor.cores": "1",
            "spark.executor.memory": "1g",
            "spark.sql.extensions": "io.delta.sql.DeltaSparkSessionExtension",
            "spark.sql.catalog.spark_catalog": "org.apache.spark.sql.delta.catalog.DeltaCatalog",
            "spark.jars.packages": "io.delta:delta-spark_2.12:3.3.2",
            "spark.hadoop.fs.permissions.umask-mode": "002",
            "spark.local.dir": "/opt/energy/storage/spark-tmp",
            "spark.pyspark.python": "python3",
        },
        on_failure_callback=mark_failed,
        verbose=True,
    )

    validate >> ingest
