# -*- coding: utf-8 -*-
"""
Registro de jobs APScheduler: ids esperados tras start_scheduler (sin Gmail).

Ejecutar desde backend/:
  pytest tests/test_scheduler_jobs_registry.py -v
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.core.scheduler as sched_mod
from app.core.config import settings
from app.core.scheduler import (
    ATRASO_10_DIAS_EMAIL_JOB_ID,
    BCV_WIDGET_TASA_JOB_ID,
    BCV_WIDGET_TASA_TIMES,
    COBROS_SANEO_JOB_ID_FUERTE,
    COBROS_SANEO_JOB_ID_LIGERO,
    COBROS_SANEO_SLOT_FUERTE,
    COBROS_SANEO_SLOTS,
    COBROS_SANEO_SLOTS_LIGEROS,
    CRON_2_DIAS_JOB_PREFIX,
    CRON_DIA_SIGUIENTE_JOB_PREFIX,
    ESTADO_CUENTA_CRON_JOB_PREFIX,
    PAGOS_GMAIL_PENDING_SCAN_JOB_ID,
    PAGOS_GMAIL_SCAN_TIMES,
    PREJUDICIAL_2_CUOTAS_EMAIL_JOB_ID,
    RECIBOS_CRON_JOB_PREFIX,
    RECIBOS_CRON_TIMES,
    scheduler_is_running,
    start_scheduler,
    stop_scheduler,
)


def _cron_field_str(trigger, name: str) -> str:
    field = next((f for f in trigger.fields if f.name == name), None)
    return str(field) if field is not None else ""


@pytest.fixture(autouse=True)
def _scheduler_cleanup():
    stop_scheduler()
    yield
    stop_scheduler()


def test_scheduler_registers_core_jobs(monkeypatch):
    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCHEDULED_SCAN_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_BCV_WIDGET_TASA_JOB", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_PRESTAMO_CANDIDATOS_DRIVE_NIGHTLY", True, raising=False)
    monkeypatch.setattr(settings, "ENABLE_RECIBOS_CONCILIACION_EMAIL_JOBS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_2_DIAS_ANTES", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ESTADO_CUENTA", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_PREJUDICIAL", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ATRASO_10_DIAS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_DIA_SIGUIENTE", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_COBROS_SANEO_JOB", True, raising=False)

    assert not scheduler_is_running()
    start_scheduler()
    assert scheduler_is_running()
    sch = sched_mod._scheduler
    assert sch is not None
    ids = {j.id for j in sch.get_jobs()}
    for jid in (
        "auditoria_cartera_prestamos_0300",
        "limpiar_estado_cuenta_codigos",
        COBROS_SANEO_JOB_ID_FUERTE,
        COBROS_SANEO_JOB_ID_LIGERO,
    ):
        assert jid in ids, (jid, sorted(ids))
    assert "cobros_saneo_limbo_reconciliar" not in ids
    assert "drive_clientes_candidatos_cache_0405" not in ids
    assert "prestamo_candidatos_drive_0445" not in ids
    assert "abonos_drive_cuotas_cache_dom_0435" not in ids
    assert "abonos_drive_autosync_dom_0510" not in ids
    assert "finiquito_refresh_interval" not in ids
    assert "finiquito_refresh_lun_sab_0045" not in ids
    assert "finiquito_refresh_lun_sab_1300" not in ids
    assert "finiquito_refresh_lun_sab_0100" not in ids
    assert "cobros_reconciliar_reportados_cartera" not in ids
    assert "cobros_sanear_aprobado_limbo" not in ids
    assert "cobros_sanear_aprobado_limbo_barrido_0330" not in ids
    assert "cobranza_gestores_email_1800" not in ids
    assert "cobranza_gestores_email_catchup_startup" not in ids
    assert PAGOS_GMAIL_PENDING_SCAN_JOB_ID not in ids
    assert BCV_WIDGET_TASA_JOB_ID not in ids
    assert "notificaciones_pago_2_dias_antes_0048" not in ids
    assert "notificaciones_dia_siguiente_0208" not in ids
    assert f"{RECIBOS_CRON_JOB_PREFIX}_0500" not in ids

    stop_scheduler()
    assert not scheduler_is_running()


def test_scheduler_registers_cobros_saneo_fuerte_and_ligero_slots(monkeypatch):
    """01:20 fuerte; 12:30+18:20 ligeros (ENABLE_COBROS_SANEO_JOB)."""
    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCHEDULED_SCAN_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_BCV_WIDGET_TASA_JOB", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_PRESTAMO_CANDIDATOS_DRIVE_NIGHTLY", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_DRIVE_CLIENTES_NIGHTLY_0100", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_RECIBOS_CONCILIACION_EMAIL_JOBS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_2_DIAS_ANTES", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ESTADO_CUENTA", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_PREJUDICIAL", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ATRASO_10_DIAS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_DIA_SIGUIENTE", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_COBROS_SANEO_JOB", True, raising=False)

    start_scheduler()
    sch = sched_mod._scheduler
    assert sch is not None
    assert COBROS_SANEO_SLOTS == ((1, 20), (12, 30), (18, 20))
    assert COBROS_SANEO_SLOT_FUERTE == (1, 20)
    assert COBROS_SANEO_SLOTS_LIGEROS == ((12, 30), (18, 20))

    j_f = sch.get_job(COBROS_SANEO_JOB_ID_FUERTE)
    assert j_f is not None
    assert _cron_field_str(j_f.trigger, "hour") == "1"
    assert _cron_field_str(j_f.trigger, "minute") == "20"

    j_l = sch.get_job(COBROS_SANEO_JOB_ID_LIGERO)
    assert j_l is not None
    subs = getattr(j_l.trigger, "triggers", None) or []
    got = set()
    for t in subs:
        hour_f = next((f for f in t.fields if f.name == "hour"), None)
        min_f = next((f for f in t.fields if f.name == "minute"), None)
        assert hour_f is not None and min_f is not None
        hours = [int(x) for x in str(hour_f).split(",") if str(x).isdigit()]
        mins = [int(x) for x in str(min_f).split(",") if str(x).isdigit()]
        if hours and mins:
            got.add((hours[0], mins[0]))
    assert got == set(COBROS_SANEO_SLOTS_LIGEROS)
    stop_scheduler()


def test_scheduler_skips_cobros_saneo_when_disabled(monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_COBROS_SANEO_JOB", False, raising=False)
    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCHEDULED_SCAN_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_BCV_WIDGET_TASA_JOB", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_PRESTAMO_CANDIDATOS_DRIVE_NIGHTLY", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_DRIVE_CLIENTES_NIGHTLY_0100", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_RECIBOS_CONCILIACION_EMAIL_JOBS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_2_DIAS_ANTES", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ESTADO_CUENTA", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_PREJUDICIAL", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ATRASO_10_DIAS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_DIA_SIGUIENTE", False, raising=False)

    start_scheduler()
    sch = sched_mod._scheduler
    assert sch is not None
    ids = {j.id for j in sch.get_jobs()}
    assert COBROS_SANEO_JOB_ID_FUERTE not in ids
    assert COBROS_SANEO_JOB_ID_LIGERO not in ids
    stop_scheduler()


def test_scheduler_registers_estado_cuenta_cron_when_enabled(monkeypatch):
    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCHEDULED_SCAN_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_BCV_WIDGET_TASA_JOB", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_PRESTAMO_CANDIDATOS_DRIVE_NIGHTLY", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_RECIBOS_CONCILIACION_EMAIL_JOBS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_2_DIAS_ANTES", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_PREJUDICIAL", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ATRASO_10_DIAS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_DIA_SIGUIENTE", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ESTADO_CUENTA", True, raising=False)
    monkeypatch.setattr(settings, "CRON_ESTADO_CUENTA_SLOTS", "3:28,4:12", raising=False)

    assert not scheduler_is_running()
    start_scheduler()
    sch = sched_mod._scheduler
    assert sch is not None
    ids = {j.id for j in sch.get_jobs()}
    assert f"{ESTADO_CUENTA_CRON_JOB_PREFIX}_0328" in ids
    assert f"{ESTADO_CUENTA_CRON_JOB_PREFIX}_0412" in ids
    j = sch.get_job(f"{ESTADO_CUENTA_CRON_JOB_PREFIX}_0328")
    assert j is not None
    assert "03:28" in (j.name or "")
    assert _cron_field_str(j.trigger, "hour") == "3"
    assert _cron_field_str(j.trigger, "minute") == "28"
    stop_scheduler()


def test_scheduler_registers_cron_prejudicial_2_cuotas_when_enabled(monkeypatch):
    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCHEDULED_SCAN_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_BCV_WIDGET_TASA_JOB", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_PRESTAMO_CANDIDATOS_DRIVE_NIGHTLY", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_RECIBOS_CONCILIACION_EMAIL_JOBS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ESTADO_CUENTA", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_2_DIAS_ANTES", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_PREJUDICIAL", True, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ATRASO_10_DIAS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_DIA_SIGUIENTE", False, raising=False)
    monkeypatch.setattr(settings, "CRON_PREJUDICIAL_HOUR", 2, raising=False)
    monkeypatch.setattr(settings, "CRON_PREJUDICIAL_MINUTE", 22, raising=False)

    assert not scheduler_is_running()
    start_scheduler()
    sch = sched_mod._scheduler
    assert sch is not None
    ids = {j.id for j in sch.get_jobs()}
    assert PREJUDICIAL_2_CUOTAS_EMAIL_JOB_ID in ids
    j = sch.get_job(PREJUDICIAL_2_CUOTAS_EMAIL_JOB_ID)
    assert j is not None
    assert "02:22" in (j.name or "")
    assert _cron_field_str(j.trigger, "hour") == "2"
    assert _cron_field_str(j.trigger, "minute") == "22"
    stop_scheduler()


def test_scheduler_registers_cron_atraso_10_dias_when_enabled(monkeypatch):
    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCHEDULED_SCAN_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_BCV_WIDGET_TASA_JOB", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_PRESTAMO_CANDIDATOS_DRIVE_NIGHTLY", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_RECIBOS_CONCILIACION_EMAIL_JOBS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ESTADO_CUENTA", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_2_DIAS_ANTES", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_PREJUDICIAL", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ATRASO_10_DIAS", True, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_DIA_SIGUIENTE", False, raising=False)
    monkeypatch.setattr(settings, "CRON_ATRASO_10_DIAS_HOUR", 2, raising=False)
    monkeypatch.setattr(settings, "CRON_ATRASO_10_DIAS_MINUTE", 40, raising=False)

    assert not scheduler_is_running()
    start_scheduler()
    sch = sched_mod._scheduler
    assert sch is not None
    ids = {j.id for j in sch.get_jobs()}
    assert ATRASO_10_DIAS_EMAIL_JOB_ID in ids
    j = sch.get_job(ATRASO_10_DIAS_EMAIL_JOB_ID)
    assert j is not None
    assert "02:40" in (j.name or "")
    assert _cron_field_str(j.trigger, "hour") == "2"
    assert _cron_field_str(j.trigger, "minute") == "40"
    stop_scheduler()


def test_scheduler_registers_dia_siguiente_cron_when_enabled(monkeypatch):
    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCHEDULED_SCAN_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_BCV_WIDGET_TASA_JOB", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_PRESTAMO_CANDIDATOS_DRIVE_NIGHTLY", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_RECIBOS_CONCILIACION_EMAIL_JOBS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ESTADO_CUENTA", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_2_DIAS_ANTES", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_PREJUDICIAL", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ATRASO_10_DIAS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_DIA_SIGUIENTE", True, raising=False)
    monkeypatch.setattr(settings, "CRON_DIA_SIGUIENTE_SLOTS", "2:8,17:15", raising=False)

    assert not scheduler_is_running()
    start_scheduler()
    sch = sched_mod._scheduler
    assert sch is not None
    ids = {j.id for j in sch.get_jobs()}
    assert f"{CRON_DIA_SIGUIENTE_JOB_PREFIX}_0208" in ids
    assert f"{CRON_DIA_SIGUIENTE_JOB_PREFIX}_1715" in ids
    stop_scheduler()


def test_scheduler_registers_2_dias_antes_cron_when_enabled(monkeypatch):
    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCHEDULED_SCAN_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_BCV_WIDGET_TASA_JOB", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_PRESTAMO_CANDIDATOS_DRIVE_NIGHTLY", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_RECIBOS_CONCILIACION_EMAIL_JOBS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ESTADO_CUENTA", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_PREJUDICIAL", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ATRASO_10_DIAS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_DIA_SIGUIENTE", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_2_DIAS_ANTES", True, raising=False)
    monkeypatch.setattr(settings, "CRON_2_DIAS_ANTES_SLOTS", "0:48,18:15", raising=False)

    assert not scheduler_is_running()
    start_scheduler()
    sch = sched_mod._scheduler
    assert sch is not None
    ids = {j.id for j in sch.get_jobs()}
    assert f"{CRON_2_DIAS_JOB_PREFIX}_0048" in ids
    assert f"{CRON_2_DIAS_JOB_PREFIX}_1815" in ids
    stop_scheduler()


def test_scheduler_registers_recibos_cron_when_enabled(monkeypatch):
    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCHEDULED_SCAN_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_PRESTAMO_CANDIDATOS_DRIVE_NIGHTLY", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_2_DIAS_ANTES", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ESTADO_CUENTA", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_PREJUDICIAL", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_ATRASO_10_DIAS", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_CRON_NOTIFICACIONES_DIA_SIGUIENTE", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_RECIBOS_CONCILIACION_EMAIL_JOBS", True, raising=False)
    default_slots = type(settings).model_fields["RECIBOS_CRON_SLOTS"].default
    monkeypatch.setattr(settings, "RECIBOS_CRON_SLOTS", default_slots, raising=False)
    assert sched_mod._recibos_cron_times() == RECIBOS_CRON_TIMES
    assert RECIBOS_CRON_TIMES == (
        (5, 0), (10, 0), (11, 50), (15, 0), (17, 0),
        (18, 0), (19, 0), (20, 0), (21, 0), (22, 0),
    )

    assert not scheduler_is_running()
    start_scheduler()
    sch = sched_mod._scheduler
    assert sch is not None
    ids = {j.id for j in sch.get_jobs()}
    for h, m in RECIBOS_CRON_TIMES:
        assert f"{RECIBOS_CRON_JOB_PREFIX}_{h:02d}{m:02d}" in ids
    for h, m in RECIBOS_CRON_TIMES:
        j = sch.get_job(f"{RECIBOS_CRON_JOB_PREFIX}_{h:02d}{m:02d}")
        assert j is not None
        assert "sin tope" in (j.name or "")

    stop_scheduler()


def test_scheduler_wrap_logs_duration(caplog, monkeypatch):
    """El wrapper de timing ejecuta el cuerpo y deja rastro job_start/job_end."""
    import logging

    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCHEDULED_SCAN_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_PRESTAMO_CANDIDATOS_DRIVE_NIGHTLY", False, raising=False)

    caplog.set_level(logging.INFO, logger="app.core.scheduler")
    start_scheduler()
    wrapped = sched_mod._wrap_job_with_timing("probe", lambda: None)
    wrapped()
    stop_scheduler()
    joined = " ".join(rec.message for rec in caplog.records if rec.name == "app.core.scheduler")
    assert "job_start id=probe" in joined
    assert "job_end id=probe" in joined
    assert "duration_ms=" in joined


def test_scheduler_registers_gmail_unlabeled_scan_caracas_slots(monkeypatch):
    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCHEDULED_SCAN_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "ENABLE_PRESTAMO_CANDIDATOS_DRIVE_NIGHTLY", False, raising=False)

    start_scheduler()
    sch = sched_mod._scheduler
    assert sch is not None
    j = sch.get_job(PAGOS_GMAIL_PENDING_SCAN_JOB_ID)
    assert j is not None
    subs = getattr(j.trigger, "triggers", None) or []
    got = set()
    for t in subs:
        hour_f = next((f for f in t.fields if f.name == "hour"), None)
        min_f = next((f for f in t.fields if f.name == "minute"), None)
        assert hour_f is not None and min_f is not None
        hours = [int(x) for x in str(hour_f).split(",") if str(x).isdigit()]
        mins = [int(x) for x in str(min_f).split(",") if str(x).isdigit()]
        if hours and mins:
            got.add((hours[0], mins[0]))
    assert got == set(PAGOS_GMAIL_SCAN_TIMES)
    stop_scheduler()


def test_gmail_scan_30_min_antes_de_recibos(monkeypatch):
    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCAN_SLOTS", "", raising=False)
    monkeypatch.setattr(settings, "RECIBOS_CRON_SLOTS", "0:10,11:50", raising=False)
    assert sched_mod._pagos_gmail_scan_times() == ((23, 40), (11, 20))
    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCAN_SLOTS", "4:30,8:0,11:0,16:30,20:30", raising=False)
    assert sched_mod._pagos_gmail_scan_times() == ((23, 40), (11, 20))
    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCAN_SLOTS", "9:0", raising=False)
    assert sched_mod._pagos_gmail_scan_times() == ((9, 0),)
    assert PAGOS_GMAIL_SCAN_TIMES == (
        (4, 30), (9, 30), (11, 20), (14, 30), (16, 30),
        (17, 30), (18, 30), (19, 30), (20, 30), (21, 30),
    )


def test_scheduler_registers_bcv_widget_tasa_slots(monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_BCV_WIDGET_TASA_JOB", True, raising=False)
    monkeypatch.setattr(settings, "PAGOS_GMAIL_SCHEDULED_SCAN_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "ENABLE_PRESTAMO_CANDIDATOS_DRIVE_NIGHTLY", False, raising=False)

    start_scheduler()
    sch = sched_mod._scheduler
    assert sch is not None
    j = sch.get_job(BCV_WIDGET_TASA_JOB_ID)
    assert j is not None
    subs = getattr(j.trigger, "triggers", None) or []
    got = set()
    for t in subs:
        hour_f = next((f for f in t.fields if f.name == "hour"), None)
        min_f = next((f for f in t.fields if f.name == "minute"), None)
        assert hour_f is not None and min_f is not None
        hours = [int(x) for x in str(hour_f).split(",") if x.isdigit()]
        mins = [int(x) for x in str(min_f).split(",") if x.isdigit()]
        if hours and mins:
            got.add((hours[0], mins[0]))
    assert got == set(BCV_WIDGET_TASA_TIMES)
    assert (5, 0) in got
    assert (5, 30) in got
    assert (18, 0) not in got
    assert (16, 0) not in got
    for t in subs:
        dow_f = next((f for f in t.fields if f.name == "day_of_week"), None)
        assert dow_f is not None
        dow = str(dow_f).lower()
        assert "sat" not in dow and "sun" not in dow
    stop_scheduler()
